package com.miniaicc.crm.service;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.github.resilience4j.circuitbreaker.CallNotPermittedException;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import io.github.resilience4j.circuitbreaker.CircuitBreakerConfig;
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.github.resilience4j.micrometer.tagged.TaggedCircuitBreakerMetrics;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Timer;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.*;
import java.util.function.BiConsumer;

/**
 * AICC 상담 어시스트.
 *
 * - 실시간(발화마다): 규칙 엔진만 사용 (수 ms). CPU LLM 은 발화마다 돌리기엔 느리고(수 초) STT 와 CPU 를 다툰다.
 * - 통화 종료 후: 규칙 요약을 즉시 저장 -> LLM(qwen2.5 0.5B, CPU) 구조화 추출을 비동기로 수행해 덮어쓴다.
 *   . 자유 요약 대신 JSON 필드 추출: 소형 모델은 자유 요약에서 환각/누락이 잦았고(실측, docs/day5.md) 추출은 안정적
 *   . 검증: 금액은 전사에 '그대로' 있는 것만 인정, 출력에 숫자열이 남으면 마스킹 (LLM 출력도 PII 재검사)
 *   . 큐 상한 / 타임아웃 / 서킷브레이커: LLM 장애·지연 시 규칙 요약이 그대로 남는다 (상담 연속성)
 *   . 부하 연동 지연 실행: 진행 중 통화가 STT 용량 이상이면 LLM 을 미룬다. cpus/cpu_shares 로 묶어도 같은 CPU 의
 *     메모리 대역폭·전력 한도를 공유해 Whisper 가 24% 느려졌고, 동시 2통화(용량 경계)에서 STT p95 4.2s -> 5.7s (SLO 5s 초과)가 됐다 (docs/day5.md)
 */
@Service
public class AiAgentService {
    private static final Logger log = LoggerFactory.getLogger(AiAgentService.class);
    private static final ObjectMapper JSON = new ObjectMapper();
    /** 프롬프트는 파일로 관리 (평가 스크립트 scripts/eval_llm.py 와 동일 파일 사용 -> 평가와 운영의 프롬프트 불일치 방지) */
    private static final String SYS_PROMPT = loadPrompt();
    /** 한국어 금액 표현: "3만 2000원", "3만 2천 원", "32,000원", "5천원" */
    private static final java.util.regex.Pattern WON = java.util.regex.Pattern.compile(
            "(\\d[\\d,]*)\\s*만(?:\\s*(\\d[\\d,]*)\\s*천)?(?:\\s*(\\d[\\d,]*))?\\s*원?"
            + "|(\\d[\\d,]*)\\s*천\\s*원?|(\\d[\\d,]*)\\s*원");

    /** 텍스트 안의 금액 표현을 모두 원 단위 숫자로 */
    static List<Long> amountsIn(String text) {
        List<Long> out = new ArrayList<>();
        var m = WON.matcher(text == null ? "" : text);
        while (m.find()) {
            if (m.group(1) != null) {
                out.add(num(m.group(1)) * 10_000 + (m.group(2) != null ? num(m.group(2)) * 1000 : 0)
                        + (m.group(3) != null ? num(m.group(3)) : 0));
            } else if (m.group(4) != null) {
                out.add(num(m.group(4)) * 1000);
            } else {
                out.add(num(m.group(5)));
            }
        }
        return out;
    }

    private static long num(String s) {
        return Long.parseLong(s.replace(",", ""));
    }

    private static String loadPrompt() {
        try (var in = AiAgentService.class.getResourceAsStream("/prompts/summary_system.txt")) {
            return new String(Objects.requireNonNull(in).readAllBytes(), java.nio.charset.StandardCharsets.UTF_8);
        } catch (Exception e) {
            throw new IllegalStateException("prompts/summary_system.txt 로드 실패", e);
        }
    }

    private final String llmBase;
    private final String llmModel;
    private final int timeoutMs;
    private final HttpClient http;
    private final MeterRegistry registry;
    private final Counter intentCounter;
    private final Timer llmTimer;
    private final CircuitBreaker cb;
    private final ThreadPoolExecutor llmPool;
    private volatile java.util.function.IntSupplier activeCalls = () -> 0;
    private final int deferAtActiveCalls;
    private final long maxDeferMs;

