package com.miniaicc.crm.service;

import com.miniaicc.crm.client.LegacyProframeClient;
import com.miniaicc.crm.client.LegacyProframeClient.TelegramResult;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;

import java.math.BigDecimal;
import java.util.*;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/**
 * Strangler Fig: C 레거시(Proframe 전문) -> Java/Oracle 단계 전환.
 *
 *  모드     | 원장(SoR, 응답 데이터) | 그림자 비교                  | SoR 장애 시
 *  LEGACY   | C 레거시              | -                            | Oracle 로 대체 표시 (fallback=true, 검증 전 데이터)
 *  SHADOW   | C 레거시              | Oracle 병렬 조회 + 필드 비교  | 위와 동일
 *  NEXTGEN  | Oracle                | -                            | C 레거시로 대체 표시
 *
 *  쓰기: SoR 먼저 (실패하면 요청 실패) -> 반대편은 best-effort 동기화 (실패는 로그 -> 대사 배치가 보정).
 *        NEXTGEN 에서도 레거시에 역방향 반영 -> 문제 시 LEGACY 로 즉시 롤백해도 데이터가 최신.
 *  전환 게이트: NEXTGEN 은 최근 SHADOW 비교 일치율이 기준 이상일 때만 허용. LEGACY 롤백은 항상 즉시 허용.
 */
@Service
public class StranglerBillingService {
    private static final Logger log = LoggerFactory.getLogger(StranglerBillingService.class);
    public static final List<String> MODES = List.of("LEGACY", "SHADOW", "NEXTGEN");
    /** 비교 대상 필드 (레거시 전문 키 기준 정규형) */
    private static final List<String> FIELDS = List.of("NAME", "GRADE", "PLAN", "BASE", "ROAMING", "TOTAL", "CARD");

    private final LegacyProframeClient legacy;
    private final JdbcTemplate jdbc;
    private final MeterRegistry registry;
    private final ExecutorService shadowPool = Executors.newFixedThreadPool(4);
    private final double gateMatchRate;
    private final int gateWindow;
    private volatile String currentMode;

    public StranglerBillingService(
            LegacyProframeClient legacy, JdbcTemplate jdbc, MeterRegistry registry,
            @Value("${aicc.migration.default-mode:LEGACY}") String defaultMode,
            @Value("${aicc.migration.gate-match-rate:0.99}") double gateMatchRate,
            @Value("${aicc.migration.gate-window:50}") int gateWindow) {
        this.legacy = legacy;
        this.jdbc = jdbc;
        this.registry = registry;
        this.gateMatchRate = gateMatchRate;
        this.gateWindow = gateWindow;
        this.currentMode = loadMode(defaultMode.toUpperCase());
        Gauge.builder("aicc_migration_mode", () -> MODES.indexOf(currentMode))
                .description("전환 모드 0=LEGACY 1=SHADOW 2=NEXTGEN").register(registry);
        for (String r : List.of("match", "mismatch", "partial")) {
            Counter.builder("aicc_migration_shadow_total").tag("result", r).register(registry);
        }
        log.info("Strangler mode at startup: {}", currentMode);
    }

    private String loadMode(String fallback) {
        try {
            List<String> v = jdbc.queryForList(
                    "SELECT CFG_VAL FROM TB_SYS_CONFIG WHERE CFG_KEY = 'MIGRATION_MODE'", String.class);
            return v.isEmpty() ? fallback : v.get(0);
        } catch (Exception e) {
            log.warn("모드 조회 실패 - 기본값 {} 사용: {}", fallback, e.getMessage());
            return fallback;
        }
    }

    public String getMode() {
        return currentMode;
    }

