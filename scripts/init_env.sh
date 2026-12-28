#!/usr/bin/env bash
# .env 에 없는 비밀값만 만들어 추가한다 (기존 값은 바꾸지 않음, 값은 출력하지 않음)
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
touch .env && chmod 600 .env
[[ -z "$(tail -c1 .env)" ]] || echo >> .env
add() { grep -q "^$1=" .env || { printf '%s=%s\n' "$1" "$2" >> .env; echo "추가: $1"; }; }
add ORACLE_PASSWORD   "Sys$(openssl rand -hex 8)"
add AICC_DB_PASSWORD  "Aicc$(openssl rand -hex 8)"
add RECORDING_AES_KEY "$(openssl rand -base64 32)"
# CRM 로그인 (agent1 / qa_supervisor / ops_admin)
for k in CRM_PW_AGENT CRM_PW_QA CRM_PW_OPS; do add $k "$(openssl rand -hex 10)"; done
# 서비스 토큰 (STT / 보이스봇 / 운영 스크립트)
for k in CRM_TOKEN_STT CRM_TOKEN_BOT CRM_TOKEN_OPS; do add $k "$(openssl rand -hex 24)"; done
echo "비밀값 준비 완료 (.env)"
