"""정적 점검: 저장소의 코드·설정만 읽는다 (서비스가 꺼져 있어도 동작)"""
import re
import subprocess
from pathlib import Path

try:
    import yaml
except ImportError:
    raise SystemExit("PyYAML 이 필요합니다: pip install pyyaml")

from .core import Source, Unknown, rule

JAVA = "crm-api/src/main/java/com/miniaicc/crm/"
CONTROLLER = JAVA + "controller/CtiCrmController.java"
CRYPTO = JAVA + "service/RecordingCryptoService.java"
CRM_PAGE = "crm-api/src/main/resources/static/index.html"


def java_method(src, name):
    """메서드 본문 (여는 중괄호부터 짝이 맞는 곳까지)"""
    m = src.need(r"\b%s\s*\([^{;]*\{" % name, f"{name}()", re.S)[0][0]
    depth, i = 1, m.end()
    while depth and i < len(src.text):
        depth += {"{": 1, "}": -1}.get(src.text[i], 0)
        i += 1
    return m.start(), src.text[m.start():i]


def load_yaml(root, rel):
    path = Path(root) / rel
    if not path.is_file():
        raise Unknown(f"파일 없음: {rel}")
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def compose(root):
    return load_yaml(root, "docker-compose.yml")[0]["services"]


def compose_line(root, service):
    return Source(root, "docker-compose.yml").need(r"^  %s:" % re.escape(service), service, re.M)[0][1]


def py_auth_or_origin(src):
    """들어오는 요청의 헤더를 검사하는가. 다른 서비스로 보내는 Authorization 헤더는 인증이 아니다"""
    return src.has(r"\.headers(?:\.get\(|\[)\s*[\"'](?:Origin|Authorization)[\"']|middlewares\s*=")


# ------------------------------------------------------------------ SBC
@rule("SBC-01", "sbc", "high", "SIP 플러딩 방어", "대량 INVITE 로 회선이 고갈되어 정상 고객이 전화를 못 건다",
      "외부 인터페이스에서 pike_check_req() 로 소스 IP 별 요청 수 제한", "CWE-770")
def sbc_pike(root):
    s = Source(root, "sbc/kamailio.cfg", "hash")
    s.need(r"request_route\s*\{", "request_route")
    hits = s.find(r"pike_check_req\(\)")
    return not hits, "pike 요청 제한 적용" if hits else "pike 요청 제한 없음", [w for _, w in hits]


@rule("SBC-02", "sbc", "high", "통신사 트렁크 ACL", "아무 IP 에서나 센터로 호를 넣을 수 있다",
      "허가된 통신사 대역($si) 이 아니면 403", "CWE-284")
def sbc_acl(root):
    s = Source(root, "sbc/kamailio.cfg", "hash")
    s.need(r"route\[INBOUND\]", "route[INBOUND]")
    hits = s.find(r"\$si\s*=~\s*CARRIER_NET")
    return not hits, "통신사 대역만 허용" if hits else "소스 IP 검사 없음", [w for _, w in hits]


@rule("SBC-03", "sbc", "medium", "WebRTC 입구의 Origin 검증",
      "WebSocket 호는 통신사 ACL 을 타지 않는다. 다른 웹사이트가 방문자 브라우저로 전화를 걸 수 있다",
      "ws_handle_handshake() 전에 $hdr(Origin) 을 허용 목록과 비교", "CWE-1385")
def sbc_ws_origin(root):
    s = Source(root, "sbc/kamailio.cfg", "hash")
    hits = s.need(r"ws_handle_handshake\(\)", "WebSocket 핸드셰이크")
    bad = not s.has(r"\$hdr\(Origin\)")
    return bad, "Origin 확인 없이 핸드셰이크 수락" if bad else "Origin 확인", [w for _, w in hits]


@rule("SBC-04", "sbc", "medium", "브라우저 구간 시그널링 암호화", "발신번호·통화 상대가 평문으로 흐른다 (도청·변조)",
      "tls 모듈 + WSS 리스너 사용, 평문 WS 리스너 제거", "CWE-319")
