#!/usr/bin/env bash
# SBC 네트워크 네임스페이스에서 외부망/내부망 패킷을 동시에 캡처
#   ./scripts/capture.sh start [name]   # 백그라운드 캡처 시작
#   ./scripts/capture.sh stop           # 캡처 종료 -> captures/<name>.pcap
#   ./scripts/capture.sh sngrep         # 실시간 SIP 래더 다이어그램
set -euo pipefail

case "${1:-}" in
  start)
    NAME=${2:-call-$(date +%Y%m%d-%H%M%S)}
    # SIP(5060) + RTP 전체. -i any 로 ext/int 두 인터페이스 모두
    docker exec -d sbc tcpdump -i any -s 0 -U -w "/captures/${NAME}.pcap" \
      'udp port 5060 or udp portrange 10000-50000'
    echo "capturing -> captures/${NAME}.pcap"
    ;;
  stop)
    docker exec sbc pkill -INT tcpdump || true
    sleep 1
    ls -lh "$(dirname "$0")"/../captures/*.pcap | tail -3
    ;;
  sngrep)
    docker exec -it sbc sngrep -d any port 5060
    ;;
  *)
    echo "usage: $0 start [name] | stop | sngrep"; exit 1;;
esac
