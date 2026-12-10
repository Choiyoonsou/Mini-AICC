# Day 6 — Kubernetes 배포 + CI/CD

> 목표: "배포가 상담을 끊지 않는다"를 숫자로 증명하고, 잘못된 릴리스가 나가도 상담원이 모르게 되돌린다.
> 각 시나리오는 **안 됐던 것 → 원인 → 해결 → 결과(측정값)** 순서로 정리.

## 1. 구성 — 무엇을 K8s 로 옮기고, 무엇을 남겼나

```
                ┌──────────── kind 클러스터 (aicc, 단일 노드) ────────────┐
 상담원 브라우저 ─▶ NodePort 30090 (host :8091) ─▶ Service crm-api ─▶ Pod ×2 │
                │   Deployment: RollingUpdate maxUnavailable=0 / PDB min 1 │
                └────────────── 노드를 core_net(10.10.2.80)에 연결 ──────────┘
                                         │
 compose (core_net 10.10.2.0/24) ────────┼──────────────────────────────────
   SBC · PBX ×2 · rtpengine · STT        ▼
   Oracle(.70) · C 레거시(.71) · Ollama(.73) · Prometheus/Grafana
```

| 대상 | 위치 | 이유 |
|---|---|---|
| crm-api (무상태 HTTP) | **K8s** | 롤링 배포·자동 롤백·수평 확장 효과가 가장 큼. 상담원 화면이라 배포 무중단이 체감 품질 |
| SBC / PBX / rtpengine | compose 유지 | SIP 다이얼로그·RTP 미디어는 **상태가 Pod 에 묶임**(Pod 재시작 = 통화 절단), RTP 포트 대역 수천 개를 Service 로 노출하기 비현실적, NAT 가 SDP 주소를 깨뜨림. 실무도 hostNetwork 전용 노드나 VM 에 두는 경우가 많음 |
| STT | compose 유지 | CPU 를 꽉 쓰는 워크로드 + RTP 수신. 이전하려면 노드 전용화(taint)·GPU 노드풀 설계가 먼저 |
| Oracle / C 레거시 | compose 유지 | 상태 저장소. 실무에서도 DB 는 K8s 밖(전용 서버/RAC) |

- 이미지: `scripts/k8s_deploy.sh` 가 빌드 → `kind load`(레지스트리 없이 노드에 적재) → 매니페스트 렌더링 → 배포
- 비밀값: `.env` → `kubectl create secret --dry-run | apply` (파일·로그·git 에 남기지 않음. 운영은 Vault/External Secrets)
- compose 판 crm-api(:8090)는 그대로 운영 중 → K8s 판(:8091)과 **같은 Oracle 을 공유**

## 2. 시나리오별 정리 — 안 됐던 것 / 원인 / 해결 / 결과

측정 도구: `scripts/k8s_rolling_probe.py` — 초당 20건, 매 요청 새 연결(상담원 브라우저 다수와 유사), 실제 DB 조회 API(`/api/crm/calls`) + 응답 버전 기록.

### 시나리오 A. 배포(재시작) 중에 상담원 화면이 에러를 본다

| | 내용 |
|---|---|
| **증상** | `rollout restart` 할 때마다 요청 **2.5% 실패** (900건 중 25건, 21건 — 2회 측정). `Connection reset by peer` 14~15건, timeout, `Remote end closed connection` |
| **원인 1** | Pod 종료 시 K8s 는 **두 가지를 동시에** 한다: ① Endpoint 목록에서 제거(→ kube-proxy 가 iptables 갱신) ② 컨테이너에 SIGTERM. ②가 ①보다 빠르면, 이미 닫힌 Pod 로 새 요청이 계속 라우팅됨 → connection reset |
| **원인 2** | Spring 기본 종료는 즉시(immediate) → 처리 중이던 요청도 끊김 → `Remote end closed connection` |
| **해결** | ① `preStop: sleep 5s` — SIGTERM 전에 Endpoint 제거가 전파될 시간을 벌어줌 ② `server.shutdown: graceful` — 새 요청은 거절, 처리 중인 요청은 끝까지 (최대 20s, grace period 30s 보다 짧게) ③ `maxUnavailable: 0` — 새 Pod 가 Ready 된 뒤에만 기존 Pod 를 내림 |
| **결과** | 같은 방식으로 2회 재측정 **900건 중 0건 실패 ×2**. 버전 교체(v1→v2) 중 1,100건 0건 실패, p95 39ms. v1/v2 혼재 구간 8초 |

