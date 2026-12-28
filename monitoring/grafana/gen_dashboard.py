"""Grafana 대시보드 생성기 -> dashboards/aicc.json

색 규칙 (dark 테마 기준)
  - 범주색: 고정 순서. 같은 대상은 모든 패널에서 같은 색 (pbx1=파랑, pbx2=주황)
  - 상태색(정상/경고/위험)은 임계값·UP/DOWN 표시에만 사용, 시리즈 색으로 재사용 금지
  - 패널 하나에 축 하나 (서로 다른 단위는 패널 분리)
"""
import json
from pathlib import Path

# 범주 팔레트 (dark 단계), 고정 순서
S1, S2, S3, S4, S5 = "#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b"
# 상태 팔레트
GOOD, WARN, CRIT = "#0aac23", "#fbb315", "#dc3c3d"

PROM = {"type": "prometheus", "uid": "prom"}
LOKI = {"type": "loki", "uid": "loki"}

panels = []
_id = 0


def pid():
    global _id
    _id += 1
    return _id


def color_override(name, color):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}


def stat(title, expr, x, y, w=4, h=4, unit="none", thresholds=None, mappings=None, desc="",
         decimals=None):
    th = thresholds or [{"color": "text", "value": None}]
    p = {
        "id": pid(), "type": "stat", "title": title, "description": desc, "datasource": PROM,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"refId": "A", "expr": expr, "instant": True}],
        "fieldConfig": {"defaults": {"unit": unit, "mappings": mappings or [],
                                     "thresholds": {"mode": "absolute", "steps": th},
                                     "color": {"mode": "thresholds"}},
                        "overrides": []},
        "options": {"colorMode": "background" if mappings else "value", "graphMode": "none",
                    "textMode": "value", "reduceOptions": {"calcs": ["lastNotNull"]}},
    }
    if decimals is not None:
        p["fieldConfig"]["defaults"]["decimals"] = decimals
    panels.append(p)


def ts(title, targets, x, y, w=12, h=8, unit="none", overrides=(), desc="", threshold=None,
       stack=False, min0=True, soft_max=None):
    defaults = {
        "unit": unit,
        "noValue": "0",                     # 미발생 지표를 'No data' 대신 0 으로
        "custom": {"lineWidth": 2, "fillOpacity": 10 if stack else 0, "pointSize": 8,
                   "showPoints": "never", "spanNulls": True,
                   "stacking": {"mode": "normal" if stack else "none"},
                   "thresholdsStyle": {"mode": "dashed" if threshold else "off"}},
        "color": {"mode": "palette-classic"},
        "thresholds": {"mode": "absolute",
                       "steps": [{"color": "transparent", "value": None}] +
                                ([{"color": CRIT, "value": threshold}] if threshold else [])},
    }
    if min0:
        defaults["min"] = 0
    if soft_max is not None:                # 값이 모두 0 일 때 축이 0~100 으로 튀는 것 방지
        defaults["custom"]["axisSoftMax"] = soft_max
    panels.append({
        "id": pid(), "type": "timeseries", "title": title, "description": desc, "datasource": PROM,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": lf}
                    for i, (e, lf) in enumerate(targets)],
        "fieldConfig": {"defaults": defaults, "overrides": list(overrides)},
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
    })