    // ------------------------------------------------------------ 모드 전환 + 게이트
    public Map<String, Object> readiness() {
        List<Map<String, Object>> rows = jdbc.queryForList(
                // 'P'(비교불가: 레거시 장애) 는 데이터 정합성 판단에서 제외 - 가용성은 서킷브레이커/알람이 따로 본다
                "SELECT PARITY_MATCH FROM TB_LEGACY_MIGRATION_LOG WHERE MODE_NAME = 'SHADOW' AND TR_CODE = 'INQ_CUST' " +
                "AND PARITY_MATCH IN ('Y', 'N') " +
                "ORDER BY ID DESC FETCH FIRST ? ROWS ONLY", gateWindow);
        long match = rows.stream().filter(r -> "Y".equals(r.get("PARITY_MATCH"))).count();
        double rate = rows.isEmpty() ? 0 : (double) match / rows.size();
        boolean enough = rows.size() >= Math.min(gateWindow, 20);
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("window", rows.size());
        m.put("matched", match);
        m.put("matchRate", Math.round(rate * 1000) / 10.0);
        m.put("threshold", gateMatchRate * 100);
        m.put("ready", enough && rate >= gateMatchRate);
        m.put("reason", !enough ? "SHADOW 비교 표본 부족 (" + rows.size() + "건, 최소 " + Math.min(gateWindow, 20) + "건)"
                : rate >= gateMatchRate ? "전환 가능" : "일치율 미달 - 불일치 원인 분석/대사 필요");
        m.put("legacyCircuit", legacy.circuitState());
        return m;
    }

    public Map<String, Object> setMode(String mode, String actor, boolean force) {
        String m = mode == null ? "" : mode.toUpperCase();
        if (!MODES.contains(m)) {
            throw new IllegalArgumentException("Allowed modes: " + MODES);
        }
        Map<String, Object> res = new LinkedHashMap<>();
        if ("NEXTGEN".equals(m) && !"NEXTGEN".equals(currentMode)) {
            Map<String, Object> gate = readiness();
            res.put("gate", gate);
            if (!(Boolean) gate.get("ready") && !force) {
                res.put("changed", false);
                res.put("mode", currentMode);
                audit(actor, "MODE_CHANGE_BLOCKED", m, "gate: " + gate.get("reason") + " rate=" + gate.get("matchRate") + "%");
                return res;
            }
        }
        String prev = currentMode;
        jdbc.update("UPDATE TB_SYS_CONFIG SET CFG_VAL = ?, UPDATED_BY = ?, UPDATED_AT = CURRENT_TIMESTAMP " +
                "WHERE CFG_KEY = 'MIGRATION_MODE'", m, actor);
        currentMode = m;
        audit(actor, force ? "MODE_CHANGE_FORCED" : "MODE_CHANGE", m, prev + " -> " + m);
        log.warn("Strangler mode {} -> {} by {}{}", prev, m, actor, force ? " (FORCED)" : "");
        res.put("changed", true);
        res.put("mode", m);
        return res;
    }