> 핵심: "readiness 만 잘 걸면 무중단"이 아니다. **종료 쪽**(preStop + graceful)이 빠지면 2~3% 가 매 배포마다 깨진다. 상담 중 CRM 화면이 깨지면 상담원은 고객에게 "잠시만요"를 해야 한다.

### 시나리오 B. 잘못된 설정의 릴리스 — 기동 자체가 실패 (crash)

| | 내용 |
|---|---|
| **상황** | 녹취 암호화 키를 잘못 넣은 릴리스 (`k8s_deploy.sh v3 --fault crash`). 32바이트가 아닌 키 → 앱이 의도적으로 기동 실패(fail-fast, Day 4 설계) |
| **동작** | 새 Pod `CrashLoopBackOff` → readiness 를 영영 통과 못 함 → `maxUnavailable: 0` 이라 **기존 v2 Pod 2개는 그대로 트래픽 처리** → 90s 롤아웃 게이트 초과 → 스크립트가 `kubectl rollout undo` 자동 실행 → v2 복귀 |
| **결과** | 배포 시작~복귀 1분 33초 동안 **3,000건 중 0건 실패**. 상담원은 배포 실패 자체를 모름 |

> 이 시나리오는 처음부터 됐다 — 시나리오 A 의 `maxUnavailable: 0` + fail-fast 설계가 함께 작동한 결과. "키가 잘못되면 조용히 약한 키로 동작"하게 만들었다면 이 게이트에 걸리지 않았을 것.

### 시나리오 C. 잘못된 설정의 릴리스 — 기동은 되는데 기능이 안 됨 (DB 주소 오타)

| | 내용 |
|---|---|
| **증상** | DB 주소를 틀린 릴리스 (`v4 --fault db`). 새 Pod 가 **Ready 로 통과** → 롤아웃 완료 → 스모크 테스트(실제 DB 조회 API)가 500 으로 실패 → 자동 롤백. 하지만 롤백까지 **약 60초간 1,600건 중 541건 실패**(34%) — 장애가 이미 상담원에게 노출된 뒤였음 |
| **원인** | readiness 에서 DB 를 **의도적으로 뺐기 때문** (아래 설계 판단). 앱 프로세스는 정상이니 readiness 는 UP → K8s 는 "준비됐다"고 판단해 트래픽을 넣고 기존 Pod 를 내림. 스모크 테스트는 *배포가 끝난 뒤* 에 돌기 때문에 이미 늦음 |
| **해결** | **startupProbe 에만 DB 검사를 넣음** — Spring health 그룹 `startup = livenessState + db`, K8s `startupProbe → /actuator/health/startup`. startupProbe 는 **기동 시 한 번 통과하면 다시 실행되지 않는다** → "배포 시점엔 엄격하게, 운영 중엔 관대하게" |
| **결과** | 같은 장애 릴리스(`v6 --fault db`) 재시도: 새 Pod 가 startup 을 통과 못 해 **트래픽을 한 건도 받지 않음** → 롤아웃 타임아웃 → 자동 롤백. **2,600건 중 0건 실패**, v6 응답 0건 |

**왜 readiness 에서 DB 를 뺐나 (설계 판단)**

| readiness 에 DB 포함 시 | readiness 에서 DB 제외 시 (채택) |
|---|---|
| Oracle 이 잠깐 끊기면 **모든 Pod 가 동시에 NotReady** → Service 엔드포인트 0 → CRM 화면 전체 503. 레거시 폴백·화면 정적 리소스까지 전부 죽음 | Pod 는 트래픽을 계속 받고, DB 가 필요한 API 만 실패. 레거시 서킷/폴백 경로는 살아 있음 |
| 공유 의존성 하나가 전체 장애로 증폭 (cascading) | DB 장애는 Prometheus 알람(Day 2~4)으로 감지 |

liveness 는 더 엄격하게 `livenessState` 만 — DB 를 넣으면 DB 장애 때 **전 Pod 재시작 폭주**(재시작해도 DB 는 안 돌아옴, JVM 기동 부하만 추가).
※ 운영 중 Oracle 장애 상황 자체는 이번에 재현하지 않음 (Oracle 재기동 비용) — 위 표는 설계 근거이며 측정값 아님.

### 시나리오 D. CI 가 잡은 실제 결함 — 레거시 카드변경이 새 환경에서만 실패

