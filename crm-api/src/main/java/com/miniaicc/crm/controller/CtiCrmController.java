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

import java.nio.file.Path;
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
        // 통화 실제 시작 시각 (epoch 초). 재적재 시 '적재 시각'이 아닌 '통화 시각'으로 남기기 위함
        double startedEpoch = Double.parseDouble(String.valueOf(body.getOrDefault("started", System.currentTimeMillis() / 1000.0)));
        java.sql.Timestamp startedAt = new java.sql.Timestamp((long) (startedEpoch * 1000));

        ctiCallsCounter.increment();
        jdbc.update(
                "MERGE INTO TB_CALL_HISTORY t USING (SELECT ? AS CALL_ID FROM DUAL) s " +
                "ON (t.CALL_ID = s.CALL_ID) " +
                "WHEN NOT MATCHED THEN INSERT (CALL_ID, SIP_CALL_ID, PBX_NODE, CALLER, AGENT_ID, STATUS, STARTED_AT) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?)",
                callId, callId, sipCallId, pbxNode, caller, agentId, startedAt);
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

        List<String> lines = jdbc.queryForList(
                "SELECT TEXT_MASKED FROM TB_UTTERANCE WHERE CALL_ID = ? ORDER BY T_START", String.class, callId);
        List<String> intents = jdbc.queryForList(
                "SELECT NVL(INTENT, '일반상담') FROM TB_CALL_HISTORY WHERE CALL_ID = ?", String.class, callId);
        String intent = intents.isEmpty() ? "일반상담" : intents.get(0);
        String summary = ai.summarizeCall(lines, intent);     // 규칙 요약: 즉시 저장 (LLM 이 실패해도 요약은 남는다)

        jdbc.update(
                "UPDATE TB_CALL_HISTORY SET STATUS = 'ENDED', ENDED_AT = CURRENT_TIMESTAMP, " +
                "DURATION_SEC = ?, RECORDING_PATH = ?, AI_SUMMARY = ?, SUMMARY_ENGINE = 'RULE', " +
                "ENCRYPTED_YN = CASE WHEN ? LIKE '%.enc' THEN 'Y' ELSE 'N' END WHERE CALL_ID = ?",
                duration, recording, summary, recording, callId);
        jdbc.update("UPDATE TB_AGENT SET CTI_STATE = 'ACW', CURRENT_CALL = NULL, UPDATED_AT = CURRENT_TIMESTAMP WHERE CURRENT_CALL = ?",
                callId);

        // 통화 종료 시 자동 AES-256-GCM 암호화 시도
        boolean encrypted = false;
        if (recording != null && recording.endsWith(".wav")) {
            try {
                crypto.encryptRecording(callId, Path.of(recording), "system-auto");
                encrypted = true;
            } catch (Exception e) {
                log.warn("Auto-encrypt skipped for call {}: {}", callId, e.getMessage());
            }
        }
        // LLM 요약: 비동기 (웹훅 응답을 붙잡지 않음). 성공하면 규칙 요약을 덮어쓴다
        List<String> dialog = jdbc.queryForList(
                "SELECT CASE ROLE WHEN 'agent' THEN '상담원: ' ELSE '고객: ' END || TEXT_MASKED FROM TB_UTTERANCE " +
                "WHERE CALL_ID = ? ORDER BY T_START", String.class, callId);
        ai.summarizeAsync(callId, intent, dialog, (llmSummary, ms) -> jdbc.update(
                "UPDATE TB_CALL_HISTORY SET AI_SUMMARY = ?, SUMMARY_ENGINE = ?, SUMMARY_MS = ? WHERE CALL_ID = ?",
                llmSummary, "LLM:" + ai.llmModel(), ms, callId));
        log.info("CTI CALL_END call_id={} duration={}s intent={} encrypted={}", callId, duration, intent, encrypted);
        return Map.of("status", "OK", "summary", summary, "encrypted", encrypted);
    }

    // ---------------- CRM / Strangler Fig / Oracle ----------------
    @GetMapping("/crm/mode")
    public Map<String, Object> getMode() {
        return Map.of("mode", billing.getMode(), "readiness", billing.readiness(),
                "llm", ai.llmEnabled() ? ai.llmModel() : "disabled");
    }

    /** 전환 모드 변경. NEXTGEN 은 전환 게이트 통과 필요 (force=true 는 감사로그에 FORCED 로 남음) */
    @PostMapping("/crm/mode")
    public ResponseEntity<Map<String, Object>> setMode(@RequestBody Map<String, Object> body) {
        Map<String, Object> r = billing.setMode(String.valueOf(body.get("mode")),
                String.valueOf(body.getOrDefault("actor", "ops_admin")),
                Boolean.parseBoolean(String.valueOf(body.getOrDefault("force", "false"))));
        return ResponseEntity.status(Boolean.TRUE.equals(r.get("changed")) ? 200 : 409).body(r);
    }

    @GetMapping("/crm/cutover-readiness")
    public Map<String, Object> readiness() {
        return billing.readiness();
    }

    /** 레거시 vs Oracle 전수 대사. fix=true 면 원장 기준으로 보정 */
    @PostMapping("/crm/reconcile")
    public Map<String, Object> reconcile(@RequestParam(defaultValue = "false") boolean fix,
                                         @RequestParam(defaultValue = "ops_admin") String actor) {
        return billing.reconcile(fix, actor);
    }

    @GetMapping("/crm/customer/{phone}")
    public Map<String, Object> getCustomer(@PathVariable String phone,
                                           @RequestParam(required = false) String mode,
                                           @RequestParam(required = false) String callId) {
        return billing.inquireCustomer(phone, mode, callId);
    }

    @PostMapping("/crm/customer/{phone}/card")
    public ResponseEntity<Map<String, Object>> updateCard(@PathVariable String phone, @RequestBody Map<String, String> body) {
        Map<String, Object> r = billing.updateCard(phone, body.get("cardNumber"), body.get("callId"),
                body.getOrDefault("actor", "agent1"));
        return ResponseEntity.status(Boolean.TRUE.equals(r.get("ok")) ? 200 : 503).body(r);
    }

    @GetMapping("/crm/calls")
    public List<Map<String, Object>> listCalls() {
        return jdbc.queryForList(
                "SELECT CALL_ID, SIP_CALL_ID, PBX_NODE, CALLER, AGENT_ID, STATUS, STARTED_AT, DURATION_SEC, " +
                "INTENT, AI_SUMMARY, AI_RECOMMEND, PII_MASKED_CNT, RECORDING_PATH, ENCRYPTED_YN, SUMMARY_ENGINE, SUMMARY_MS " +
                "FROM TB_CALL_HISTORY ORDER BY STARTED_AT DESC FETCH FIRST 30 ROWS ONLY");
    }

    /** 단건 조회 (재적재 스크립트의 멱등성 판단용) */
    @GetMapping("/crm/calls/{callId}")
    public ResponseEntity<Map<String, Object>> getCall(@PathVariable String callId) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT c.CALL_ID, c.SIP_CALL_ID, c.PBX_NODE, c.CALLER, c.AGENT_ID, c.STATUS, c.STARTED_AT, c.DURATION_SEC, " +
                "c.INTENT, c.AI_SUMMARY, c.AI_RECOMMEND, c.PII_MASKED_CNT, c.RECORDING_PATH, c.ENCRYPTED_YN, c.SUMMARY_ENGINE, c.SUMMARY_MS, " +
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
    public ResponseEntity<byte[]> playRecording(@PathVariable String callId,
                                                @RequestParam(defaultValue = "agent1") String actor) throws Exception {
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
            wav = crypto.decryptRecording(callId, Path.of(pathStr), actor);
        } catch (SecurityException e) {
            return ResponseEntity.status(409).build();     // 무결성 실패: 재생 거부 (감사로그 기록됨)
        }
        return ResponseEntity.ok()
                .header(HttpHeaders.CONTENT_DISPOSITION, "inline; filename=\"" + callId + ".wav\"")
                .contentType(MediaType.parseMediaType("audio/wav"))
                .body(wav);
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
