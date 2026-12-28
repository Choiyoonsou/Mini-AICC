import os


def _env(name, default, cast=str):
    return cast(os.environ.get(name, default))


# Asterisk ARI (다중 PBX 이중화 지원: "pbx1=http://10.10.2.30:8088,pbx2=http://10.10.2.31:8088")
ARI_URL = _env("ARI_URL", "http://10.10.2.30:8088")
ARI_NODES_RAW = _env("ARI_NODES", f"pbx1={ARI_URL}")
ARI_NODES = dict(item.split("=", 1) for item in ARI_NODES_RAW.split(",") if "=" in item)
ARI_USER = _env("ARI_USER", "mediafork")
ARI_PASS = _env("ARI_PASS", "mediafork-secret")
ARI_APP = _env("ARI_APP", "mediafork")

# Enterprise Java CRM/CTI 웹훅 (장애가 STT/통화에 영향 주지 않도록 비동기 전송)
CRM_URL = _env("CRM_URL", "")
CRM_TOKEN = _env("CRM_TOKEN", "")           # 서비스 토큰 (CRM 이 호출자를 구분)

# 미디어 포크 수신 (Asterisk ExternalMedia -> 여기로 RTP)
RTP_BIND = _env("RTP_BIND", "0.0.0.0")
RTP_PORT = _env("RTP_PORT", 4000, int)
EXTERNAL_HOST = _env("EXTERNAL_HOST", "10.10.2.40:4000")

# 웹 (상담원 화면, API, /metrics)
HTTP_PORT = _env("HTTP_PORT", 8080, int)

# ASR
WHISPER_MODEL = _env("WHISPER_MODEL", "small")
WHISPER_COMPUTE = _env("WHISPER_COMPUTE", "int8")
WHISPER_THREADS = _env("WHISPER_THREADS", 4, int)      # 워커 1개당 CPU 스레드
ASR_WORKERS = _env("ASR_WORKERS", 2, int)              # 동시 인식 작업 수
ASR_BEAM = _env("ASR_BEAM", 1, int)
ASR_PROMPT = _env("ASR_PROMPT", "")                    # 도메인 용어 힌트 (예: "고객센터 요금 로밍 자동이체")
# 보이스봇 대화용 별도 모델 (짧은 명령형 발화, 응답 속도 우선). 비우면 상담 전사 모델 공용
BOT_WHISPER_MODEL = _env("BOT_WHISPER_MODEL", "base")
BOT_WHISPER_THREADS = _env("BOT_WHISPER_THREADS", 4, int)
BOT_ASR_BEAM = _env("BOT_ASR_BEAM", 5, int)            # base 는 빔 1 에서 "토요일"->"투휴 1m" 오인식 (실측) -> 5
MODEL_DIR = _env("MODEL_DIR", "/models")

# VAD / 발화 끝점 검출
VAD_MODE = _env("VAD_MODE", 2, int)                    # 0~3, 클수록 엄격
VAD_END_SILENCE_MS = _env("VAD_END_SILENCE_MS", 600, int)
VAD_MAX_UTTERANCE_MS = _env("VAD_MAX_UTTERANCE_MS", 15000, int)
VAD_MIN_UTTERANCE_MS = _env("VAD_MIN_UTTERANCE_MS", 300, int)

# 녹취 / 개인정보
RECORD_DIR = _env("RECORD_DIR", "/recordings")
STORE_RAW_TEXT = _env("STORE_RAW_TEXT", "0") == "1"    # 원문(마스킹 전) 저장 여부. 운영 기본값은 미저장