def row(title, y):
    panels.append({"id": pid(), "type": "row", "title": title, "collapsed": False,
                   "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []})


UPDOWN = [{"type": "value", "options": {
    "1": {"text": "UP", "color": GOOD, "index": 0},
    "0": {"text": "DOWN", "color": CRIT, "index": 1}}},
    {"type": "special", "options": {"match": "null", "result": {"text": "N/A", "color": CRIT}}}]

PBX_COLORS = [color_override("pbx1", S1), color_override("pbx2", S2)]

# ---------------------------------------------------------------- 1. 헤드라인
y = 0
stat("PBX1", 'kamailio_sbc_pbx_up{pbx="pbx1"}', 0, y, mappings=UPDOWN,
     desc="SBC dispatcher OPTIONS 헬스체크 결과")
stat("PBX2", 'kamailio_sbc_pbx_up{pbx="pbx2"}', 4, y, mappings=UPDOWN,
     desc="SBC dispatcher OPTIONS 헬스체크 결과")
stat("SBC 경유 통화", 'sum(rtpengine_sessions{type="own"}) or vector(0)', 8, y,
     desc="rtpengine 이 미디어를 중계 중인 통화 수")
stat("실시간 전사 중", 'sum(aicc_stt_active_streams) / 2 or vector(0)', 12, y, decimals=0,
     desc="STT 로 포크된 통화 수 (통화당 고객/상담원 2스트림)")
stat("STT 지연 p95 (5분)",
     'histogram_quantile(0.95, sum(rate(aicc_stt_latency_seconds_bucket[5m])) by (le))',
     16, y, unit="s", decimals=1,
     thresholds=[{"color": GOOD, "value": None}, {"color": WARN, "value": 4},
                 {"color": CRIT, "value": 5}],
     desc="발화 종료 -> 텍스트 표시. 목표 5초 이내")
stat("발생 중 알람", 'count(ALERTS{alertstate="firing"}) or vector(0)', 20, y,
     thresholds=[{"color": GOOD, "value": None}, {"color": CRIT, "value": 1}])

# ---------------------------------------------------------------- 2. 통화 경로
y = 4
row("통화 경로 (SBC → PBX)", y)
y += 1
ts("PBX 별 착신 분배 (호/분)",
   [('sum by (pbx) (rate(kamailio_sbc_dispatch_total[1m])) * 60', "{{pbx}}")],
   0, y, w=8, overrides=PBX_COLORS, soft_max=5,
   desc="SBC dispatcher 라운드로빈 결과. 한쪽이 0 이 되면 해당 PBX 제외(장애) 상태")
ts("PBX 별 채널 수",
   [('sum by (pbx) (asterisk_channels_count)', "{{pbx}}")],
   8, y, w=8, overrides=PBX_COLORS, soft_max=4,
   desc="고객/상담원 채널 + STT 포크용 snoop/externalMedia 채널 포함")
ts("SBC 거부 / 페일오버 (건/분)",
   [('sum by (reason) (rate(kamailio_sbc_rejected_total[1m])) * 60', "거부: {{reason}}"),
    ('sum by (pbx) (rate(kamailio_sbc_failover_total[1m])) * 60', "페일오버: {{pbx}}")],
   16, y, w=8, soft_max=2, desc="ACL/pike 차단, 가용 PBX 없음(no_pbx), PBX 장애로 인한 재시도")

# ---------------------------------------------------------------- 3. STT
y += 8
row("실시간 STT", y)
y += 1
ts("STT 지연 (발화 종료 → 텍스트)",
   [('histogram_quantile(0.5, sum(rate(aicc_stt_latency_seconds_bucket[1m])) by (le))', "p50"),
    ('histogram_quantile(0.95, sum(rate(aicc_stt_latency_seconds_bucket[1m])) by (le))', "p95")],
   0, y, w=8, unit="s", threshold=5, soft_max=6,
   overrides=[color_override("p50", S1), color_override("p95", S2)],
   desc="빨간 점선 = 알람 기준 5초")
ts("ASR 대기열 (대기 + 처리 중 발화)",
   [('sum(aicc_stt_asr_queue_depth)', "대기열")], 8, y, w=8, soft_max=4,
   overrides=[color_override("대기열", S1)],
   desc="워커 수(기본 2)를 계속 넘으면 처리량 부족 = 증설 필요")
ts("인식 발화 (건/분)",
   [('sum by (role) (rate(aicc_stt_utterances_total[1m])) * 60', "{{role}}")],
   16, y, w=8,
   overrides=[color_override("customer", S3), color_override("agent", S4)])

# ---------------------------------------------------------------- 4. 리소스 / 품질
y += 8
row("리소스 · 미디어 품질", y)
y += 1
ts("컨테이너 CPU (코어)",
   [('sum by (name) (rate(container_cpu_usage_seconds_total{name=~"stt|pbx|pbx2|sbc|rtpengine"}[1m]))',
     "{{name}}")],
   0, y, w=12, unit="none", soft_max=2,
   overrides=[color_override("stt", S1), color_override("pbx", S2), color_override("pbx2", S3),
              color_override("sbc", S4), color_override("rtpengine", S5)],
   desc="이 PC 는 8코어. STT 가 병목 자원")
ts("STT 수신 RTP 손실률",
   [('sum(rate(aicc_stt_rtp_lost_total[1m])) / clamp_min(sum(rate(aicc_stt_rtp_packets_total[1m])), 1)',
     "손실률")],
   12, y, w=6, unit="percentunit", threshold=0.01, soft_max=0.05,
   overrides=[color_override("손실률", S1)])
ts("포크 실패 / 폐기 발화 (건/분)",
   [('sum by (stage) (rate(aicc_stt_fork_failures_total[1m])) * 60', "포크 실패: {{stage}}"),
    ('sum by (reason) (rate(aicc_stt_utterances_dropped_total[1m])) * 60', "폐기: {{reason}}")],
   18, y, w=6, soft_max=2)

# ---------------------------------------------------------------- 5. 업무계 (Java CTI/CRM + Oracle)
y += 8
row("업무계 (CTI/CRM · Oracle · 녹취 보안)", y)
y += 1
ts("STT → CRM 이벤트 (건/분)",
   [('sum by (result) (rate(aicc_stt_crm_events_total[1m])) * 60', "{{result}}")],
   0, y, w=6, soft_max=5,
   overrides=[color_override("ok", GOOD), color_override("error", CRIT), color_override("dropped", WARN)],
   desc="error/dropped 발생 = CRM 이력 누락 -> 복구 후 scripts/crm_replay.py")
ts("CRM API 평균 응답 (uri 별)",
   [('sum by (uri) (rate(http_server_requests_seconds_sum{job="crm-api",uri=~"/api/.*"}[1m])) '
     '/ sum by (uri) (rate(http_server_requests_seconds_count{job="crm-api",uri=~"/api/.*"}[1m]))', "{{uri}}")],
   6, y, w=6, unit="s", soft_max=0.1)
ts("Oracle 커넥션 풀 (Hikari)",
   [('sum(hikaricp_connections_active{job="crm-api"})', "active"),
    ('sum(hikaricp_connections_pending{job="crm-api"})', "pending"),
    ('sum(hikaricp_connections_max{job="crm-api"})', "max")],
   12, y, w=6, soft_max=10,
   overrides=[color_override("active", S1), color_override("pending", CRIT), color_override("max", S5)],
   desc="pending > 0 지속 = DB 지연/락 (CrmDbPoolExhausted 알람)")
ts("녹취 보안 이벤트 (누적)",
   [('sum(aicc_recording_encrypted_total) or vector(0)', "암호화"),
    ('sum(aicc_recording_access_denied_total) or vector(0)', "청취 거부"),
    ('sum(aicc_recording_integrity_fail_total) or vector(0)', "무결성 실패")],
   18, y, w=6, soft_max=5,
   overrides=[color_override("암호화", GOOD), color_override("청취 거부", WARN), color_override("무결성 실패", CRIT)],
   desc="재기동 시 0 부터 다시 셈. 상세 이력은 Oracle TB_AUDIT_LOG")

# ---------------------------------------------------------------- 6. 차세대 전환 (C 레거시 · Strangler · LLM)
y += 8
row("차세대 전환 (C 레거시 · Strangler Fig · LLM)", y)
y += 1
ts("SHADOW 비교 결과 (건/분)",
   [('sum by (result) (rate(aicc_migration_shadow_total[1m])) * 60', "{{result}}")],
   0, y, w=6, soft_max=5,
   overrides=[color_override("match", GOOD), color_override("mismatch", CRIT), color_override("partial", WARN)],
   desc="mismatch = 데이터 차이(이관 결함/레거시 직접 변경), partial = 레거시 장애로 비교 불가")
ts("C 레거시 전문 응답 시간",
   [('histogram_quantile(0.5, sum(rate(aicc_crm_legacy_tcp_seconds_bucket[1m])) by (le))', "p50"),
    ('histogram_quantile(0.95, sum(rate(aicc_crm_legacy_tcp_seconds_bucket[1m])) by (le))', "p95")],
   6, y, w=6, unit="s", soft_max=0.1,
   overrides=[color_override("p50", S1), color_override("p95", S2)],
   desc="타임아웃(전체 데드라인) 2s. 서킷 OPEN 중에는 호출이 없어 비어 보임")
ts("레거시 서킷 상태 · 대체 응답",
   [('max(resilience4j_circuitbreaker_state{name="legacy",state="open"}) * 2 + '
     'max(resilience4j_circuitbreaker_state{name="legacy",state="half_open"})', "서킷 (0=CLOSED 1=HALF 2=OPEN)"),
    ('sum(rate(aicc_migration_fallback_total[1m])) * 60', "대체 응답/분")],
   12, y, w=6, soft_max=3,
   overrides=[color_override("서킷 (0=CLOSED 1=HALF 2=OPEN)", CRIT), color_override("대체 응답/분", WARN)])
ts("LLM 요약 (qwen2.5 0.5B, CPU)",
   [('histogram_quantile(0.95, sum(rate(aicc_llm_summary_seconds_bucket[5m])) by (le))', "요약 p95"),
    ('max(aicc_llm_queue_depth)', "대기 건수"),
    ('sum(increase(aicc_llm_deferred_total[5m]))', "STT 우선 지연(5분)")],
   18, y, w=6, soft_max=5,
   overrides=[color_override("요약 p95", S1), color_override("대기 건수", S2), color_override("STT 우선 지연(5분)", S3)],
   desc="진행 중 통화가 STT 용량(2) 이상이면 요약을 미룸 (LLM 연속 부하 시 STT p95 4.2s -> 5.7s, SLO 초과 실측)")

# ---------------------------------------------------------------- 7. 보안 취약점 (secaudit)
y += 8
row("보안 취약점 (secaudit)", y)
y += 1
SEV = [("치명", "critical", CRIT), ("높음", "high", S2), ("중간", "medium", WARN), ("낮음", "low", S1)]
for i, (ko, sev, color) in enumerate(SEV):
    stat(f"취약 · {ko}", f'max(aicc_secaudit_findings{{severity="{sev}"}})', i * 2, y, w=2,
         thresholds=[{"color": GOOD, "value": None}, {"color": color, "value": 1}],
         desc="코드·설정 점검에서 취약으로 판정된 항목 수")
stat("마지막 점검 후 경과", "time() - max(aicc_secaudit_last_run_seconds)", 0, y + 4, w=8, h=3, unit="s", decimals=0,
     thresholds=[{"color": GOOD, "value": None}, {"color": WARN, "value": 86400}],
     desc="점검은 자동 실행되지 않음. 갱신: python3 -m secaudit --live --publish")
panels.append({
    "id": pid(), "type": "bargauge", "title": "구간별 위험 점수", "datasource": PROM,
    "description": "취약 항목 가중치 합 (치명 10, 높음 6, 중간 3, 낮음 1)",
    "gridPos": {"x": 0, "y": y + 7, "w": 8, "h": 9},
    "targets": [{"refId": "A", "expr": "sort_desc(max by (zone) (aicc_secaudit_zone_score))", "instant": True, "legendFormat": "{{zone}}"}],
    "fieldConfig": {"defaults": {"min": 0, "color": {"mode": "thresholds"}, "thresholds": {"mode": "absolute", "steps": [
        {"color": GOOD, "value": None}, {"color": WARN, "value": 1}, {"color": S2, "value": 10}, {"color": CRIT, "value": 20}]}},
        "overrides": []},
    "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                "reduceOptions": {"calcs": ["lastNotNull"]}},
})
panels.append({
    "id": pid(), "type": "table", "title": "취약 항목 (LIVE = 실행 중인 서비스에서 확인)", "datasource": PROM,
    "gridPos": {"x": 8, "y": y, "w": 16, "h": 16},
    "links": [{"title": "상세 보고서", "url": "http://localhost:8120", "targetBlank": True}],
    "targets": [{"refId": "A", "expr": "sort_desc(aicc_secaudit_finding)", "instant": True, "format": "table"}],
    "transformations": [{"id": "organize", "options": {
        "excludeByName": {"Time": True, "Value": True, "__name__": True, "instance": True, "job": True},
        "indexByName": {"severity": 0, "zone": 1, "id": 2, "title": 3, "where": 4, "fix": 5},
        "renameByName": {"severity": "등급", "zone": "구간", "id": "번호", "title": "취약점", "where": "위치", "fix": "조치"}}}],
    "fieldConfig": {"defaults": {}, "overrides": [
        {"matcher": {"id": "byName", "options": "등급"}, "properties": [
            {"id": "custom.width", "value": 70}, {"id": "custom.cellOptions", "value": {"type": "color-text"}},
            {"id": "mappings", "value": [{"type": "value", "options": {s: {"text": k, "color": c} for k, s, c in SEV}}]}]},
        {"matcher": {"id": "byName", "options": "번호"}, "properties": [{"id": "custom.width", "value": 80}]},
        {"matcher": {"id": "byName", "options": "구간"}, "properties": [{"id": "custom.width", "value": 170}]}]},
    "options": {"showHeader": True},
})
y += 8

# ---------------------------------------------------------------- 8. 알람 / 로그
y += 8
row("알람 · 로그", y)
y += 1
panels.append({
    "id": pid(), "type": "table", "title": "발생 중 알람 (Prometheus)", "datasource": PROM,
    "gridPos": {"x": 0, "y": y, "w": 9, "h": 9},
    "targets": [{"refId": "A", "expr": 'ALERTS{alertstate="firing"}', "instant": True,
                 "format": "table"}],
    "transformations": [{"id": "organize", "options": {
        "excludeByName": {"Time": True, "Value": True, "__name__": True, "alertstate": True,
                          "instance": True, "job": True, "component": True},
        "renameByName": {"alertname": "알람", "severity": "등급", "pbx": "PBX", "stage": "단계"}}}],
    "fieldConfig": {"defaults": {}, "overrides": [{
        "matcher": {"id": "byName", "options": "등급"},
        "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                       {"id": "mappings", "value": [{"type": "value", "options": {
                           "critical": {"color": CRIT, "text": "● critical"},
                           "major": {"color": CRIT, "text": "● major"},
                           "warning": {"color": WARN, "text": "▲ warning"}}}]}]}]},
    "options": {"showHeader": True},
})
panels.append({
    "id": pid(), "type": "logs", "title": "장애 관련 로그 (Loki)", "datasource": LOKI,
    "gridPos": {"x": 9, "y": y, "w": 15, "h": 9},
    "targets": [{"refId": "A", "expr":
                 '{container=~"sbc|pbx|pbx2|stt"} |~ "(?i)warn|error|fail|alert|acl|pike|dispatch|fork"'}],
    "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                "enableLogDetails": True},
})

dash = {
    "uid": "mini-aicc", "title": "mini AICC 운영 대시보드", "tags": ["aicc"],
    "timezone": "browser", "refresh": "5s", "schemaVersion": 39, "editable": True,
    "time": {"from": "now-15m", "to": "now"}, "panels": panels,
}
out = Path(__file__).parent / "dashboards" / "aicc.json"
out.write_text(json.dumps(dash, ensure_ascii=False, indent=1))
print(f"{out} ({len(panels)} panels)")