| | 내용 |
|---|---|
| **증상** | CI 의 전문 테스트에서 HEALTH·조회(INQ_CUST)는 `0000` 성공, **카드변경(UPD_CARD)만 `5001 DATAFILE_WRITE_FAILED`**. compose 운영 환경에서는 한 번도 재현 안 됨 |
| **원인 1** | 이미지에 원장 디렉터리 `/data` 가 없었음. compose 는 볼륨(`legacy_data:/data`)이 디렉터리를 만들어줘서 가려져 있었음 → **"내 환경에선 되는데"의 전형** |
| **원인 2** | 더 나쁜 것: 최초 기동 시 원장 파일 생성이 실패해도 **반환값을 무시하고 `datafile_created` 로그를 남긴 채** 메모리 데이터로 계속 동작. 조회는 되고 갱신만 실패하는 "반쯤 살아 있는" 상태 → HEALTH 도 OK 라 모니터링으로 못 잡음 |
| **해결** | ① Dockerfile 에 `RUN mkdir -p /data` + `VOLUME /data` ② C 코드: 초기 파일 생성 실패 시 `datafile_create_failed` 로그 후 **exit(1)** (fail-fast) |
| **결과** | 디렉터리 없는 경로(`DATA_FILE=/nope/x.dat`)로 기동 → 즉시 exit 1 확인. CI 전체 통과(9초). compose 레거시 재빌드 후 기존 원장 4건 정상 로드 |

> 핵심: 깨끗한 환경에서 매번 돌리는 CI 가 있어야 "볼륨이 우연히 가려준 결함"이 드러난다. 그리고 **실패를 삼키는 코드**가 결함을 장애로 키운다 — 레거시 C 코드 운영에서 반환값 무시가 가장 흔한 원인.

### 시나리오 E. kind 클러스터가 아예 안 뜬다

| | 내용 |
|---|---|
| **증상** | `kind create cluster` 가 1분 27초 뒤 `wait-control-plane ... context deadline exceeded` 로 실패 |
| **원인** | `--retain` 으로 노드를 남겨 kubelet 로그 확인: `kubelet is configured to not run on a host using cgroup v1`. 호스트가 Ubuntu 20.04(cgroup v1)이고 최신 kubelet(v1.37)은 기본값으로 cgroup v1 에서 기동 거부 |
| **해결** | kind 설정의 `kubeadmConfigPatches` 로 `KubeletConfiguration.failCgroupV1: false` (실습 환경 한정 우회). 운영이면 노드 OS 를 cgroup v2 로 올리는 것이 정답 |
| **결과** | 클러스터 기동 성공. 교훈: 에러 메시지(timeout)가 원인이 아니다 → **실패한 컴포넌트의 로그**를 직접 본다 |

### 시나리오 F. K8s Pod 가 compose 망의 Oracle/레거시에 붙어야 한다

| | 내용 |
|---|---|
| **문제** | kind 노드는 자체 docker 네트워크(172.19.0.0/16)에 있어 core_net(10.10.2.0/24)의 Oracle·레거시에 닿지 않음 |
| **해결** | `docker network connect --ip 10.10.2.80 mini-aicc_core_net aicc-control-plane` — 노드에 두 번째 NIC. Pod → 외부 트래픽은 kindnet 이 노드 IP 로 SNAT 하므로 Pod 쪽 변경 없음. 주소는 ConfigMap(`ORACLE_URL`, `LEGACY_HOST`)으로 주입 |
| **결과** | 첫 배포 스모크 테스트(`/api/crm/calls`, Oracle 조회) 통과. 실무의 "K8s 클러스터 → 사내 DB 망" 라우팅과 같은 구조 (방화벽 오픈 신청 대상이 노드 IP 대역이 되는 이유) |

## 3. 배포 파이프라인

```
 push ─▶ CI (GitHub 호스트 러너, 병렬)                      ─▶ image ─▶ CD (self-hosted, core_net 내부)
         ├ crm-api 단위 테스트 (LLM 가드 등)                       SHA 태그   k8s_deploy.sh
         ├ C 레거시 -Werror 빌드 + 전문 테스트(128B/256B)                     ├ 게이트1 rollout status (startup/readiness)
         ├ 파이썬 문법 (stt/console/scripts)                                  ├ 게이트2 스모크 (버전 일치 + DB API)
         └ K8s 매니페스트 스키마 검증 (kubeconform)                            └ 실패 → rollout undo 자동
```

