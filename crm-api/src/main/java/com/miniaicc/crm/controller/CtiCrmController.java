package com.miniaicc.crm.controller;

import com.miniaicc.crm.service.AiAgentService;
import com.miniaicc.crm.service.RecordingCryptoService;
import com.miniaicc.crm.service.StranglerBillingService;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.*;

import java.security.Principal;
import java.util.*;

@RestController
@RequestMapping("/api")
public class CtiCrmController {
    private static final Logger log = LoggerFactory.getLogger(CtiCrmController.class);

    private final JdbcTemplate jdbc;
    private final StranglerBillingService billing;
    private final AiAgentService ai;
    private final RecordingCryptoService crypto;
    private final Counter ctiCallsCounter;

    public CtiCrmController(JdbcTemplate jdbc, StranglerBillingService billing,
                            AiAgentService ai, RecordingCryptoService crypto,
                            MeterRegistry registry) {
        this.jdbc = jdbc;
        this.billing = billing;
        this.ai = ai;
        this.crypto = crypto;
        // LLM 은 진행 중 통화가 많으면 미룬다. 10분 넘은 ACTIVE 는 비정상 종료로 보고 제외
        ai.setActiveCallProbe(() -> jdbc.queryForObject(
                "SELECT COUNT(*) FROM TB_CALL_HISTORY WHERE STATUS = 'ACTIVE' " +
                "AND STARTED_AT > CURRENT_TIMESTAMP - INTERVAL '10' MINUTE", Integer.class));
        this.ctiCallsCounter = Counter.builder("aicc_cti_calls_total")
                .description("CTI 착신 처리 건수")
                .register(registry);
    }

    /** 로그인한 사용자 (화면 표시용) */
    @GetMapping("/me")
    public Map<String, Object> me(Principal who) {
        return Map.of("name", who.getName());
    }

    // ---------------- CTI Agent State & ACD ----------------
    @GetMapping("/cti/agents")
    public List<Map<String, Object>> listAgents() {
        return jdbc.queryForList(
                "SELECT AGENT_ID, AGENT_NAME, SKILL_GROUP, CTI_STATE, CURRENT_CALL, UPDATED_AT FROM TB_AGENT ORDER BY AGENT_ID");
    }

    @PostMapping("/cti/agents/{agentId}/state")
    public Map<String, Object> setAgentState(@PathVariable String agentId, @RequestBody Map<String, String> body) {
        String state = body.getOrDefault("state", "READY").toUpperCase();
        if (!List.of("READY", "BUSY", "ACW", "OFFLINE").contains(state)) {
            throw new IllegalArgumentException("Invalid CTI state: " + state);
        }
        jdbc.update("UPDATE TB_AGENT SET CTI_STATE = ?, CURRENT_CALL = CASE WHEN ? = 'READY' THEN NULL ELSE CURRENT_CALL END, UPDATED_AT = CURRENT_TIMESTAMP WHERE AGENT_ID = ?",
                state, state, agentId);
        return Map.of("agentId", agentId, "state", state);
    }

    @PostMapping("/cti/acd/assign")
    public Map<String, Object> acdAssign(@RequestParam(defaultValue = "BILLING_ROAMING") String skill) {
        // 후처리(ACW) 자동 종료: 15초 후 READY (실제 CTI 의 ACW 타이머). 데모에선 상담원이 수동 전환할 사람이 없음
        jdbc.update("UPDATE TB_AGENT SET CTI_STATE = 'READY', UPDATED_AT = CURRENT_TIMESTAMP " +
                "WHERE CTI_STATE = 'ACW' AND UPDATED_AT < CURRENT_TIMESTAMP - INTERVAL '15' SECOND");
        // 이미 종료된 통화에 묶인 BUSY 해제 (call-end 유실 등 상태 불일치 자가 복구)
        jdbc.update("UPDATE TB_AGENT a SET CTI_STATE = 'READY', CURRENT_CALL = NULL, UPDATED_AT = CURRENT_TIMESTAMP " +
                "WHERE CTI_STATE = 'BUSY' AND EXISTS (SELECT 1 FROM TB_CALL_HISTORY c WHERE c.CALL_ID = a.CURRENT_CALL AND c.STATUS = 'ENDED')");
        List<Map<String, Object>> ready = jdbc.queryForList(
                "SELECT AGENT_ID, AGENT_NAME, SKILL_GROUP FROM TB_AGENT WHERE CTI_STATE = 'READY' " +
                "ORDER BY CASE WHEN SKILL_GROUP = ? THEN 0 ELSE 1 END, UPDATED_AT ASC FETCH FIRST 1 ROWS ONLY",
                skill);
        if (ready.isEmpty()) {
            return Map.of("assigned", false, "reason", "NO_READY_AGENT");
        }
        return Map.of("assigned", true, "agent", ready.get(0));
    }

