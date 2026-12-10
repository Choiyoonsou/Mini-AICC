from prometheus_client import Counter, Gauge, Histogram

# 과부하 시 수십 초까지 측정 가능하도록 상한 60s (13s 상한일 때 p95 53s 가 13s 로 잘려 보였음)
LAT_BUCKETS = (0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 5, 6, 8, 10, 15, 20, 30, 45, 60)

CALLS = Counter("aicc_stt_calls_total", "포크된 통화 수", ["pbx"])
ARI_UP = Gauge("aicc_stt_ari_connected", "PBX 별 ARI 이벤트 채널 연결 상태 (1=연결)", ["pbx"])
ACTIVE_STREAMS = Gauge("aicc_stt_active_streams", "현재 수신 중인 음성 스트림 수 (통화당 2)")
FORK_FAIL = Counter("aicc_stt_fork_failures_total", "미디어 포크 실패", ["stage"])
LOOP_LAG = Histogram("aicc_stt_event_loop_lag_seconds",
                     "asyncio 이벤트 루프 지연 (0.25s 타이머가 늦게 깨어난 시간). 크면 fork/웹소켓 응답이 막힘",
                     buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5))
LOOP_LAG_MAX = Gauge("aicc_stt_event_loop_lag_max_seconds", "최근 1분 최대 이벤트 루프 지연")
FORK_RETRY = Counter("aicc_stt_fork_retries_total", "ARI addChannel 경합(StasisStart 전) 재시도 횟수")

RTP_PACKETS = Counter("aicc_stt_rtp_packets_total", "수신 RTP 패킷")
RTP_LOST = Counter("aicc_stt_rtp_lost_total", "RTP 손실 패킷 (seq gap)")

UTTERANCES = Counter("aicc_stt_utterances_total", "인식 완료 발화 수", ["role"])
DROPPED = Counter("aicc_stt_utterances_dropped_total", "버려진 발화 (빈 결과/환각 필터)", ["reason"])
QUEUE = Gauge("aicc_stt_asr_queue_depth", "인식 대기 + 처리 중 발화 수")

LATENCY = Histogram("aicc_stt_latency_seconds",
                    "발화 종료(마지막 유성 프레임) -> 텍스트 생성까지", buckets=LAT_BUCKETS)
ASR_PROC = Histogram("aicc_stt_asr_processing_seconds", "Whisper 추론 시간", buckets=LAT_BUCKETS)
RTF = Histogram("aicc_stt_asr_rtf", "Real-time factor (추론시간 / 음성길이)",
                buckets=(0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1, 1.5, 2))

PII = Counter("aicc_stt_pii_masked_total", "마스킹된 개인정보", ["type"])


# 라벨 카운터를 0 으로 미리 생성 (첫 발생이 rate 에서 누락되지 않도록, 대시보드 'No data' 방지)
for _stage in ("not_ready", "unknown_pbx", "bad_call_id", "snoop", "external_media", "bridge"):
    FORK_FAIL.labels(_stage)
for _r in ("empty", "too_short", "hallucination"):
    DROPPED.labels(_r)
for _role in ("customer", "agent"):
    UTTERANCES.labels(_role)

# STT -> Java CRM/CTI 웹훅 (CRM 장애가 STT/통화에 전파되지 않음을 수치로 증명)
CRM_SENT = Counter("aicc_stt_crm_events_total", "CRM 웹훅 전송 결과", ["event", "result"])
CRM_QUEUE = Gauge("aicc_stt_crm_queue_depth", "CRM 웹훅 전송 대기 이벤트 수")
for _e in ("call-start", "utterance", "call-end"):
    for _res in ("ok", "error", "dropped"):
        CRM_SENT.labels(_e, _res)
