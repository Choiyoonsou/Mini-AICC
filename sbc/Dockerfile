FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        kamailio kamailio-extra-modules kamailio-websocket-modules \
        sngrep tcpdump tshark iproute2 iputils-ping \
    && rm -rf /var/lib/apt/lists/*
# -DD: 포그라운드, -E: 로그를 stderr 로 (docker logs 로 확인)
# rtpengine(같은 네트워크 네임스페이스) 기동 대기 후 시작
CMD ["sh", "-c", "sleep 3; exec kamailio -DD -E -f /etc/kamailio/kamailio.cfg"]