def sbc_tls(root):
    s = Source(root, "sbc/kamailio.cfg", "hash")
    s.need(r"^listen=", "listen", re.M)
    hits = s.find(r'^listen=tcp:\S+\s+name\s+"ws"', re.M)
    return bool(hits), "평문 WS 리스너" if hits else "평문 WS 리스너 없음", [w for _, w in hits]


# ------------------------------------------------------------------ PBX
@rule("PBX-01", "pbx", "medium", "ARI 계정 비밀번호 하드코딩",
      "공개 저장소에 비밀번호가 있어, 내부망에 들어오면 통화 도청(Snoop)·강제 종료가 가능하다",
      "password_format=crypt + 배포 시 주입, 기존 값은 폐기", "CWE-798")
def pbx_ari_password(root):
    s = Source(root, "pbx/ari.conf", "semi")
    hits = [w for m, w in s.need(r"^password\s*=\s*(\S+)", "password", re.M) if not m.group(1).startswith("$")]
    if s.has(r"^password_format\s*=\s*crypt", re.M):
        hits = []
    return bool(hits), "평문 비밀번호가 저장소에 있음" if hits else "평문 비밀번호 없음", hits   # 값은 출력하지 않는다


@rule("PBX-02", "pbx", "medium", "발신번호를 통한 파라미터 주입",
      "발신번호는 고객 단말이 정하는 값이다. '&' 를 넣으면 STT 포크 요청의 다른 항목(통화 ID 등)을 덧붙일 수 있다",
      "Set(__CALLER=${FILTER(0-9+,${CALLERID(num)})}) 로 숫자만 통과", "CWE-88")
def pbx_caller_injection(root):
    s = Source(root, "pbx/extensions.conf", "semi")
    s.need(r"CURL\([^\n]*\$\{CALLER\}", "CURL 의 CALLER 사용")
    hits = [w for _, w in s.find(r"Set\(__CALLER=\$\{CALLERID\(num\)\}\)")]
    return bool(hits), "발신번호를 거르지 않고 HTTP 요청에 결합" if hits else "발신번호 필터링 적용", hits


@rule("PBX-03", "pbx", "high", "SBC 우회 호 차단", "SBC 를 건너뛴 호가 PBX 에 직접 들어온다",
      "모든 endpoint 에 identify/match 지정, anonymous endpoint 금지", "CWE-284")
def pbx_trunk(root):
    where, bad = [], []
    for f in ("pbx/pjsip.conf", "pbx/pjsip-pbx2.conf"):
        s = Source(root, f, "semi")
        where += [w for _, w in s.need(r"^type=identify", "identify", re.M)]
        bad += [w for _, w in s.find(r"^\[anonymous\]|^match=0\.0\.0\.0/0", re.M)]
    return bool(bad), "출처 제한 없는 endpoint" if bad else "PBX 2대 모두 IP 로 출처 식별", bad or where


# ------------------------------------------------------------------ STT
@rule("STT-01", "stt", "high", "전사 화면 접근 통제",
      "로그인이 없고 Origin 도 보지 않는다. 상담원이 다른 웹사이트를 열면 그 사이트가 실시간 상담 내용을 읽을 수 있다",
      "세션 인증 추가, /ws 는 Origin 허용 목록 확인", "CWE-306, CWE-1385")
def stt_auth(root):
    s = Source(root, "stt/app/main.py")
    hits = s.need(r"web\.(?:get|post)\(\"/(?:ws|api/calls|api/fork)\"", "/ws, /api 경로")
    bad = not py_auth_or_origin(s)
    return bad, "인증·Origin 검사 없음" if bad else "접근 통제 있음", [w for _, w in hits]


@rule("STT-02", "stt", "high", "개인정보 원문 미저장", "카드번호·주민번호가 전사 파일에 평문으로 남는다",
      "STORE_RAW_TEXT 기본값 0 유지, 저장 전 pii.mask() 적용", "CWE-312")