    public AiAgentService(
            @Value("${aicc.llm.api-url:}") String llmBase,
            @Value("${aicc.llm.model:qwen2.5:0.5b}") String llmModel,
            @Value("${aicc.llm.timeout-ms:30000}") int timeoutMs,
            MeterRegistry registry) {
        this(llmBase, llmModel, timeoutMs, 2, 300_000, registry);
    }

    @org.springframework.beans.factory.annotation.Autowired
    public AiAgentService(
            @Value("${aicc.llm.api-url:}") String llmBase,
            @Value("${aicc.llm.model:qwen2.5:0.5b}") String llmModel,
            @Value("${aicc.llm.timeout-ms:30000}") int timeoutMs,
            @Value("${aicc.llm.defer-at-active-calls:2}") int deferAtActiveCalls,
            @Value("${aicc.llm.max-defer-ms:300000}") long maxDeferMs,
            MeterRegistry registry) {
        this.deferAtActiveCalls = deferAtActiveCalls;
        this.maxDeferMs = maxDeferMs;
        this.llmBase = llmBase == null ? "" : llmBase.replaceAll("/+$", "");
        this.llmModel = llmModel;
        this.timeoutMs = timeoutMs;
        this.registry = registry;
        this.http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2)).build();
        this.intentCounter = Counter.builder("aicc_llm_intent_classified_total")
                .description("실시간 의도 분류 건수 (규칙 엔진)").register(registry);
        this.llmTimer = Timer.builder("aicc_llm_summary_seconds")
                .description("통화 종료 후 LLM 요약 소요 시간").publishPercentileHistogram().register(registry);
        for (String r : List.of("disabled", "queue_full", "circuit_open", "timeout_or_error", "invalid_output")) {
            Counter.builder("aicc_llm_fallback_total").tag("reason", r).register(registry);
        }
        Counter.builder("aicc_llm_hallucination_dropped_total")
                .description("전사에 없는 금액 등 검증 실패로 제거된 LLM 출력 항목").register(registry);

        CircuitBreakerConfig cfg = CircuitBreakerConfig.custom()
                .slidingWindowSize(5).minimumNumberOfCalls(3).failureRateThreshold(60)
                .waitDurationInOpenState(Duration.ofSeconds(60))
                .automaticTransitionFromOpenToHalfOpenEnabled(true).build();
        CircuitBreakerRegistry cbr = CircuitBreakerRegistry.of(cfg);
        this.cb = cbr.circuitBreaker("llm");
        TaggedCircuitBreakerMetrics.ofCircuitBreakerRegistry(cbr).bindTo(registry);
        // 워커 1개 + 대기 20건: Ollama 도 동시 1건(OLLAMA_NUM_PARALLEL=1). 넘치면 규칙 요약 유지
        this.llmPool = new ThreadPoolExecutor(1, 1, 0, TimeUnit.SECONDS, new ArrayBlockingQueue<>(20));
        registry.gauge("aicc_llm_queue_depth", llmPool, p -> p.getQueue().size() + p.getActiveCount());
    }

    /** 진행 중 통화 수 공급자 (CTI 가 아는 값: TB_CALL_HISTORY ACTIVE) */
    public void setActiveCallProbe(java.util.function.IntSupplier probe) {
        this.activeCalls = probe;
    }

    /** 통화가 STT 용량 이상 진행 중이면 대기. 최대 maxDeferMs 후에는 실행 (규칙 요약은 이미 저장돼 있음) */
    private long waitForQuietCpu(String callId) throws InterruptedException {
        long t0 = System.currentTimeMillis();
        boolean logged = false;
        while (System.currentTimeMillis() - t0 < maxDeferMs) {
            int active;
            try {
                active = activeCalls.getAsInt();
            } catch (Exception e) {
                break;
            }
            if (active < deferAtActiveCalls) break;
            if (!logged) {
                log.info("LLM defer call={} - 진행 중 통화 {}건 (기준 {}) : STT 우선", callId, active, deferAtActiveCalls);
                registry.counter("aicc_llm_deferred_total").increment();
                logged = true;
            }
            Thread.sleep(3000);
        }
        return System.currentTimeMillis() - t0;
    }

    public boolean llmEnabled() {
        return !llmBase.isBlank();
    }

    public String llmModel() {
        return llmModel;
    }

    // ------------------------------------------------------------ 실시간 (규칙)
    public Map<String, Object> analyzeUtterance(String role, String text) {
        intentCounter.increment();
        String t = text == null ? "" : text;
        String intent = "일반문의";
        String recommend = "고객 발화를 경청하고 본인 확인 후 요청 사항을 안내하세요.";
        boolean escalateToHuman = false;

        if (t.contains("카드") || t.contains("자동이체") || t.contains("결제")) {
            intent = "자동이체_카드변경";
            recommend = "본인 확인 완료 시 [카드변경] 으로 원장(레거시) 반영 후 차세대 동기화를 진행하세요. (카드번호 마스킹 필수)";
        } else if (t.contains("로밍") || t.contains("로링") || t.contains("일본") || t.contains("해외")) {
            intent = "해외로밍_요금문의";
            recommend = "당월 해외 데이터 로밍 부과 내역을 안내하고, 다음 출국 시 로밍 요금제를 추천하세요.";
        } else if (t.contains("요금") || t.contains("청구") || t.contains("많이")) {
            intent = "요금_청구문의";
            recommend = "Screen Pop 의 기본료와 추가 부과 내역(로밍/부가서비스)을 확인해 안내하세요.";
        } else if (t.contains("장애") || t.contains("끊") || t.contains("안 들") || t.contains("안들")) {
            intent = "통화품질_장애신고";
            recommend = "통화 품질 장애 접수: 발신번호와 SIP Call-ID 를 기록하고 NOC 로 티켓 이관하세요.";
            escalateToHuman = true;
        }
        Map<String, Object> res = new LinkedHashMap<>();
        res.put("intent", intent);
        res.put("recommend", recommend);
        res.put("escalate", escalateToHuman);
        res.put("engine", "RULE");
        return res;
    }

    // ------------------------------------------------------------ 통화 종료 후 요약
    /** 규칙 요약 (즉시, 항상 성공) */
    public String summarizeCall(List<String> lines, String lastIntent) {
        if (lines == null || lines.isEmpty()) {
            return "[" + lastIntent + "] 음성 발화 내역 없음";
        }
        String joined = String.join(" ", lines);
        StringBuilder sb = new StringBuilder();
        sb.append("[").append(lastIntent).append("] ");
        if (joined.contains("요금") || joined.contains("로밍") || joined.contains("로링")) {
            sb.append("요금 문의 → 해외 로밍 부과 내역 안내. ");
        }
        if (joined.contains("카드") || joined.contains("자동이체")) {
            sb.append("자동이체 카드 변경 요청 → 처리. ");
        }
        if (sb.length() <= lastIntent.length() + 4) {
            sb.append("총 ").append(lines.size()).append("건 발화 상담 완료.");
        }
        return sb.toString().trim();
    }

    /**
     * LLM 요약을 비동기로 요청. 성공 시 onDone(summary, elapsedMs) 호출. 실패/거부 시 아무것도 하지 않음(규칙 요약 유지).
     * @param dialog "상담원: ..." / "고객: ..." 형태의 마스킹된 전사
     */
    public void summarizeAsync(String callId, String intent, List<String> dialog, BiConsumer<String, Long> onDone) {
        if (!llmEnabled()) {
            fallback("disabled");
            return;
        }
        if (dialog.isEmpty()) return;
        try {
            llmPool.execute(() -> {
                long deferred;
                try {
                    deferred = waitForQuietCpu(callId);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    return;
                }
                if (deferred > 1000) registry.timer("aicc_llm_defer_seconds").record(deferred, TimeUnit.MILLISECONDS);
                long t0 = System.nanoTime();
                try {
                    String summary = cb.executeCallable(() -> callLlm(intent, dialog));
                    long ms = (System.nanoTime() - t0) / 1_000_000;
                    llmTimer.record(ms, TimeUnit.MILLISECONDS);
                    onDone.accept(summary, ms);
                    log.info("LLM summary call={} {}ms (대기 {}ms): {}", callId, ms, deferred, summary);
                } catch (CallNotPermittedException e) {
                    fallback("circuit_open");
                } catch (InvalidOutput e) {
                    fallback("invalid_output");
                    log.warn("LLM output rejected call={}: {}", callId, e.getMessage());
                } catch (Exception e) {
                    fallback("timeout_or_error");
                    log.warn("LLM summary failed call={} - 규칙 요약 유지: {}", callId, e.toString());
                }
            });
        } catch (RejectedExecutionException e) {
            fallback("queue_full");
            log.warn("LLM queue full - call={} 규칙 요약 유지", callId);
        }
    }

    static class InvalidOutput extends RuntimeException {
        InvalidOutput(String m) { super(m); }
    }

    private String callLlm(String intent, List<String> dialog) throws Exception {
        String conv = String.join("\n", dialog);
        ObjectNode body = JSON.createObjectNode();
        body.put("model", llmModel).put("stream", false).put("format", "json").put("keep_alive", "24h");
        body.putObject("options").put("temperature", 0).put("num_predict", 200).put("num_thread", 2);
        var msgs = body.putArray("messages");
        msgs.addObject().put("role", "system").put("content", SYS_PROMPT);
        msgs.addObject().put("role", "user").put("content", conv);

        HttpRequest req = HttpRequest.newBuilder(URI.create(llmBase + "/api/chat"))
                .timeout(Duration.ofMillis(timeoutMs))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(body)))
                .build();
        HttpResponse<String> resp = http.send(req, HttpResponse.BodyHandlers.ofString());
        if (resp.statusCode() != 200) {
            throw new IllegalStateException("LLM HTTP " + resp.statusCode());
        }
        String content = JSON.readTree(resp.body()).path("message").path("content").asText();
        return buildSummary(intent, content, conv);
    }

    /** LLM JSON -> 검증 -> 템플릿 요약. 패키지 공개: 단위 테스트 대상 */
    String buildSummary(String intent, String llmJson, String transcript) {
        JsonNode j;
        try {
            j = JSON.readTree(llmJson);
        } catch (Exception e) {
            throw new InvalidOutput("not JSON");
        }
        String inquiry = clean(j.path("inquiry").asText(null));
        if (inquiry == null) throw new InvalidOutput("no inquiry");
        // 상담원 발화를 그대로 베낀 '문의' 는 요약이 아니다 (0.5B 실측에서 발생)
        for (String line : transcript.split("\n")) {
            if (inquiry.length() >= 10 && line.startsWith("상담원: ") && line.contains(inquiry)) {
                throw new InvalidOutput("inquiry copied from agent line: " + inquiry);
            }
        }

        // 금액 검증: 표기는 달라도(3만 2000원 / 32000원) '값'이 전사에 있어야 인정. 없으면 환각 -> 버림
        Set<Long> spoken = new HashSet<>(amountsIn(transcript));
        Set<String> amounts = new LinkedHashSet<>();
        for (JsonNode a : j.path("amounts")) {
            String v = a.asText("").trim();
            if (v.isEmpty()) continue;
            List<Long> vals = amountsIn(v);
            if (!vals.isEmpty() && spoken.contains(vals.get(0))) {
                amounts.add(String.format("%,d원", vals.get(0)));
            } else {
                registry.counter("aicc_llm_hallucination_dropped_total").increment();
                log.warn("LLM amount not in transcript, dropped: {} (transcript amounts={})", v, spoken);
            }
        }
        List<String> actions = new ArrayList<>();
        for (JsonNode a : j.path("actions")) {
            String v = clean(a.asText(null));
            if (v != null) actions.add(v);
        }
        String followup = clean(j.path("followup").asText(null));

        StringBuilder sb = new StringBuilder("[").append(intent).append("] 문의: ").append(inquiry);
        if (!amounts.isEmpty()) sb.append(" / 금액: ").append(String.join(", ", amounts));
        if (!actions.isEmpty()) sb.append(" / 처리: ").append(String.join(", ", actions));
        if (followup != null) sb.append(" / 후속: ").append(followup);
        String s = sb.toString();
        return s.length() > 300 ? s.substring(0, 300) : s;
    }

    /** null/"null" 제거 + 6자리 이상 숫자열 마스킹 (LLM 출력의 PII 재검사) */
    private static String clean(String v) {
        if (v == null) return null;
        v = v.trim();
        if (v.isEmpty() || "null".equalsIgnoreCase(v)) return null;
        return v.replaceAll("\\d[\\d -]{4,}\\d", "***");
    }

    private void fallback(String reason) {
        registry.counter("aicc_llm_fallback_total", "reason", reason).increment();
    }
}
