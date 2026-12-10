#!/usr/bin/env bash
# 고객 -> SBC -> 1588 발신
#   ./scripts/call.sh                 # 1콜, 상담 대화 76초
#   ./scripts/call.sh 10 2 20000      # 총 10콜, 동시 2콜, 통화 20초
#   CPS=5 ./scripts/call.sh 100 50    # 초당 5콜로 부하
set -euo pipefail

TOTAL=${1:-1}
CONCURRENT=${2:-1}
DURATION_MS=${3:-76000}          # TTS 상담 대화 길이(74s) + 여유
CPS=${CPS:-1}
SERVICE=${SERVICE:-1588}

docker exec customer sipp 10.10.1.20:5060 \
  -sf /scenarios/uac_customer.xml -s "$SERVICE" \
  -i 10.10.1.10 -p 5060 -mi 10.10.1.10 \
  -min_rtp_port 40000 -max_rtp_port 40999 \
  -m "$TOTAL" -l "$CONCURRENT" -r "$CPS" -d "$DURATION_MS" \
  -nostdin -trace_err -trace_stat -fd 5 -trace_screen

echo
echo "== SIPp 결과 요약 (captures/sipp-customer) =="
tail -n 40 "$(ls -t "$(dirname "$0")"/../captures/sipp-customer/*screen.log | head -1)" 2>/dev/null \
  | grep -E "Successful call|Failed call|Call Length|Response Time|Total" || true