def stt_raw(root):
    s = Source(root, "docker-compose.yml")
    m, w = s.need(r"STORE_RAW_TEXT:\s*\$\{STORE_RAW_TEXT:-(\w+)\}", "STORE_RAW_TEXT")[0]
    app = Source(root, "stt/app/main.py")
    masks = [x for _, x in app.find(r"pii\.mask\(")]
    bad = m.group(1) != "0" or not masks
    return bad, "원문 저장 또는 마스킹 누락" if bad else "마스킹본만 저장", [w] + masks


# ------------------------------------------------------------------ 봇
@rule("BOT-01", "bot", "high", "LLM 답변 검증 (프롬프트 인젝션 대비)",
      "고객 발화로 LLM 을 속여 잘못된 금액·처리 약속을 말하게 한다",
      "금전 문의는 LLM 앞에서 차단하고, 답변은 check_answer() 통과분만 재생", "CWE-1427")
def bot_guard(root):
    s = Source(root, "voicebot/orchestrator.py")
    s.need(r"async def answer\(", "answer()")
    call = s.find(r"guard = .*check_answer\(")
    gate = s.find(r"doc = None if money else")
    bad = not (call and gate)
    return bad, "입구 또는 출구 검증 누락" if bad else "입구(금전 차단)·출구(답변 검증) 모두 있음", [w for _, w in gate + call]


@rule("BOT-02", "bot", "medium", "봇 모니터 화면 접근 통제", "발신번호와 대화 기록이 인증 없이 /ws 로 나간다",
      "/ws 에서 Origin 확인 + 상담원용 이벤트는 세션 인증", "CWE-306, CWE-1385")
def bot_ws(root):
    s = Source(root, "voicebot/main.py")
    hits = s.need(r"web\.get\(\"/ws\"", "/ws")
    bad = not py_auth_or_origin(s)
    return bad, "인증·Origin 검사 없음" if bad else "접근 통제 있음", [w for _, w in hits]


@rule("BOT-03", "bot", "medium", "봇 화면 스크립트 삽입(XSS)", "발신번호에 HTML 을 넣으면 화면에서 실행된다",
      "발신번호는 textContent 로 넣거나 이스케이프", "CWE-79")
def bot_xss(root):
    s = Source(root, "voicebot/static/index.html")
    s.need(r"function sys\(html\)[^\n]*innerHTML", "sys()")
    hits = [w for _, w in s.find(r"sys\(`[^`]*\$\{m\.caller\}")]
    return bool(hits), "발신번호를 innerHTML 에 그대로 삽입" if hits else "이스케이프 적용", hits


# ------------------------------------------------------------------ CRM
@rule("CRM-01", "crm", "critical", "CRM API 인증",
      "누구나 고객 원장·상담 이력을 조회하고 카드 변경, 전환 모드 변경까지 할 수 있다",
      "Spring Security 도입: 상담원은 로그인 세션, STT·봇 웹훅은 서비스 토큰", "CWE-306")
def crm_auth(root):
    s = Source(root, CONTROLLER, "c")
    hits = s.need(r'@(?:Get|Post)Mapping\("(?:/crm/customer/\{phone\}|/crm/customer/\{phone\}/card|/crm/mode|/cti/call-end)"\)', "API 경로")
    guard = opened = False
    for f in (Path(root) / "crm-api/src/main/java").rglob("*.java"):
        j = Source(root, f.relative_to(root), "c")
        guard = guard or j.has(r"\bSecurityFilterChain\b|extends\s+OncePerRequestFilter|implements\s+HandlerInterceptor")
        opened = opened or j.has(r"anyRequest\(\)\s*\.permitAll")          # 필터가 있어도 기본이 '허용'이면 인증이 아니다
    guard = guard and not opened
    n = len(s.find(r"@(?:Get|Post)Mapping\("))
    return not guard, f"엔드포인트 {n}개에 인증 필터 없음" if not guard else "인증 필터 있음", [w for _, w in hits]