    // ---------------- STT -> CRM/CTI Webhooks ----------------
    @PostMapping("/cti/call-start")
    public Map<String, Object> onCallStart(@RequestBody Map<String, Object> body) {
        String callId = String.valueOf(body.get("call_id"));
        String sipCallId = String.valueOf(body.getOrDefault("sip_call_id", ""));
        String caller = String.valueOf(body.getOrDefault("caller", "01012340001"));
        String pbxNode = String.valueOf(body.getOrDefault("pbx_node", "pbx1"));
        String agentId = String.valueOf(body.getOrDefault("agent_id", "agent1"));
        String channel = String.valueOf(body.getOrDefault("channel", "AGENT"));   // BOT: AI 보이스봇이 먼저 받은 호
        // 통화 실제 시작 시각 (epoch 초). 재적재 시 '적재 시각'이 아닌 '통화 시각'으로 남기기 위함
        double startedEpoch = Double.parseDouble(String.valueOf(body.getOrDefault("started", System.currentTimeMillis() / 1000.0)));
        java.sql.Timestamp startedAt = new java.sql.Timestamp((long) (startedEpoch * 1000));

        ctiCallsCounter.increment();
        jdbc.update(
                "MERGE INTO TB_CALL_HISTORY t USING (SELECT ? AS CALL_ID FROM DUAL) s " +
                "ON (t.CALL_ID = s.CALL_ID) " +
                "WHEN NOT MATCHED THEN INSERT (CALL_ID, SIP_CALL_ID, PBX_NODE, CALLER, AGENT_ID, STATUS, STARTED_AT, CHANNEL) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
                callId, callId, sipCallId, pbxNode, caller, agentId, startedAt, channel);
        jdbc.update("UPDATE TB_AGENT SET CTI_STATE = 'BUSY', CURRENT_CALL = ?, UPDATED_AT = CURRENT_TIMESTAMP WHERE AGENT_ID = ?",
                callId, agentId);

        // Screen Pop 시점에 자동으로 Strangler Fig SHADOW 고객 조회 수행!
        Map<String, Object> customerInfo = billing.inquireCustomer(caller, null, callId);
        log.info("CTI CALL_START call_id={} sip_call_id={} pbx={} caller={} parity={}",
                callId, sipCallId, pbxNode, caller, customerInfo.get("parityMatch"));
        return Map.of("status", "OK", "callId", callId, "screenPop", customerInfo);
    }