    // ------------------------------------------------------------ 조회
    public Map<String, Object> inquireCustomer(String phone, String modeOverride, String callId) {
        String mode = (modeOverride != null && !modeOverride.isBlank()) ? modeOverride.toUpperCase() : currentMode;
        String key = normalizeDemoPhone(phone);
        String cid = callId == null ? "CRM-INQ" : callId;
        Map<String, Object> res = new LinkedHashMap<>();
        res.put("mode", mode);
        res.put("requestedPhone", phone);
        res.put("callId", callId == null ? "-" : callId);

        TelegramResult lg = null;
        Map<String, String> og = null;
        Double ogMs = null;

        switch (mode) {
            case "LEGACY" -> lg = legacy.send("INQ_CUST", phone, cid, "");
            case "NEXTGEN" -> {
                long t0 = System.nanoTime();
                og = queryOracle(key);
                ogMs = ms(t0);
            }
            default -> {   // SHADOW: Oracle 을 병렬로 실행 -> 응답 지연은 max(레거시, Oracle) 이지 합이 아니다
                CompletableFuture<Object[]> shadow = CompletableFuture.supplyAsync(() -> {
                    long t0 = System.nanoTime();
                    Map<String, String> r = queryOracle(key);
                    return new Object[]{r, ms(t0)};
                }, shadowPool);
                lg = legacy.send("INQ_CUST", phone, cid, "");
                try {
                    Object[] o = shadow.get(2, TimeUnit.SECONDS);
                    @SuppressWarnings("unchecked") Map<String, String> r = (Map<String, String>) o[0];
                    og = r;
                    ogMs = (Double) o[1];
                } catch (Exception e) {
                    log.warn("shadow Oracle 조회 실패: {}", e.getMessage());
                }
            }
        }
        if (lg != null) {
            res.put("legacy", Map.of("ok", lg.ok(), "resCode", lg.resCode(), "latencyMs", lg.latencyMs(),
                    "data", lg.fields(), "rawRequest", lg.rawRequest(), "rawResponse", lg.rawResponse()));
        }
        if (ogMs != null) {
            res.put("nextgen", Map.of("ok", og != null, "latencyMs", ogMs, "data", og == null ? Map.of() : og));
        }

        // SoR 결정 + 장애 시 대체
        boolean legacySor = !"NEXTGEN".equals(mode);
        Map<String, String> customer;
        String source;
        boolean fallback = false;
        if (legacySor) {
            if (lg != null && lg.ok()) {
                customer = canonLegacy(lg.fields());
                source = "LEGACY";
            } else if (lg != null && !lg.unavailable()) {          // 4004 등 업무 응답: 대체하지 않음
                customer = null;
                source = "LEGACY";
            } else {
                if (og == null && !"SHADOW".equals(mode)) og = queryOracle(key);
                customer = og;
                source = "ORACLE";
                fallback = true;
            }
        } else {
            customer = og;
            source = "ORACLE";
            if (og == null) {
                TelegramResult fb = legacy.send("INQ_CUST", phone, cid, "");
                if (fb.ok()) {
                    customer = canonLegacy(fb.fields());
                    source = "LEGACY";
                    fallback = true;
                }
            }
        }
        res.put("source", source);
        res.put("fallback", fallback);
        if (customer != null) res.put("customer", customer);

        if ("SHADOW".equals(mode) && lg != null) {
            compareAndLog(res, cid, key, lg, og, ogMs);
        }
        if (fallback) {
            registry.counter("aicc_migration_fallback_total", "to", source).increment();
            log.warn("SoR 장애 -> {} 로 대체 응답 mode={} phone={} legacy={}", source, mode, key,
                    lg == null ? "-" : lg.resCode());
        }
        return res;
    }

    private void compareAndLog(Map<String, Object> res, String cid, String key, TelegramResult lg,
                               Map<String, String> og, Double ogMs) {
        String result;
        List<String> diffs = new ArrayList<>();
        if (lg.ok() && og != null) {
            Map<String, String> l = canonLegacy(lg.fields());
            for (String f : FIELDS) {
                if (!Objects.equals(l.get(f), og.get(f))) {
                    diffs.add(f + "(" + l.get(f) + "≠" + og.get(f) + ")");
                }
            }
            result = diffs.isEmpty() ? "match" : "mismatch";
        } else {
            result = "partial";
            diffs.add("PARTIAL(legacy=" + lg.resCode() + ", oracle=" + (og != null ? "OK" : "NONE") + ")");
        }
        registry.counter("aicc_migration_shadow_total", "result", result).increment();
        boolean match = "match".equals(result);
        res.put("parityMatch", match);
        res.put("diffDetail", match ? "OK" : String.join(", ", diffs));
        saveMigrationLog(cid, "INQ_CUST", key, "SHADOW", lg.latencyMs(), ogMs,
                match ? "Y" : "partial".equals(result) ? "P" : "N", match ? "OK" : String.join(", ", diffs));
        if (!match) log.warn("SHADOW 불일치 phone={} {}", key, diffs);
    }

