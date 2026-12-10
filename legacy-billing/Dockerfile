FROM gcc:13-bookworm AS builder
WORKDIR /src
COPY legacy_billing.c .
RUN gcc -O2 -Wall -Wextra -pthread -o /legacy_billing legacy_billing.c

FROM debian:bookworm-slim
COPY --from=builder /legacy_billing /usr/local/bin/legacy_billing
# 원장 디렉터리: 볼륨이 없어도(CI, 단독 실행) 기동 가능하게. 운영은 볼륨 마운트로 영속화
RUN mkdir -p /data
VOLUME /data
EXPOSE 7000 7001
ENTRYPOINT ["/usr/local/bin/legacy_billing"]