    @PostMapping("/cti/utterance")
    public Map<String, Object> onUtterance(@RequestBody Map<String, Object> body) {
        String callId = String.valueOf(body.get("call_id"));
        String role = String.valueOf(body.getOrDefault("role", "customer"));
        double tStart = Double.parseDouble(String.valueOf(body.getOrDefault("t_start", "0")));
        double tEnd = Double.parseDouble(String.valueOf(body.getOrDefault("t_end", "0")));
        String text = String.valueOf(body.getOrDefault("text", ""));
        String pii = String.valueOf(body.getOrDefault("pii", ""));
        int latencyMs = Integer.parseInt(String.valueOf(body.getOrDefault("latency_ms", "0")));

        jdbc.update(
                "INSERT INTO TB_UTTERANCE (CALL_ID, ROLE, T_START, T_END, TEXT_MASKED, PII_TAGS, LATENCY_MS) " +
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                callId, role, tStart, tEnd, text, pii, latencyMs);

        if (pii != null && !pii.isBlank() && !"[]".equals(pii)) {
            jdbc.update("UPDATE TB_CALL_HISTORY SET PII_MASKED_CNT = PII_MASKED_CNT + 1 WHERE CALL_ID = ?", callId);
        }

        Map<String, Object> aiRes = ai.analyzeUtterance(role, text);
        if ("customer".equals(role) && !"일반문의".equals(aiRes.get("intent"))) {
            jdbc.update("UPDATE TB_CALL_HISTORY SET INTENT = ?, AI_RECOMMEND = ? WHERE CALL_ID = ?",
                    aiRes.get("intent"), aiRes.get("recommend"), callId);
        }
        return Map.of("status", "OK", "ai", aiRes);
    }

    @PostMapping("/cti/call-end")
    public Map<String, Object> onCallEnd(@RequestBody Map<String, Object> body) {
        String callId = String.valueOf(body.get("call_id"));
        double duration = Double.parseDouble(String.valueOf(body.getOrDefault("duration_sec", "0")));
        String recording = String.valueOf(body.getOrDefault("recording", ""));
        if (!recording.isBlank()) recording = crypto.safePath(recording).toString();   // 녹취 폴더 밖이면 400

        List<String> lines = jdbc.queryForList(
                "SELECT TEXT_MASKED FROM TB_UTTERANCE WHERE CALL_ID = ? ORDER BY T_START", String.class, callId);
        List<String> intents = jdbc.queryForList(
                "SELECT NVL(INTENT, '일반상담') FROM TB_CALL_HISTORY WHERE CALL_ID = ?", String.class, callId);
        String intent = intents.isEmpty() ? "일반상담" : intents.get(0);
        String summary = ai.summarizeCall(lines, intent);     // 규칙 요약: 즉시 저장 (LLM 이 실패해도 요약은 남는다)
        List<String> engines = jdbc.queryForList(
                "SELECT NVL(SUMMARY_ENGINE, '-') FROM TB_CALL_HISTORY WHERE CALL_ID = ?", String.class, callId);
        boolean botSummarized = !engines.isEmpty() && "BOT".equals(engines.get(0));

        jdbc.update(
                "UPDATE TB_CALL_HISTORY SET STATUS = 'ENDED', ENDED_AT = CURRENT_TIMESTAMP, " +
                "DURATION_SEC = ?, RECORDING_PATH = ?, " +
                "AI_SUMMARY = CASE WHEN SUMMARY_ENGINE = 'BOT' THEN AI_SUMMARY ELSE ? END, " +
                "SUMMARY_ENGINE = CASE WHEN SUMMARY_ENGINE = 'BOT' THEN 'BOT' ELSE 'RULE' END, " +
                "ENCRYPTED_YN = CASE WHEN ? LIKE '%.enc' THEN 'Y' ELSE 'N' END WHERE CALL_ID = ?",
                duration, recording, summary, recording, callId);
        jdbc.update("UPDATE TB_AGENT SET CTI_STATE = 'ACW', CURRENT_CALL = NULL, UPDATED_AT = CURRENT_TIMESTAMP WHERE CURRENT_CALL = ?",
                callId);

        // 통화 종료 시 자동 AES-256-GCM 암호화 시도
        boolean encrypted = false;
        if (recording.endsWith(".wav")) {
            try {
                crypto.encryptRecording(callId, recording, "system-auto");
                encrypted = true;
            } catch (Exception e) {
                log.warn("Auto-encrypt skipped for call {}: {}", callId, e.getMessage());
            }
        }
        // LLM 요약: 비동기 (웹훅 응답을 붙잡지 않음). 성공하면 규칙 요약을 덮어쓴다
        List<String> dialog = jdbc.queryForList(
                "SELECT CASE ROLE WHEN 'agent' THEN '상담원: ' WHEN 'bot' THEN 'AI봇: ' ELSE '고객: ' END || TEXT_MASKED FROM TB_UTTERANCE " +
                "WHERE CALL_ID = ? ORDER BY T_START", String.class, callId);
        if (!botSummarized) ai.summarizeAsync(callId, intent, dialog, (llmSummary, ms) -> jdbc.update(
                "UPDATE TB_CALL_HISTORY SET AI_SUMMARY = ?, SUMMARY_ENGINE = ?, SUMMARY_MS = ? WHERE CALL_ID = ?",
                llmSummary, "LLM:" + ai.llmModel(), ms, callId));
        log.info("CTI CALL_END call_id={} duration={}s intent={} encrypted={}", callId, duration, intent, encrypted);
        return Map.of("status", "OK", "summary", summary, "encrypted", encrypted);
    }

