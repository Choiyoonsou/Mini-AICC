"""CRM 화면 XSS 회귀 테스트: 모든 API 문자열에 공격 코드를 넣고 브라우저에서 실행되는지 확인

  docker run --rm --network none -v $PWD:/w:ro aicc-e2e python /w/scripts/crm_xss_e2e.py [HTML 경로]

응답은 브라우저 안에서 가로채 만든다 -> 서버·DB 를 쓰지 않고, 실제 데이터에 공격 코드를 남기지 않는다.
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGE = Path(sys.argv[1] if len(sys.argv) > 1 else
            Path(__file__).resolve().parent.parent / "crm-api/src/main/resources/static/index.html")


def bad(field):
    # 본문 삽입, 속성 탈출, onclick 문자열 탈출을 한 값에 담는다
    return f"x');hit('{field}:onclick');//<img src=x onerror=\"hit('{field}')\">\" onmouseover=\"hit('{field}:attr')\" '"


def rows(names, **fixed):
    return [{**{n: bad(n) for n in names.split()}, **fixed}]


CALLS = rows("CALL_ID PBX_NODE CALLER AGENT_ID INTENT AI_SUMMARY AI_RECOMMEND HANDOFF_REASON SUMMARY_ENGINE BOT_OUTCOME "
             "PII_MASKED_CNT DURATION_SEC STATUS", CHANNEL="BOT", BOT_VERIFIED="N", RECORDING_PATH=None)
GATE = {k: bad(k) for k in ("window", "matched", "matchRate", "threshold", "reason", "legacyCircuit")}
PLAN = {"avgMs": bad("avgMs"), "rows": bad("rows"), "plan": [bad("plan")]}
API = [   # 앞에서부터 먼저 맞는 것을 쓴다
    ("/utterances", rows("ROLE T_START TEXT_MASKED LATENCY_MS")),
    ("/api/me", {"name": bad("me")}),
    ("/api/crm/mode", {"mode": "SHADOW", "llm": bad("llm"), "readiness": {**GATE, "ready": False}}),
    ("/api/cti/agents", []),
    ("/api/crm/calls", CALLS),
    ("/api/crm/migration-logs", rows("ID CALL_ID TR_CODE PHONE MODE_NAME LEGACY_MS NEXTGEN_MS PARITY_MATCH DIFF_DETAIL")),
    ("/api/crm/audit-logs", rows("ID ACTOR ACTION TARGET_ID DETAIL CREATED_AT")),
    ("/api/crm/reconcile", {"checked": bad("checked"), "diffCount": 1, "fixed": bad("fixed"),
                            "diffs": [{"phone": bad("phone"), "diff": bad("diff"), "fixed": bad("dfixed")}]}),
    ("/api/crm/customer/", {"mode": "SHADOW", "parityMatch": False, "diffDetail": bad("diffDetail"), "fallback": True,
                            "source": bad("source"), "legacy": {"latencyMs": bad("lms"), "rawRequest": bad("raw")},
                            "customer": {k: bad(k) for k in ("NAME", "PHONE", "GRADE", "PLAN_NAME", "CARD")}}),
    ("/api/ops/explain-plan", {"totalRows": 1, "caller": bad("caller"), "index": PLAN, "full": PLAN}),
]


def handle(route):
    url = route.request.url
    if url == "http://crm.test/":
        return route.fulfill(body=PAGE.read_text(encoding="utf-8"), content_type="text/html")
    for path, body in API:
        if path in url:
            return route.fulfill(body=json.dumps(body), content_type="application/json")
    route.abort()          # <img src=x> 가 실패해야 onerror 가 불린다


with sync_playwright() as p:
    b = p.chromium.launch()
    g = b.new_page()
    errors = []
    g.add_init_script("window.hits = []; window.hit = f => { window.hits.push(f) }")
    g.on("pageerror", lambda e: errors.append(str(e)[:120]))
    g.route("**/*", handle)
    g.goto("http://crm.test/")
    g.wait_for_timeout(1200)
    row = g.locator("#tabContent tbody tr").first
    row.click()
    g.wait_for_timeout(400)
    selected = g.evaluate("selectedCallId") == CALLS[0]["CALL_ID"]      # 특수문자가 있는 ID 도 클릭으로 선택되는가
    g.evaluate("reconcile(false)")
    for tab in ("mig", "audit", "plan"):
        g.evaluate(f"showTab('{tab}')")
        g.wait_for_timeout(400)
    g.mouse.move(400, 400)
    hits = set(g.evaluate("window.hits"))
    errors = list(errors)          # 아래 정리 중에 3초 갱신이 끊겨 나는 오류는 제외
    g.unroute_all(behavior="ignoreErrors")
    b.close()

print(f"실행된 공격 코드 {len(hits)}개" + (": " + ", ".join(sorted(hits)) if hits else ""))
print("행 클릭 선택:", "정상" if selected else "실패", "| 화면 오류:", errors or "없음")
sys.exit(1 if hits or errors or not selected else 0)
