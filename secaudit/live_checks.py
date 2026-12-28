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


def each_crm(path, vulnerable, what):
    """compose 판(8090)과 K8s 판(8091)을 모두 확인: 한쪽만 고치면 다른 쪽이 구멍으로 남는다"""
    codes = {}
    for port in (8090, 8091):
        try:
            codes[port] = status(port, "GET", path)
        except Unknown:
            pass
    if not codes:
        raise Unknown("CRM 응답 없음 (서비스 꺼짐)")
    detail = f"{what} → " + ", ".join(f":{p} HTTP {c}" for p, c in codes.items())
    if vulnerable in codes.values():
        return True, detail, []
    if set(codes.values()) <= {401, 403}:
        return False, detail + " 차단", []
    raise Unknown(detail + ", 판정 불가")


@rule("LIVE-01", "crm", "critical", "[실측] 인증 없이 상담 이력 조회", "CRM-01 확인", "CRM-01 참고", live=True)
def live_crm(_):
    return each_crm("/api/crm/calls", 200, "로그인 없이 GET /api/crm/calls")


@rule("LIVE-02", "crm", "critical", "[실측] 수행자 이름만 바꿔 녹취 권한 통과", "CRM-02 확인", "CRM-02 참고", live=True)
def live_actor(_):
    # 없는 통화라 권한이 막히면 401/403, 통과하면 404 (녹취 파일에는 닿지 않는다)
    return each_crm("/api/recordings/secaudit-none/play?actor=qa_supervisor", 404, "actor=qa_supervisor 로 청취 요청")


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


@rule("LIVE-06", "ops", "high", "[실측] 관리 포트 외부 노출", "OPS-05 확인",
      "8091 은 kind 클러스터를 다시 만들어야 바뀐다 (k8s/kind-config.yaml 의 listenAddress)", live=True)
def live_ports(_):
    ours = {3000, 8000, 8080, 8090, 8091, 8110, 8120, 9091, 1521}
    seen, exposed = set(), set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = open(name).read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            f = row.split()
            addr, port = f[1].split(":")
            if f[3] == "0A" and int(port, 16) in ours:                 # 0A = LISTEN
                seen.add(int(port, 16))
                if not int(addr, 16):                                  # 0.0.0.0 / ::
                    exposed.add(int(port, 16))
    if not seen:
        raise Unknown("열린 포트 없음 (서비스 꺼짐)")
    if exposed:
        return True, "모든 네트워크에 열린 포트: " + ", ".join(map(str, sorted(exposed))), []
    return False, f"포트 {len(seen)}개 모두 이 PC 에서만 접속 가능", []