    /**
     * AI 보이스봇 처리 결과. HANDOFF 면 상담원에게 넘길 맥락(의도·본인확인 여부·사유·봇 대화 요약)을
     * 통화 이력에 남겨 상담원 화면(Screen Pop)에 바로 보이게 한다 -> 고객이 같은 말을 두 번 하지 않게.
     */
    @PostMapping("/cti/bot-result")
    public Map<String, Object> onBotResult(@RequestBody Map<String, Object> body) {
        String callId = String.valueOf(body.get("call_id"));
        String outcome = String.valueOf(body.getOrDefault("outcome", "RESOLVED"));      // RESOLVED / HANDOFF / ABANDONED
        String reason = String.valueOf(body.getOrDefault("reason", ""));
        // null 을 그대로 바인딩하면 타입을 몰라 ORA-17004. Oracle 은 '' = NULL 이므로 빈 문자열 -> NVL 이 기존 값 유지
        String intent = body.get("intent") == null ? "" : String.valueOf(body.get("intent"));
        boolean verified = Boolean.parseBoolean(String.valueOf(body.getOrDefault("verified", "false")));
        int turns = Integer.parseInt(String.valueOf(body.getOrDefault("turns", "0")));
        String handoffNote = String.valueOf(body.getOrDefault("note", ""));
        String agentId = String.valueOf(body.getOrDefault("agent_id", "agent1"));   // ACD 가 배정한 부서 상담원

        int n = jdbc.update(
                "UPDATE TB_CALL_HISTORY SET BOT_OUTCOME = ?, HANDOFF_REASON = ?, BOT_VERIFIED = ?, BOT_TURNS = ?, " +
                "INTENT = NVL(?, INTENT), " +
                "AI_RECOMMEND = CASE WHEN ? = 'HANDOFF' THEN ? ELSE AI_RECOMMEND END, " +
                "AGENT_ID = CASE WHEN ? = 'HANDOFF' THEN ? ELSE AGENT_ID END " +
                "WHERE CALL_ID = ?",
                outcome, reason.length() > 200 ? reason.substring(0, 200) : reason, verified ? "Y" : "N", turns,
                intent, outcome, handoffNote.length() > 1000 ? handoffNote.substring(0, 1000) : handoffNote,
                outcome, agentId, callId);
        Object botSummary = body.get("summary");
        if (botSummary != null) {
            // 봇이 받은 호: 봇의 처리 기록이 곧 요약 (SUMMARY_ENGINE=BOT -> call-end 에서 LLM 요약 생략)
            jdbc.update("UPDATE TB_CALL_HISTORY SET AI_SUMMARY = ?, SUMMARY_ENGINE = 'BOT' WHERE CALL_ID = ?",
                    String.valueOf(botSummary), callId);
        }
        log.info("BOT RESULT call_id={} outcome={} reason={} intent={} verified={} turns={}",
                callId, outcome, reason, intent, verified, turns);
        return Map.of("status", n == 1 ? "OK" : "NOT_FOUND");
    }

