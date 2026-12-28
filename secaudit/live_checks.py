"""실측 점검 (--live): 정적 점검의 결론을 실행 중인 서비스에서 확인

원칙
  - 대상은 이 PC(127.0.0.1)로 고정. 주소를 인자로 받지 않는다
  - 데이터를 바꾸지 않는 요청만 보낸다. 존재하지 않는 통화 ID·시나리오 이름을 쓰고, 응답 본문은 출력하지 않는다
"""
import http.client

from .core import Unknown, rule

EVIL = "http://secaudit.invalid"        # 외부 사이트를 흉내 낸 Origin
WS = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
      "Sec-WebSocket-Key": "c2VjYXVkaXQtcHJvYmUtMQ==", "Origin": EVIL}


def status(port, method, path, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request(method, path, headers=headers or {})
        return c.getresponse().status
    except (OSError, http.client.HTTPException):
        raise Unknown(f"127.0.0.1:{port} 응답 없음 (서비스 꺼짐)")
    finally:
        c.close()


def judge(code, vulnerable, blocked, what):
    """예상한 두 경우가 아니면(5xx 등) 판정하지 않는다"""
    if code == vulnerable:
        return True, f"{what} → HTTP {code}", []
    if code in blocked:
        return False, f"{what} → HTTP {code} 차단", []
    raise Unknown(f"{what} → HTTP {code}, 판정 불가")


@rule("LIVE-01", "crm", "critical", "[실측] 인증 없이 상담 이력 조회", "CRM-01 확인", "CRM-01 참고", live=True)
def live_crm(_):
    return judge(status(8090, "GET", "/api/crm/calls"), 200, (401, 403), "로그인 없이 GET /api/crm/calls")


@rule("LIVE-02", "crm", "critical", "[실측] 수행자 이름만 바꿔 녹취 권한 통과", "CRM-02 확인", "CRM-02 참고", live=True)
def live_actor(_):
    # 없는 통화라 권한이 막히면 403, 통과하면 404 (녹취 파일에는 닿지 않는다)
    code = status(8090, "GET", "/api/recordings/secaudit-none/play?actor=qa_supervisor")
    return judge(code, 404, (401, 403), "actor=qa_supervisor 로 청취 요청")


@rule("LIVE-03", "stt", "high", "[실측] 외부 사이트에서 전사 화면 연결", "STT-01 확인", "STT-01 참고", live=True)
def live_stt_ws(_):
    return judge(status(8080, "GET", "/ws", WS), 101, (401, 403), "외부 Origin 으로 STT /ws 연결")


@rule("LIVE-04", "bot", "medium", "[실측] 외부 사이트에서 봇 모니터 연결", "BOT-02 확인", "BOT-02 참고", live=True)
def live_bot_ws(_):
    return judge(status(8110, "GET", "/ws", WS), 101, (401, 403), "외부 Origin 으로 봇 /ws 연결")


@rule("LIVE-05", "ops", "high", "[실측] 외부 사이트에서 콘솔 명령 전송", "OPS-01 확인", "OPS-01 참고", live=True)
def live_console(_):
    # 없는 시나리오라 실행되는 것은 없다. 404 = 요청이 명령 처리부까지 도달했다는 뜻
    code = status(8000, "POST", "/api/scenario/secaudit_probe", {"Origin": EVIL, "Content-Length": "0"})
    return judge(code, 404, (401, 403), "외부 Origin 으로 POST /api/scenario")
