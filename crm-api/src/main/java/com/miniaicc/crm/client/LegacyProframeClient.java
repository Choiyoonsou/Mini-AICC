package com.miniaicc.crm.client;

import io.github.resilience4j.circuitbreaker.CallNotPermittedException;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import io.github.resilience4j.circuitbreaker.CircuitBreakerConfig;
import io.github.resilience4j.micrometer.tagged.TaggedCircuitBreakerMetrics;
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Timer;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.TimeUnit;

/**
 * C 레거시 영업전산망(Proframe 스타일 고정길이 TCP 전문) 클라이언트.
 * 요청 128B: TR_CODE(8) | PHONE(16) | CALL_ID(24) | PAYLOAD(80)
 * 응답 256B: RES_CODE(4) | TR_CODE(8) | CALL_ID(24) | BODY(220)
 *
 * 서킷브레이커: 레거시가 죽거나 느려지면 매 요청이 타임아웃(2s)까지 기다리며 Screen Pop 을 붙잡는다.
 *  최근 10건 중 50% 이상 실패(또는 1s 초과 지연 80%)면 OPEN -> 20초간 즉시 실패(fail-fast) -> HALF_OPEN 2건으로 회복 확인.
 *  업무 오류(4004 고객없음 등)는 레거시가 정상 응답한 것이므로 실패로 세지 않는다. 5xxx/통신오류만 실패.
 */
@Component
public class LegacyProframeClient {
    private static final Logger log = LoggerFactory.getLogger(LegacyProframeClient.class);
    private static final int REQ_LEN = 128;
    private static final int RES_LEN = 256;

    private final String host;
    private final int port;
    private final int timeoutMs;
    private final Timer legacyTimer;
    private final Counter legacyErr;
    private final CircuitBreaker cb;

    public LegacyProframeClient(
            @Value("${aicc.legacy.host:10.10.2.71}") String host,
            @Value("${aicc.legacy.port:7000}") int port,
            @Value("${aicc.legacy.timeout-ms:2000}") int timeoutMs,
            MeterRegistry registry) {
        this.host = host;
        this.port = port;
        this.timeoutMs = timeoutMs;
        this.legacyTimer = Timer.builder("aicc_crm_legacy_tcp_seconds")
                .description("C 레거시 TCP 전문 왕복 시간")
                .publishPercentileHistogram()
                .register(registry);
        this.legacyErr = Counter.builder("aicc_crm_legacy_tcp_errors_total")
                .description("C 레거시 TCP 통신 오류 건수")
                .register(registry);

        CircuitBreakerConfig cfg = CircuitBreakerConfig.custom()
                .slidingWindowType(CircuitBreakerConfig.SlidingWindowType.COUNT_BASED)
                .slidingWindowSize(10)
                .minimumNumberOfCalls(5)
                .failureRateThreshold(50)
                .slowCallDurationThreshold(Duration.ofMillis(1000))
                .slowCallRateThreshold(80)
                .waitDurationInOpenState(Duration.ofSeconds(20))
                .permittedNumberOfCallsInHalfOpenState(2)
                .automaticTransitionFromOpenToHalfOpenEnabled(true)
                .recordException(e -> e instanceof LegacyFailure)
                .build();
        CircuitBreakerRegistry cbr = CircuitBreakerRegistry.of(cfg);
        this.cb = cbr.circuitBreaker("legacy");
        this.cb.getEventPublisher().onStateTransition(e ->
                log.warn("LEGACY circuit {} ", e.getStateTransition()));
        TaggedCircuitBreakerMetrics.ofCircuitBreakerRegistry(cbr).bindTo(registry);
    }

    public record TelegramResult(String resCode, String trCode, String callId,
                                 Map<String, String> fields, double latencyMs, boolean ok,
                                 String rawRequest, String rawResponse) {
        /** 레거시가 응답 자체를 못 한 경우 (통신오류/BUSY/서킷 OPEN) - 업무 오류(4xxx)와 구분 */
        public boolean unavailable() {
            return resCode.startsWith("5") || "CBOP".equals(resCode);
        }
    }

    /** 레거시 통신 실패 (서킷브레이커가 세는 실패) */
    static class LegacyFailure extends RuntimeException {
        final TelegramResult result;
        LegacyFailure(TelegramResult r) {
            super(r.resCode());
            this.result = r;
        }
    }

    public String circuitState() {
        return cb.getState().name();
    }