    /**
     * 부분 녹취 암호화 (봇 -> 상담원 이관 호의 '봇 구간' 녹취). 이관 호는 봇 쪽 call-end 가 없어서
     * 이 경로가 없으면 평문으로 남는다 (Day 7 일일 점검이 2건 탐지).
     */
    @PostMapping("/cti/recording-encrypt")
    public Map<String, Object> encryptPartialRecording(@RequestBody Map<String, Object> body) {
        String callId = String.valueOf(body.get("call_id"));
        String recording = String.valueOf(body.getOrDefault("recording", ""));
        try {
            crypto.encryptRecording(callId, recording, "system-auto");
            return Map.of("ok", true);
        } catch (Exception e) {
            log.warn("partial recording encrypt failed call={} : {}", callId, e.getMessage());
            return Map.of("ok", false, "reason", String.valueOf(e.getMessage()));
        }
    }

    // ---------------- CRM / Strangler Fig / Oracle ----------------
    @GetMapping("/crm/mode")
    public Map<String, Object> getMode() {
        return Map.of("mode", billing.getMode(), "readiness", billing.readiness(),
                "llm", ai.llmEnabled() ? ai.llmModel() : "disabled");
    }

    /** 전환 모드 변경. NEXTGEN 은 전환 게이트 통과 필요 (force=true 는 감사로그에 FORCED 로 남음) */
    @PostMapping("/crm/mode")
    public ResponseEntity<Map<String, Object>> setMode(@RequestBody Map<String, Object> body, Principal who) {
        Map<String, Object> r = billing.setMode(String.valueOf(body.get("mode")),
                who.getName(),
                Boolean.parseBoolean(String.valueOf(body.getOrDefault("force", "false"))));
        return ResponseEntity.status(Boolean.TRUE.equals(r.get("changed")) ? 200 : 409).body(r);
    }

    @GetMapping("/crm/cutover-readiness")
    public Map<String, Object> readiness() {
        return billing.readiness();
    }

    /** 레거시 vs Oracle 전수 대사. fix=true 면 원장 기준으로 보정 */
    @PostMapping("/crm/reconcile")
    public Map<String, Object> reconcile(@RequestParam(defaultValue = "false") boolean fix, Principal who) {
        return billing.reconcile(fix, who.getName());
    }

    @GetMapping("/crm/customer/{phone}")
    public Map<String, Object> getCustomer(@PathVariable String phone,
                                           @RequestParam(required = false) String mode,
                                           @RequestParam(required = false) String callId) {
        return billing.inquireCustomer(phone, mode, callId);
    }

    @PostMapping("/crm/customer/{phone}/card")
    public ResponseEntity<Map<String, Object>> updateCard(@PathVariable String phone, @RequestBody Map<String, String> body,
                                                          Principal who) {
        Map<String, Object> r = billing.updateCard(phone, body.get("cardNumber"), body.get("callId"), who.getName());
        return ResponseEntity.status(Boolean.TRUE.equals(r.get("ok")) ? 200 : 503).body(r);
    }

    /**
     * ARS 본인확인 (생년월일 6자리, DTMF 입력). 값 자체는 로그/감사에 남기지 않는다.
     * 최근 10분 실패 3회 이상이면 잠금 -> 무차별 대입 방지. 성공/실패/잠금 모두 감사로그.
     */
    @PostMapping("/crm/customer/{phone}/verify")
    public Map<String, Object> verifyCustomer(@PathVariable String phone, @RequestBody Map<String, String> body, Principal who) {
        String actor = who.getName();
        String callId = body.getOrDefault("callId", "");
        String birth = body.getOrDefault("birth", "");
        Integer fails = jdbc.queryForObject(
                "SELECT COUNT(*) FROM TB_AUDIT_LOG WHERE ACTION = 'VERIFY_FAIL' AND TARGET_ID = ? " +
                "AND CREATED_AT > CURRENT_TIMESTAMP - INTERVAL '10' MINUTE", Integer.class, phone);
        if (fails != null && fails >= 3) {
            jdbc.update("INSERT INTO TB_AUDIT_LOG (ACTOR, ACTION, TARGET_ID, DETAIL) VALUES (?, 'VERIFY_LOCKED', ?, ?)",
                    actor, phone, "call=" + callId);
            return Map.of("ok", false, "locked", true, "remaining", 0);
        }
        List<String> rows = jdbc.queryForList("SELECT BIRTH_YMD FROM TB_CUSTOMER WHERE PHONE = ?", String.class, phone);
        boolean ok = !rows.isEmpty() && rows.get(0) != null && rows.get(0).equals(birth);
        jdbc.update("INSERT INTO TB_AUDIT_LOG (ACTOR, ACTION, TARGET_ID, DETAIL) VALUES (?, ?, ?, ?)",
                actor, ok ? "VERIFY_OK" : "VERIFY_FAIL", phone, "call=" + callId + (rows.isEmpty() ? " no_customer" : ""));
        int remaining = ok ? 3 : Math.max(0, 3 - (fails == null ? 0 : fails) - 1);
        return Map.of("ok", ok, "locked", !ok && remaining == 0, "remaining", remaining);
    }