@rule("CRM-02", "crm", "critical", "녹취 청취 권한 우회",
      "수행자(actor)를 요청자가 직접 적는다. actor=qa_supervisor 라고 쓰면 녹취 청취 허용 목록을 통과하고, 감사로그에도 가짜 이름이 남는다",
      "actor 파라미터를 없애고 인증된 사용자(Principal)에서 가져오기", "CWE-290, CWE-639")
def crm_actor(root):
    s = Source(root, CONTROLLER, "c")
    s.need(r"crypto\.authorize\(", "청취 권한 확인")
    hits = [w for _, w in s.find(r'@RequestParam[^\n;{]*\bString actor\b|body\.getOrDefault\("actor"')]
    return bool(hits), f"요청 값을 수행자로 신뢰하는 곳 {len(hits)}개" if hits else "수행자를 요청에서 받지 않음", hits


@rule("CRM-03", "crm", "critical", "녹취 경로를 통한 서버 파일 읽기",
      "call-end 로 저장한 경로를 play 가 그대로 읽는다. 경로에 서버 파일을 넣으면 DB 비밀번호·녹취 암호키가 든 환경변수까지 노출될 수 있다",
      "저장과 재생 양쪽에서 경로를 정규화하고 /recordings 하위의 .wav/.enc 만 허용", "CWE-22, CWE-73")
def crm_path(root):
    s = Source(root, CONTROLLER, "c")
    c = Source(root, CRYPTO, "c")
    check = r"\bsafePath\("                    # safePath 자체가 정규화 + 폴더 확인을 하는지도 본다
    if c.has(r"public Path safePath\("):
        pos, body = java_method(c, "public Path safePath")
        if not (re.search(r"\.normalize\(\)", body) and re.search(r"startsWith\(baseDir\)", body) and "toRealPath()" in body):
            return True, "safePath() 의 폴더 확인이 불완전함", [c.at(pos)]
    where = []
    pos, body = java_method(s, "onCallEnd")
    if not re.search(check, body):
        where.append(s.at(pos + body.index("recording")))
    pos, body = java_method(s, "playRecording")
    cpos, cbody = java_method(c, "decryptRecording")
    if not re.search(check, body + cbody):
        where += [s.at(pos + body.index("decryptRecording(")), c.at(cpos + cbody.rindex("Files.readAllBytes"))]
    return bool(where), "경로 검증 누락" if where else "저장·재생 모두 경로 검증", where


@rule("CRM-04", "crm", "high", "CRM 화면 저장형 XSS",
      "발신번호·통화 ID·감사로그 값에 스크립트를 넣어 두면 상담원이 목록을 여는 순간 실행된다",
      "모든 값에 esc() 적용, onclick 문자열 대신 data 속성 + addEventListener", "CWE-79")
def crm_xss(root):
    s = Source(root, CRM_PAGE)
    s.need(r"const esc\s*=", "esc()")
    # DB 컬럼 값(대문자 이름)을 esc() 없이 출력. Number(...) 변환과 삼항식은 값이 그대로 나가지 않아 제외
    hits = [w for _, w in s.find(r"\$\{[a-z]+\.[A-Z][A-Z_]+(?:\s*(?:\|\||\?\?)[^}]*)?\}(?=[^`\n]*<)")]
    # onclick="f('${...}')" 는 esc() 를 씌워도 뚫린다: 속성 값은 HTML 디코딩된 뒤 JS 로 실행된다
    hits += [w for _, w in s.find(r'\bon[a-z]+="[^"\n]*\$\{(?:esc\()?[cr]\.')]
    return bool(hits), f"안전하지 않은 출력 {len(hits)}곳" if hits else "외부 입력 값 모두 이스케이프", hits


@rule("CRM-05", "crm", "critical", "SQL 인젝션", "고객 DB 전체 유출·변조",
      "바인드 변수(?) 사용. 리터럴 결합이 꼭 필요하면 허용 문자만 남기기", "CWE-89")