    public TelegramResult send(String trCode, String phone, String callId, String payload) {
        try {
            return cb.executeSupplier(() -> {
                TelegramResult r = sendRaw(trCode, phone, callId, payload);
                if (r.unavailable()) throw new LegacyFailure(r);
                return r;
            });
        } catch (LegacyFailure f) {
            return f.result;
        } catch (CallNotPermittedException e) {
            legacyErr.increment();
            return new TelegramResult("CBOP", trCode, callId, Map.of("ERR", "CIRCUIT_OPEN"), 0.0, false, "", "");
        }
    }

    private TelegramResult sendRaw(String trCode, String phone, String callId, String payload) {
        long start = System.nanoTime();
        byte[] req = buildFixedRequest(trCode, phone, callId, payload);
        String rawReq = printable(req, trCode);
        try (Socket socket = new Socket()) {
            // 타임아웃은 '전체 데드라인'으로: 소켓 타임아웃은 연산(connect/read)별이라 각각 2s 면 합계 4s 까지 늘어난다
            // (훈련 실측: 지연 1.5s 주입 시 connect 1.5s + read 1.5s = Screen Pop 3s)
            long deadline = start + timeoutMs * 1_000_000L;
            socket.connect(new InetSocketAddress(host, port), timeoutMs);
            int remain = (int) ((deadline - System.nanoTime()) / 1_000_000L);
            if (remain <= 0) throw new java.net.SocketTimeoutException("deadline exceeded after connect");
            socket.setSoTimeout(remain);
            OutputStream out = socket.getOutputStream();
            out.write(req);
            out.flush();

            byte[] res = new byte[RES_LEN];
            InputStream in = socket.getInputStream();
            int got = 0;
            while (got < RES_LEN) {
                int left = (int) ((deadline - System.nanoTime()) / 1_000_000L);
                if (left <= 0) throw new java.net.SocketTimeoutException("deadline exceeded");
                socket.setSoTimeout(left);
                int r = in.read(res, got, RES_LEN - got);
                if (r < 0) break;
                got += r;
            }
            if (got < RES_LEN) {
                throw new IllegalStateException("short telegram " + got + "/" + RES_LEN + "B");
            }
            long elapsedNs = System.nanoTime() - start;
            legacyTimer.record(elapsedNs, TimeUnit.NANOSECONDS);
            double ms = elapsedNs / 1_000_000.0;

            String resCode = new String(res, 0, 4, StandardCharsets.UTF_8).trim();
            String rTr = new String(res, 4, 8, StandardCharsets.UTF_8).trim();
            String rCall = new String(res, 12, 24, StandardCharsets.UTF_8).trim();
            String body = new String(res, 36, RES_LEN - 36, StandardCharsets.UTF_8).trim();

            Map<String, String> map = new LinkedHashMap<>();
            for (String kv : body.split("\\|")) {
                int idx = kv.indexOf('=');
                if (idx > 0) {
                    map.put(kv.substring(0, idx).trim(), kv.substring(idx + 1).trim());
                }
            }
            boolean ok = "0000".equals(resCode);
            if (!ok) legacyErr.increment();
            return new TelegramResult(resCode, rTr, rCall, map, round(ms), ok, rawReq,
                    new String(res, StandardCharsets.UTF_8));
        } catch (Exception e) {
            legacyErr.increment();
            double ms = (System.nanoTime() - start) / 1_000_000.0;
            log.warn("Legacy C TCP call failed tr={} callId={}: {}", trCode, callId, e.getMessage());
            return new TelegramResult("5000", trCode, callId, Map.of("ERR", String.valueOf(e.getMessage())),
                    round(ms), false, rawReq, "");
        }
    }

    private static double round(double ms) {
        return Math.round(ms * 100.0) / 100.0;
    }

    /** 화면 표시용 전문: 카드번호 등 PAYLOAD 는 마스킹 (전문 로그에 카드 원번호가 남으면 안 됨) */
    private static String printable(byte[] req, String trCode) {
        String s = new String(req, StandardCharsets.UTF_8);
        if ("UPD_CARD".equals(trCode)) {
            s = s.substring(0, 48) + "#".repeat(16) + s.substring(64);
        }
        return s;
    }

    private byte[] buildFixedRequest(String tr, String phone, String callId, String payload) {
        byte[] buf = new byte[REQ_LEN];
        java.util.Arrays.fill(buf, (byte) ' ');
        copyField(buf, 0, 8, tr);
        copyField(buf, 8, 16, phone);
        copyField(buf, 24, 24, callId);
        copyField(buf, 48, 80, payload);
        return buf;
    }

    private void copyField(byte[] dst, int offset, int maxLen, String val) {
        if (val == null) return;
        byte[] src = val.getBytes(StandardCharsets.UTF_8);
        System.arraycopy(src, 0, dst, offset, Math.min(src.length, maxLen));
    }
}
