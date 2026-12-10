FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        asterisk asterisk-core-sounds-en-wav iproute2 \
    && rm -rf /var/lib/apt/lists/*
# -f: 포그라운드, -vvv: verbose
CMD ["asterisk", "-f", "-vvv", "-U", "asterisk", "-G", "asterisk"]