def crm_sqli(root):
    bad, safe, seen = [], [], False
    for f in sorted((Path(root) / JAVA).rglob("*.java")):
        s = Source(root, f.relative_to(root), "c")
        seen = seen or s.has(r"jdbc\.")
        for m, w in s.find(r"'\"\s*\+\s*(\w+)"):           # ... = '" + 변수
            a = re.search(r"\b%s\s*=\s*([^;]+);" % m.group(1), s.text)
            clean = a and re.search(r"replaceAll\(\"\[\^|nanoTime\(\)", a.group(1))
            (safe if clean else bad).append(w)
    if not seen:
        raise Unknown("JdbcTemplate 사용 코드를 찾지 못함")
    return bool(bad), "거르지 않은 변수를 SQL 에 결합" if bad else "바인드 변수 사용, 리터럴 결합은 숫자만 허용", bad or safe


@rule("CRM-06", "crm", "high", "녹취 암호화 방식", "녹취 파일이 유출되면 통화 내용이 그대로 노출된다",
      "AES-256-GCM, 매번 새 IV(SecureRandom), 키는 외부 주입", "CWE-327")
def crm_crypto(root):
    s = Source(root, CRYPTO, "c")
    hits = s.need(r"Cipher\.getInstance\(\"([^\"]+)\"\)", "Cipher")
    y = Source(root, "crm-api/src/main/resources/application.yml", "hash")
    key = y.need(r"aes-key-base64:\s*(\S+)", "AES 키 설정")[0]
    bad = [w for m, w in hits if m.group(1) != "AES/GCM/NoPadding"]
    if not s.has(r"random\.nextBytes\(iv\)"):
        bad.append(hits[0][1])
    if key[0].group(1) != "${RECORDING_AES_KEY}":
        bad.append(key[1])
    return bool(bad), "약한 암호화 설정 또는 키 기본값 존재" if bad else "AES-GCM, 임의 IV, 키 외부 주입", bad or [w for _, w in hits]


@rule("CRM-07", "crm", "high", "본인확인 무차별 대입 방지", "생년월일 6자리는 자동화하면 금방 맞힌다",
      "번호별 실패 횟수 제한 + 잠금 + 감사로그", "CWE-307")
def crm_bruteforce(root):
    s = Source(root, CONTROLLER, "c")
    pos, body = java_method(s, "verifyCustomer")
    m = re.search(r"fails\s*>=\s*\d+", body)
    return not m, "10분 내 실패 횟수로 잠금" if m else "실패 횟수 제한 없음", [s.at(pos + (m.start() if m else 0))]


# ------------------------------------------------------------------ 레거시
@rule("LEG-01", "legacy", "medium", "레거시 전문 인증", "내부망의 어떤 컨테이너든 카드 변경 전문(UPD_CARD)을 보낼 수 있다",
      "crm-api 와 레거시만 있는 전용 네트워크로 분리, 전문에 HMAC 추가", "CWE-306")
def legacy_auth(root):
    s = Source(root, "legacy-billing/legacy_billing.c", "c")
    hits = s.need(r'"UPD_CARD"\) == 0\) \{', "UPD_CARD 처리")
    nets = compose(root)["legacy-billing"].get("networks", {})
    shared = "core_net" in nets
    bad = shared and not s.has(r"hmac|allowed_peer|getpeername", re.I)
    return bad, "인증 없이 공용 내부망에 노출" if bad else "망 분리 또는 전문 인증 있음", [hits[0][1], compose_line(root, "legacy-billing")]


@rule("LEG-02", "legacy", "high", "C 버퍼 오버플로", "조작된 전문으로 데몬이 죽거나 코드가 실행된다",
      "gets/sprintf/strcat 금지, strcpy 는 상수만", "CWE-120")
def legacy_overflow(root):
    s = Source(root, "legacy-billing/legacy_billing.c", "c")
    good = s.need(r"static void trim_field\([^;{]*\{", "trim_field()")
    bad = [w for _, w in s.find(r'\b(?:gets|sprintf|vsprintf|strcat)\s*\(|\bstrcpy\s*\([^,]+,(?!\s*")')]
    return bool(bad), "길이 검사 없는 복사 함수 사용" if bad else "길이 제한 함수만 사용", bad or [w for _, w in good]


