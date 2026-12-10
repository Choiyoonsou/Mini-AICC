#!/usr/bin/env bash
# 휴대폰(Linphone) 연결: up = 열기, down = 닫기, info = 앱 설정값(비밀번호 포함) 표시
set -euo pipefail
cd "$(dirname "$0")/.."
touch .env; chmod 600 .env
setenv() { sed -i "/^$1=/d" .env; echo "$1=$2" >> .env; }
getenv() { sed -n "s/^$1=//p" .env; }
case "${1:-info}" in
  up)
    ip=$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')   # 현재 와이파이 IP (바뀌면 다시 up)
    [ -n "$ip" ] || { echo "네트워크 IP 를 찾지 못했습니다"; exit 1; }
    [ -n "$(tail -c1 .env)" ] && echo >> .env
    setenv LAN_IP "$ip"
    [ -n "$(getenv LINPHONE_USER)" ] || setenv LINPHONE_USER 01012345678
    [ -n "$(getenv LINPHONE_PASS)" ] || setenv LINPHONE_PASS "$(LC_ALL=C tr -dc 'a-hjkmnp-z2-9' < /dev/urandom | head -c 12 || true)"
    docker compose --profile linphone up -d --force-recreate --no-deps sbc-lan rtpengine-lan
    echo "열림: $ip:5070/udp  (설정값: scripts/linphone.sh info, 닫기: scripts/linphone.sh down)" ;;
  down) docker rm -f rtpengine-lan sbc-lan; echo "닫힘" ;;
  info)
    echo "Linphone 앱 > '서드파티 SIP 계정' 로그인"
    echo "  사용자 이름 : $(getenv LINPHONE_USER)"
    echo "  비밀번호    : $(getenv LINPHONE_PASS)"
    echo "  도메인      : $(getenv LAN_IP):5070"
    echo "  전송 방식   : UDP"
    echo "  거는 번호   : 114   (본인확인 생년월일 900101)" ;;
  *) echo "사용법: $0 up|down|info"; exit 1 ;;
esac
