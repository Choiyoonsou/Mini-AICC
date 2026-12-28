#!/usr/bin/env bash
# crm-api 를 kind 클러스터에 배포 (CD 단계). CI 워크플로와 로컬에서 같은 스크립트를 쓴다.
#
#   ./scripts/k8s_deploy.sh [버전]                 # 빌드 -> kind 적재 -> 롤링 배포 -> 스모크 테스트
#   ./scripts/k8s_deploy.sh v3 --fault crash       # 장애 릴리스 재현: 잘못된 암호화 키 -> 기동 실패
#   ./scripts/k8s_deploy.sh v4 --fault db          # 장애 릴리스 재현: 잘못된 DB 주소 -> Pod 는 Ready, 기능은 실패
#
# 배포 게이트 2단:
#   1) rollout status  : 새 Pod 가 readiness 를 통과하는가 (기동 실패를 잡음)
#   2) 스모크 테스트    : 실제 API 가 DB 까지 돌아오는가 (readiness 가 못 잡는 설정 오류를 잡음)
#   어느 쪽이든 실패하면 kubectl rollout undo 로 직전 버전 자동 복귀.
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-$(date +%Y%m%d-%H%M%S)}"
FAULT=""
[[ "${2:-}" == "--fault" ]] && FAULT="${3:?--fault crash|db}"
NS=aicc
IMAGE="mini-aicc-crm:${VERSION}"
URL="${CRM_K8S_URL:-http://localhost:8091}"
CTX="--context kind-aicc"
K="kubectl $CTX"

log() { printf '[%s] %s\n' "$(date +%T)" "$*"; }

# ---- 1. 이미지 빌드 + kind 노드에 적재 (레지스트리 없이) ----
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  log "build $IMAGE"
  docker build -q -t "$IMAGE" crm-api >/dev/null
fi
log "kind load $IMAGE"
kind load docker-image "$IMAGE" --name aicc >/dev/null

# ---- 2. 네임스페이스 / 설정 / 비밀값 ----
$K apply -f k8s/namespace.yaml -f k8s/configmap.yaml >/dev/null
# 비밀값은 .env 에서 읽어 Secret 으로 주입. 파일/로그/커밋에 남기지 않는다 (--dry-run | apply 로 멱등)
set -a; source .env; set +a
$K -n $NS create secret generic crm-secret \
  --from-literal=ORACLE_PASS="$AICC_DB_PASSWORD" \
  --from-literal=RECORDING_AES_KEY="$RECORDING_AES_KEY" \
  --dry-run=client -o yaml | $K apply -f - >/dev/null
grep -E '^CRM_(PW|TOKEN)_[A-Z]+=' .env | $K -n $NS create secret generic crm-auth --from-env-file=/dev/stdin \
  --dry-run=client -o yaml | $K apply -f - >/dev/null

# ---- 3. 매니페스트 렌더링 (이미지 태그 / 버전 라벨 / 장애 주입) ----
RENDERED=$(sed -e "s#image: mini-aicc-crm:dev#image: ${IMAGE}#" \
               -e "s#version: dev #version: \"${VERSION}\" #" k8s/crm-api.yaml)
case "$FAULT" in
  crash)  # 운영 키를 잘못 넣은 릴리스: 32바이트가 아닌 키 -> fail-fast 로 기동 실패
    RENDERED=$(sed -e 's#valueFrom: { secretKeyRef: { name: crm-secret, key: RECORDING_AES_KEY } }#value: "c2hvcnQta2V5"#' <<<"$RENDERED");;
  db)     # 설정 오타 릴리스: DB 주소가 틀림. readiness 에서 DB 를 뺐으므로 Pod 는 Ready 가 된다
    RENDERED=$(sed -e 's#- name: ORACLE_PASS#- name: ORACLE_URL\n              value: jdbc:oracle:thin:@//10.10.2.99:1521/FREEPDB1\n            - name: ORACLE_PASS#' <<<"$RENDERED");;
  "") ;;
  *) echo "unknown fault: $FAULT"; exit 2;;
esac
PREV=$($K -n $NS get deploy crm-api -o jsonpath='{.spec.template.metadata.labels.version}' 2>/dev/null || true)
log "deploy ${PREV:-<none>} -> ${VERSION}${FAULT:+ (fault=$FAULT)}"
$K apply -f - <<<"$RENDERED" >/dev/null
$K -n $NS annotate deploy crm-api kubernetes.io/change-cause="deploy ${VERSION}${FAULT:+ fault=$FAULT}" --overwrite >/dev/null

rollback() {
  log "ROLLBACK: $1"
  if [[ -n "$PREV" ]]; then
    $K -n $NS rollout undo deploy/crm-api >/dev/null
    $K -n $NS rollout status deploy/crm-api --timeout=180s
    log "restored -> $($K -n $NS get deploy crm-api -o jsonpath='{.spec.template.metadata.labels.version}')"
  else
    log "첫 배포라 되돌릴 버전 없음"
  fi
  exit 1
}

# ---- 4. 게이트 1: 롤아웃 (새 Pod 가 Ready 되는가) ----
if ! $K -n $NS rollout status deploy/crm-api --timeout="${ROLLOUT_TIMEOUT:-90s}"; then
  $K -n $NS get pods -l app=crm-api
  rollback "새 Pod 가 시간 안에 Ready 되지 않음"
fi

# ---- 5. 게이트 2: 스모크 테스트 (실제 기능) ----
auth() { printf 'Authorization: Bearer %s' "$CRM_TOKEN_OPS"; }     # 파일 디스크립터로 전달 (ps 에 토큰이 보이지 않게)
smoke() {
  local v
  v=$(curl -fsS -m 5 "$URL/actuator/info" | python3 -c 'import sys,json;print(json.load(sys.stdin)["app"]["version"])') || return 1
  [[ "$v" == "$VERSION" ]] || { log "smoke: 응답 버전 $v != $VERSION"; return 1; }
  curl -fsS -m 8 -H @<(auth) "$URL/api/crm/calls" >/dev/null || { log "smoke: /api/crm/calls 실패 (DB 경로)"; return 1; }
  curl -fsS -m 8 -H @<(auth) "$URL/api/crm/mode"  >/dev/null || { log "smoke: /api/crm/mode 실패"; return 1; }
}
ok=0
for i in 1 2 3 4 5; do smoke && { ok=1; break; }; sleep 3; done
[[ $ok == 1 ]] || rollback "스모크 테스트 실패"

log "OK ${VERSION} live"
$K -n $NS get pods -l app=crm-api -L version