# ------------------------------------------------------------------ 콘솔 / 컨테이너
@rule("OPS-01", "ops", "high", "데모 콘솔 접근 통제",
      "로그인·CSRF 방어가 없다. 콘솔을 켜 둔 PC 에서 악성 페이지만 열어도 PBX 중지 같은 장애 주입이 실행된다",
      "POST 는 Origin 확인 + 로그인", "CWE-352")
def console_csrf(root):
    s = Source(root, "console/app.py")
    hits = s.need(r"web\.post\(\"/api/scenario/", "/api/scenario")
    bad = not py_auth_or_origin(s)
    return bad, "인증·Origin 검사 없음" if bad else "접근 통제 있음", [w for _, w in hits]


@rule("OPS-02", "ops", "high", "Docker 소켓 마운트",
      "이 컨테이너가 뚫리면 호스트 root 권한까지 넘어간다. ':ro' 는 소켓 파일에만 적용되고 API 호출은 막지 못한다",
      "docker-socket-proxy 로 필요한 API 만 허용", "CWE-250")
def docker_sock(root):
    bad = [n for n, c in compose(root).items()
           if any("docker.sock" in str(v) for v in c.get("volumes") or [])]
    return bool(bad), "소켓 마운트: " + ", ".join(bad) if bad else "소켓 마운트 없음", [compose_line(root, n) for n in bad]


@rule("OPS-03", "ops", "medium", "특권 컨테이너", "컨테이너 격리가 사실상 없어진다",
      "privileged 제거, 필요한 device/cap 만 추가", "CWE-250")
def privileged(root):
    bad = [n for n, c in compose(root).items() if c.get("privileged")]
    return bool(bad), "privileged: " + ", ".join(bad) if bad else "특권 컨테이너 없음", [compose_line(root, n) for n in bad]


@rule("OPS-04", "ops", "medium", "Grafana 관리자 비밀번호", "추측 가능한 비밀번호로 관리자 로그인이 된다",
      ".env 에서 주입: ${GRAFANA_PASSWORD:?}", "CWE-1392")
def grafana_pw(root):
    pw = str((compose(root)["grafana"].get("environment") or {}).get("GF_SECURITY_ADMIN_PASSWORD", "admin"))
    bad = not pw.startswith("${") or ":-" in pw
    return bad, "비밀번호가 설정 파일에 고정" if bad else "외부 주입", [compose_line(root, "grafana")]


@rule("OPS-05", "ops", "high", "관리 포트 외부 노출", "인증 없는 화면들이 같은 와이파이의 누구에게나 열린다",
      '포트는 "127.0.0.1:호스트:컨테이너" 로 바인딩', "CWE-668")
def ports(root):
    svc = compose(root)
    ok_prefix = ("127.0.0.1:", "${LAN_IP:-127.0.0.1}:")      # LAN_IP: 휴대폰 데모 입구 (다이제스트 인증)
    bad = [n for n, c in svc.items()
           if any(not (isinstance(p, str) and p.startswith(ok_prefix)) for p in c.get("ports") or [])]
    where = [compose_line(root, n) for n in bad]
    kind = "k8s/kind-config.yaml"                            # kind 는 listenAddress 가 없으면 0.0.0.0
    for node in load_yaml(root, kind)[0]["nodes"]:
        for m in node.get("extraPortMappings") or []:
            if m.get("listenAddress") != "127.0.0.1":
                bad.append(f"kind {m['hostPort']}")
                where.append(Source(root, kind).need(r"hostPort:\s*%s" % m["hostPort"], "hostPort")[0][1])
    return bool(bad), "전체 인터페이스에 노출: " + ", ".join(bad) if bad else "모든 포트가 127.0.0.1 에만 열림", where


@rule("OPS-06", "ops", "low", "컨테이너 root 실행", "앱이 뚫렸을 때 컨테이너 안에서 곧바로 root 권한을 얻는다",
      "Dockerfile 에 USER 추가 (녹취 볼륨 소유권도 함께 조정)", "CWE-250")