    // ------------------------------------------------------------ 쓰기 (자동이체 카드 변경)
    public Map<String, Object> updateCard(String phone, String rawCard, String callId, String actor) {
        String key = normalizeDemoPhone(phone);
        String masked = maskCard(rawCard);
        String cid = callId == null ? "CRM-UPD" : callId;
        boolean legacySor = !"NEXTGEN".equals(currentMode);

        Map<String, Object> res = new LinkedHashMap<>();
        res.put("phone", key);
        res.put("cardMasked", masked);
        res.put("sor", legacySor ? "LEGACY" : "ORACLE");

        // 1) SoR 먼저. 실패하면 요청 자체를 실패시키고 반대편은 건드리지 않는다 (두 시스템이 엇갈린 상태를 만들지 않음)
        TelegramResult lg = null;
        int oracleRows = -1;
        double nextgenMs = 0;
        if (legacySor) {
            lg = legacy.send("UPD_CARD", key, cid, rawCard);
            if (!lg.ok()) {
                res.put("ok", false);
                res.put("error", "레거시(원장) 반영 실패: " + lg.resCode());
                audit(actor, "UPD_CARD_FAIL", key, "SoR=LEGACY res=" + lg.resCode());
                return res;
            }
            long t0 = System.nanoTime();
            oracleRows = safeOracleUpdate(key, masked);        // 2) 차세대는 best-effort
            nextgenMs = ms(t0);
        } else {
            long t0 = System.nanoTime();
            oracleRows = safeOracleUpdate(key, masked);
            nextgenMs = ms(t0);
            if (oracleRows <= 0) {
                res.put("ok", false);
                res.put("error", "Oracle(원장) 반영 실패");
                audit(actor, "UPD_CARD_FAIL", key, "SoR=ORACLE");
                return res;
            }
            lg = legacy.send("UPD_CARD", key, cid, rawCard);   // 2) 롤백 대비 역방향 동기화 (best-effort)
        }
        boolean synced = oracleRows > 0 && lg.ok() && Objects.equals(masked, lg.fields().get("CARD"));
        saveMigrationLog(cid, "UPD_CARD", key, "DUAL_WRITE", lg.latencyMs(), nextgenMs, synced,
                synced ? "OK" : "SYNC_FAIL(oracle=" + oracleRows + ", legacy=" + lg.resCode() + ") -> 대사 필요");
        audit(actor, "UPD_CARD", key, "masked=" + masked + ", sor=" + res.get("sor") + ", synced=" + synced);
        res.put("ok", true);
        res.put("oracleUpdated", oracleRows);
        res.put("legacyResCode", lg.resCode());
        res.put("parityMatch", synced);
        return res;
    }

    private int safeOracleUpdate(String phone, String masked) {
        try {
            return jdbc.update("UPDATE TB_CUSTOMER SET CARD_MASKED = ?, UPDATED_AT = CURRENT_TIMESTAMP WHERE PHONE = ?",
                    masked, phone);
        } catch (Exception e) {
            log.warn("Oracle card update failed: {}", e.getMessage());
            return 0;
        }
    }

    // ------------------------------------------------------------ 대사 (reconciliation)
    /** 전 고객을 레거시와 비교. fix=true 면 원장(LEGACY/SHADOW: 레거시) 값으로 반대편을 보정 */
    public Map<String, Object> reconcile(boolean fix, String actor) {
        List<String> phones = jdbc.queryForList("SELECT PHONE FROM TB_CUSTOMER ORDER BY PHONE", String.class);
        List<Map<String, Object>> diffs = new ArrayList<>();
        int checked = 0, fixed = 0;
        for (String p : phones) {
            TelegramResult lg = legacy.send("INQ_CUST", p, "RECON-BATCH", "");
            if (!lg.ok()) {
                diffs.add(Map.of("phone", p, "diff", "LEGACY_UNAVAILABLE(" + lg.resCode() + ")"));
                continue;
            }
            checked++;
            Map<String, String> l = canonLegacy(lg.fields());
            Map<String, String> o = queryOracle(p);
            List<String> d = new ArrayList<>();
            for (String f : FIELDS) {
                if (o == null || !Objects.equals(l.get(f), o.get(f))) d.add(f + "(" + l.get(f) + "≠" + (o == null ? null : o.get(f)) + ")");
            }
            if (d.isEmpty()) continue;
            Map<String, Object> row = new LinkedHashMap<>();
            row.put("phone", p);
            row.put("diff", String.join(", ", d));
            if (fix && !"NEXTGEN".equals(currentMode) && o != null) {
                // 원장=레거시: 레거시 값으로 Oracle 보정 (계산 필드 TOTAL 제외)
                jdbc.update("UPDATE TB_CUSTOMER SET NAME = ?, GRADE = ?, PLAN_NAME = ?, BASE_FEE = ?, ROAMING_FEE = ?, " +
                                "CARD_MASKED = ?, UPDATED_AT = CURRENT_TIMESTAMP WHERE PHONE = ?",
                        l.get("NAME"), l.get("GRADE"), l.get("PLAN"), Integer.parseInt(l.get("BASE")),
                        Integer.parseInt(l.get("ROAMING")), l.get("CARD"), p);
                row.put("fixed", "ORACLE <- LEGACY");
                fixed++;
                saveMigrationLog("RECON-BATCH", "RECON", p, "RECONCILE", lg.latencyMs(), null, false,
                        "FIXED " + String.join(", ", d));
            }
            diffs.add(row);
        }
        audit(actor, fix ? "RECONCILE_FIX" : "RECONCILE_CHECK", "TB_CUSTOMER",
                "checked=" + checked + ", diff=" + diffs.size() + ", fixed=" + fixed);
        Map<String, Object> res = new LinkedHashMap<>();
        res.put("checked", checked);
        res.put("diffCount", diffs.size());
        res.put("fixed", fixed);
        res.put("diffs", diffs);
        return res;
    }