| 파일 | 역할 |
|---|---|
| `.github/workflows/ci.yml` | GitHub Actions 정의. CD 는 `runs-on: [self-hosted, aicc-lab]` + `environment: lab`(승인 게이트 지점) |
| `scripts/ci_local.sh` | 같은 단계를 로컬에서 실행 (`--deploy` 시 배포까지) |
| `scripts/k8s_deploy.sh` | 빌드·적재·Secret·렌더링·2단 게이트·자동 롤백. `--fault crash|db` 로 장애 릴리스 재현 |
| `scripts/k8s_rolling_probe.py` | 배포 중 무중단 측정 |
| `k8s/*.yaml` | kind 설정, Namespace, ConfigMap, Deployment/Service/PDB |

CD 를 self-hosted 로 둔 이유: 배포 대상(Oracle·레거시·PBX)이 사내망에 있음. 통신사 폐쇄망 환경에서도 외부 SaaS 러너가 운영망에 직접 붙지 않고 내부 러너/Jenkins 에이전트가 pull 하는 구조가 일반적.

## 4. 측정 요약

| 상황 | 요청 | 실패 | 비고 |
|---|---|---|---|
| 재시작, preStop·graceful **없음** | 900 ×2 | 25 / 21 (2.5%) | connection reset 이 대부분 |
| 재시작, preStop·graceful **있음** | 900 ×2 | 0 / 0 | |
| 버전 교체 v1→v2 | 1,100 | 0 | p95 39ms, 혼재 8s |
| 장애 릴리스 crash (v3) | 3,000 | 0 | 자동 롤백 1m33s |
| 장애 릴리스 db (v4), 개선 **전** | 1,600 | 541 (34%) | Ready 통과 → 스모크에서야 발견 |
| 장애 릴리스 db (v6), 개선 **후** | 2,600 | 0 | startupProbe 에서 차단 |

## 5. 한계 / 다음

- 단일 노드: 노드 장애·drain(PDB 효과)·Pod anti-affinity 는 검증 안 됨. 멀티 노드는 메모리(가용 ~2GB) 제약
- HPA 미적용: metrics-server 미설치. 상담 피크(월요일 오전, 요금 청구일) 대비 스케일 정책은 설계만
- `kubectl rollout undo` 는 `last-applied-configuration` 을 갱신하지 않음 (실행 시 경고). 이 스크립트는 매 배포 전체 매니페스트를 다시 apply 해서 문제없지만, 운영에선 **GitOps(Argo CD) + git revert 가 롤백의 정답** — 클러스터 상태와 저장소가 어긋나지 않음
- 이미지 레지스트리 없음(`kind load`). 운영은 Harbor 등 사내 레지스트리 + 이미지 서명/취약점 스캔 게이트
- 운영 중 Oracle 장애 시 readiness 동작은 미재현 (시나리오 C 표 참조)
- GitHub Actions: CI 5개 job 실제 통과 ([첫 실행](https://github.com/Choiyoonsou/Mini-AICC/actions/runs/48472106699), 약 2분). CD(deploy) job 은 내부 러너 미등록이라 skip — 실제 배포는 로컬 `ci_local.sh --deploy` 로만 검증

## 6. 설계 판단 요약

- **무중단 배포** → 시나리오 A. readiness 만으로는 안 되고 종료 쪽(preStop + graceful)이 핵심. 없을 때 2.5%, 있을 때 0% 를 직접 측정
- **잘못된 릴리스 대응** → 게이트 2단(롤아웃/스모크) + 자동 롤백. 그리고 시나리오 C: 스모크로 잡았지만 이미 34% 실패 → **검증을 트래픽 이전(startupProbe)으로 당김**
- **헬스체크와 DB 의존성** → liveness ✗, readiness ✗(공유 의존성 → 전체 장애 증폭), startup ✓. 단계마다 질문이 다르다: *살아 있나 / 트래픽 받아도 되나 / 이 버전이 제대로 떴나*
- **컨택센터 워크로드의 K8s 적합성** → 전부 올리지 않는다. 무상태 HTTP 는 K8s, SIP/RTP 는 상태가 Pod 에 묶이고 포트 대역·NAT 문제 → 전용 노드/VM. 1장 표
- **CI 가 잡은 결함** → 시나리오 D. 볼륨이 가려준 결함 + 실패를 삼키는 C 코드