def root_user(root):
    files = ["crm-api/Dockerfile", "stt/Dockerfile", "tts/Dockerfile", "legacy-billing/Dockerfile"]
    bad = [f for f in files if not Source(root, f, "hash").has(r"^USER\s+(?!root|0\b)\S+", re.M)]
    return bool(bad), f"USER 지정 없는 이미지 {len(bad)}개" if bad else "일반 사용자로 실행", bad


SECRET = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}\b|"
                    r"^(?:ORACLE_PASSWORD|AICC_DB_PASSWORD|RECORDING_AES_KEY)=[^\s$%]{8,}", re.M)


@rule("OPS-07", "ops", "critical", "비밀값 커밋 여부", "공개 저장소에서 DB 비밀번호·암호키가 유출된다",
      ".gitignore 유지, 커밋됐다면 값 교체 후 이력 제거", "CWE-540")
def committed_secrets(root):
    p = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise Unknown("git 저장소가 아님")
    files = [f for f in p.stdout.decode().split("\0") if f]
    bad = [f for f in files if Path(f).name == ".env" or Path(f).suffix in (".key", ".pem")]
    for f in files:
        path = Path(root) / f
        if path.is_file() and path.stat().st_size < 1000000 and path.suffix not in (".png", ".wav"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            bad += [f"{f}:{text.count(chr(10), 0, m.start()) + 1}" for m in SECRET.finditer(text)]
    return bool(bad), "커밋된 비밀값 발견" if bad else f"추적 파일 {len(files)}개에 비밀값 없음 (현재 파일 기준, 과거 이력 제외)", bad


# ------------------------------------------------------------------ 배포
@rule("DEP-01", "deploy", "medium", "Pod 보안 설정", "컨테이너 탈취 시 권한 상승을 막는 장치가 없다",
      "securityContext: runAsNonRoot, allowPrivilegeEscalation=false, capabilities drop ALL", "CWE-250")
def k8s_context(root):
    rel = "k8s/crm-api.yaml"
    dep = next((d for d in load_yaml(root, rel) if d.get("kind") == "Deployment"), None)
    if not dep:
        raise Unknown("Deployment 없음")
    pod = dep["spec"]["template"]["spec"]
    bad = False
    for c in pod["containers"]:
        sc = {**(pod.get("securityContext") or {}), **(c.get("securityContext") or {})}
        bad = bad or not sc.get("runAsNonRoot") or sc.get("allowPrivilegeEscalation") is not False
    return bad, "securityContext 미설정" if bad else "권한 제한 설정됨", [Source(root, rel).need(r"containers:", "containers")[0][1]]


@rule("DEP-02", "deploy", "low", "외부 파일 무결성 검증", "내려받는 파일이 바꿔치기돼도 알 수 없다",
      "sha256sum -c 로 확인한 뒤 압축 해제", "CWE-494")
def checksums(root):
    bad = []
    for f in ("tts/Dockerfile", ".github/workflows/ci.yml"):
        s = Source(root, f, "hash")
        if not s.has(r"sha256sum\s+(?:-c|--check)"):
            bad += [w for _, w in s.find(r"curl[^\n]*(?:\\\n[^\n]*)?\|\s*tar")]
    return bool(bad), "체크섬 확인 없이 다운로드 후 사용" if bad else "체크섬 확인", bad


@rule("DEP-03", "deploy", "low", "CI 액션 버전 고정", "액션의 태그가 바뀌면 CI 에서 다른 코드가 실행된다",
      "uses: 를 커밋 SHA(40자)로 고정", "CWE-829")
def pinned_actions(root):
    s = Source(root, ".github/workflows/ci.yml", "hash")
    bad = [w for m, w in s.need(r"uses:\s*[\w./-]+@(\S+)", "uses") if not re.match(r"[0-9a-f]{40}$", m.group(1))]
    return bool(bad), f"태그로 참조하는 액션 {len(bad)}개" if bad else "커밋 SHA 로 고정", bad