    // ------------------------------------------------------------ helpers
    /** Oracle 행 -> 레거시 전문 키 정규형 (문자열 비교 가능하게) */
    private Map<String, String> queryOracle(String phone) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT PHONE, NAME, GRADE, PLAN_NAME, BASE_FEE, ROAMING_FEE, (BASE_FEE + ROAMING_FEE) AS TOTAL, CARD_MASKED " +
                "FROM TB_CUSTOMER WHERE PHONE = ?", phone);
        if (rows.isEmpty()) return null;
        Map<String, Object> r = rows.get(0);
        Map<String, String> m = new LinkedHashMap<>();
        m.put("PHONE", str(r.get("PHONE")));
        m.put("NAME", str(r.get("NAME")));
        m.put("GRADE", str(r.get("GRADE")));
        m.put("PLAN", str(r.get("PLAN_NAME")));
        m.put("BASE", str(r.get("BASE_FEE")));
        m.put("ROAMING", str(r.get("ROAMING_FEE")));
        m.put("TOTAL", str(r.get("TOTAL")));
        m.put("CARD", str(r.get("CARD_MASKED")));
        return m;
    }

    private static Map<String, String> canonLegacy(Map<String, String> f) {
        Map<String, String> m = new LinkedHashMap<>();
        m.put("PHONE", f.get("PHONE"));
        for (String k : FIELDS) m.put(k, f.get(k));
        return m;
    }

    private static String str(Object o) {
        if (o == null) return null;
        if (o instanceof BigDecimal b) return b.stripTrailingZeros().toPlainString();
        return String.valueOf(o);
    }

    private static double ms(long t0) {
        return Math.round(((System.nanoTime() - t0) / 1_000_000.0) * 100.0) / 100.0;
    }

    private void saveMigrationLog(String callId, String trCode, String phone, String mode,
                                  Double legacyMs, Double nextgenMs, boolean match, String diff) {
        saveMigrationLog(callId, trCode, phone, mode, legacyMs, nextgenMs, match ? "Y" : "N", diff);
    }

    private void saveMigrationLog(String callId, String trCode, String phone, String mode,
                                  Double legacyMs, Double nextgenMs, String parity, String diff) {
        try {
            jdbc.update(
                    "INSERT INTO TB_LEGACY_MIGRATION_LOG (CALL_ID, TR_CODE, PHONE, MODE_NAME, LEGACY_MS, NEXTGEN_MS, PARITY_MATCH, DIFF_DETAIL) " +
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    callId, trCode, phone, mode, legacyMs, nextgenMs, parity,
                    diff.length() > 400 ? diff.substring(0, 400) : diff);
        } catch (Exception e) {
            log.warn("Failed to record migration log: {}", e.getMessage());
        }
    }

    private void audit(String actor, String action, String target, String detail) {
        jdbc.update("INSERT INTO TB_AUDIT_LOG (ACTOR, ACTION, TARGET_ID, DETAIL) VALUES (?, ?, ?, ?)",
                actor == null ? "system" : actor, action, target, detail);
    }

    private String normalizeDemoPhone(String phone) {
        if (phone != null && phone.startsWith("0101234") && !List.of("01012340001", "01012340002", "01012340003", "01012345678").contains(phone)) {
            return "01012340001";
        }
        return phone;
    }

    private String maskCard(String raw) {
        String digits = raw == null ? "" : raw.replaceAll("[^0-9]", "");
        if (digits.length() >= 8) {
            return digits.substring(0, 4) + "-****-****-" + digits.substring(digits.length() - 4);
        }
        return "****-****-****-****";
    }
}