    @GetMapping("/crm/calls")
    public List<Map<String, Object>> listCalls() {
        return jdbc.queryForList(
                "SELECT CALL_ID, SIP_CALL_ID, PBX_NODE, CALLER, AGENT_ID, STATUS, STARTED_AT, DURATION_SEC, " +
                "INTENT, AI_SUMMARY, AI_RECOMMEND, PII_MASKED_CNT, RECORDING_PATH, ENCRYPTED_YN, SUMMARY_ENGINE, SUMMARY_MS, " +
                "CHANNEL, BOT_OUTCOME, HANDOFF_REASON, BOT_VERIFIED, BOT_TURNS " +
                "FROM TB_CALL_HISTORY ORDER BY STARTED_AT DESC FETCH FIRST 30 ROWS ONLY");
    }

    /** 단건 조회 (재적재 스크립트의 멱등성 판단용) */
    @GetMapping("/crm/calls/{callId}")
    public ResponseEntity<Map<String, Object>> getCall(@PathVariable String callId) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT c.CALL_ID, c.SIP_CALL_ID, c.PBX_NODE, c.CALLER, c.AGENT_ID, c.STATUS, c.STARTED_AT, c.DURATION_SEC, " +
                "c.INTENT, c.AI_SUMMARY, c.AI_RECOMMEND, c.PII_MASKED_CNT, c.RECORDING_PATH, c.ENCRYPTED_YN, c.SUMMARY_ENGINE, c.SUMMARY_MS, " +
                "c.CHANNEL, c.BOT_OUTCOME, c.HANDOFF_REASON, c.BOT_VERIFIED, c.BOT_TURNS, " +
                "(SELECT COUNT(*) FROM TB_UTTERANCE u WHERE u.CALL_ID = c.CALL_ID) AS UTT_CNT " +
                "FROM TB_CALL_HISTORY c WHERE c.CALL_ID = ?", callId);
        return rows.isEmpty() ? ResponseEntity.notFound().build() : ResponseEntity.ok(rows.get(0));
    }

    @GetMapping("/crm/calls/{callId}/utterances")
    public List<Map<String, Object>> listUtterances(@PathVariable String callId) {
        return jdbc.queryForList(
                "SELECT ROLE, T_START, T_END, TEXT_MASKED, PII_TAGS, LATENCY_MS FROM TB_UTTERANCE WHERE CALL_ID = ? ORDER BY T_START",
                callId);
    }

    @GetMapping("/crm/migration-logs")
    public List<Map<String, Object>> listMigrationLogs() {
        return jdbc.queryForList(
                "SELECT ID, CALL_ID, TR_CODE, PHONE, MODE_NAME, LEGACY_MS, NEXTGEN_MS, PARITY_MATCH, DIFF_DETAIL, CREATED_AT " +
                "FROM TB_LEGACY_MIGRATION_LOG ORDER BY ID DESC FETCH FIRST 20 ROWS ONLY");
    }

    @GetMapping("/crm/audit-logs")
    public List<Map<String, Object>> listAuditLogs() {
        return jdbc.queryForList(
                "SELECT ID, ACTOR, ACTION, TARGET_ID, DETAIL, CREATED_AT FROM TB_AUDIT_LOG ORDER BY ID DESC FETCH FIRST 30 ROWS ONLY");
    }

    // ---------------- Recording Security & Playback ----------------
    @GetMapping("/recordings/{callId}/play")
    public ResponseEntity<byte[]> playRecording(@PathVariable String callId, Principal who) throws Exception {
        String actor = who.getName();
        if (!crypto.authorize(callId, actor)) {
            return ResponseEntity.status(403).build();
        }
        List<String> paths = jdbc.queryForList(
                "SELECT RECORDING_PATH FROM TB_CALL_HISTORY WHERE CALL_ID = ?", String.class, callId);
        String pathStr = paths.isEmpty() ? null : paths.get(0);
        if (pathStr == null || pathStr.isBlank()) {
            return ResponseEntity.notFound().build();
        }
        byte[] wav;
        try {
            wav = crypto.decryptRecording(callId, pathStr, actor);
        } catch (SecurityException e) {
            return ResponseEntity.status(409).build();     // 무결성 실패: 재생 거부 (감사로그 기록됨)
        }
        return ResponseEntity.ok()
                .header(HttpHeaders.CONTENT_DISPOSITION, "inline; filename=\"" + callId + ".wav\"")
                .contentType(MediaType.parseMediaType("audio/wav"))
                .body(wav);
    }

    /** 녹취 폴더 밖 경로 등 잘못된 입력 */
    @ExceptionHandler(IllegalArgumentException.class)
    public ResponseEntity<Map<String, Object>> badRequest(IllegalArgumentException e) {
        log.warn("bad request: {}", e.getMessage());
        return ResponseEntity.badRequest().body(Map.of("error", "invalid request"));
    }

    // ---------------- Oracle Index / Execution Plan Verification ----------------
    // 같은 조회를 (1) 옵티마이저 기본(인덱스) (2) FULL 힌트 강제 로 실행계획 + 실측 시간 비교
    @GetMapping("/ops/explain-plan")
    public Map<String, Object> explainPlan(@RequestParam(defaultValue = "01090000042") String caller) {
        String c = caller.replaceAll("[^0-9]", "");      // 리터럴 결합 전 숫자만 허용 (SQL injection 차단)
        String base = "SELECT %s CALL_ID, STATUS, STARTED_AT FROM TB_CALL_HISTORY t WHERE CALLER = '" + c
                + "' ORDER BY STARTED_AT DESC";
        Map<String, Object> res = new LinkedHashMap<>();
        res.put("caller", c);
        res.put("totalRows", jdbc.queryForObject("SELECT COUNT(*) FROM TB_CALL_HISTORY", Long.class));
        for (String[] v : new String[][]{{"index", ""}, {"full", "/*+ FULL(t) */"}}) {
            String sql = String.format(base, v[1]);
            String stmtId = "AICC_" + v[0] + "_" + (System.nanoTime() % 100000);
            jdbc.execute("EXPLAIN PLAN SET STATEMENT_ID = '" + stmtId + "' FOR " + sql);
            List<String> plan = jdbc.queryForList(
                    "SELECT PLAN_TABLE_OUTPUT FROM TABLE(DBMS_XPLAN.DISPLAY('PLAN_TABLE', ?, 'BASIC +ROWS +COST +PREDICATE'))",
                    String.class, stmtId);
            jdbc.queryForList(sql);                                     // warm-up
            long t0 = System.nanoTime();
            int rows = 0;
            for (int i = 0; i < 20; i++) rows = jdbc.queryForList(sql).size();
            double avgMs = Math.round((System.nanoTime() - t0) / 20 / 10_000.0) / 100.0;
            res.put(v[0], Map.of("sql", sql, "plan", plan, "avgMs", avgMs, "rows", rows));
        }
        return res;
    }
}
