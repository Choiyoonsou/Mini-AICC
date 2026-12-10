FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        rtpengine-daemon iproute2 \
    && rm -rf /var/lib/apt/lists/*
# 커널 포워딩 모듈 없이 유저스페이스 모드(table=-1)로 동작
CMD ["rtpengine", "--config-file=/etc/rtpengine/rtpengine.conf", "--foreground", "--log-stderr"]
