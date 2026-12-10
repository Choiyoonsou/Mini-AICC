#!/usr/bin/env bash
# .github/workflows/ci.yml 과 같은 단계를 로컬에서 순서대로 실행. 하나라도 실패하면 중단 (배포하지 않음)
#   ./scripts/ci_local.sh            # CI 만
#   ./scripts/ci_local.sh --deploy   # CI 통과 시 kind 배포까지 (태그 = git 커밋 SHA, 커밋 전이면 시각)
set -euo pipefail
cd "$(dirname "$0")/.."
step() { printf '\n== %s ==\n' "$*"; }
T0=$(date +%s)

step "crm-api unit test (maven 컨테이너)"
docker run --rm -v "$PWD/crm-api":/src -v mini-aicc-m2:/root/.m2 -w /tmp maven:3.9-eclipse-temurin-21 \
  sh -c 'cp -r /src /tmp/b && cd /tmp/b && rm -rf target && mvn -q -B test && echo "tests OK"'

step "legacy C build -Werror + 전문 테스트"
docker run --rm -v "$PWD/legacy-billing":/src:ro gcc:13-bookworm \
  gcc -O2 -Wall -Wextra -Werror -pthread -o /tmp/lb /src/legacy_billing.c && echo "build OK"
docker build -q -t legacy-ci legacy-billing >/dev/null
docker rm -f legacy-ci >/dev/null 2>&1 || true
docker run -d --name legacy-ci -p 127.0.0.1:17000:7000 legacy-ci >/dev/null
trap 'docker rm -f legacy-ci >/dev/null 2>&1 || true' EXIT
for i in $(seq 1 20); do (echo > /dev/tcp/127.0.0.1/17000) 2>/dev/null && break; sleep 0.5; done
python3 legacy-billing/test_protocol.py 127.0.0.1 17000

step "python syntax"
python3 -m compileall -q stt/app stt/tools console scripts voicebot tts && echo "syntax OK"

step "k8s manifest (server dry-run)"
kubectl --context kind-aicc apply --dry-run=server -f k8s/namespace.yaml -f k8s/configmap.yaml -f k8s/crm-api.yaml

echo -e "\nCI PASSED ($(( $(date +%s) - T0 ))s)"
if [[ "${1:-}" == "--deploy" ]]; then
  step "deploy"
  ./scripts/k8s_deploy.sh "$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d-%H%M%S)"
fi
