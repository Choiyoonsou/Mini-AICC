#!/usr/bin/env python3
"""보이스봇 E2E: 헤드리스 Chromium 으로 브라우저 전화 페이지(:8110)를 열어 녹음 시나리오를 실행하고
대화·지연·결과 이벤트를 수집한다. 실제 경로 그대로: WebRTC -> SBC(WS, DTLS-SRTP) -> PBX -> 봇.

  docker run --rm --network host -v $PWD/scripts:/s mcr.microsoft.com/playwright/python:v1.49.0-jammy \
      python /s/bot_e2e.py A
"""
import json
import os
import sys
import time

from playwright.sync_api import sync_playwright

KEY = sys.argv[1] if len(sys.argv) > 1 else "A"
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8110"
TIMEOUT = int(sys.argv[3]) if len(sys.argv) > 3 else 150
HOLD = int(os.environ.get("HOLD", "3"))
SHOTS = sys.argv[4] if len(sys.argv) > 4 else ""      # 스크린샷 저장 디렉터리 (핵심 이벤트 시점)

with sync_playwright() as p:
    b = p.chromium.launch(args=["--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required"])
    pg = b.new_page(viewport={"width": 1500, "height": 900})
    events = []
    pg.expose_function("__collect", lambda m: events.append(json.loads(m)))
    pg.add_init_script("""
      const _WS = window.WebSocket;
      window.WebSocket = function(u, p) { const w = new _WS(u, p);
        if (String(u).endsWith('/ws')) w.addEventListener('message', e => window.__collect(e.data));
        return w; };
      window.WebSocket.prototype = _WS.prototype; Object.assign(window.WebSocket, _WS);
    """)
    pg.on("console", lambda m: print("  [browser]", m.text) if m.type in ("error", "warning") else None)
    pg.goto(URL)
    pg.wait_for_selector(".scn")
    pg.wait_for_timeout(1000)
    base = len(events)                    # 화면 접속 시 재전송되는 이전 통화 이벤트는 제외
    t0 = time.time()
    pg.locator(".scn").nth(ord(KEY) - ord("A")).click()
    end = None
    heard = 0.0                           # 봇이 첫 안내를 마친 시점에 브라우저가 실제로 받은 음성 에너지
    shot_n, seen = 0, 0
    while time.time() - t0 < TIMEOUT:
        pg.wait_for_timeout(300)
        new = events[base:]
        if SHOTS:
            for e in new[seen:]:
                if (e.get("type") == "nlu_path" and e.get("engine", "").startswith("LLM")) or e.get("type") in ("tool", "handoff", "agent"):
                    pg.wait_for_timeout(350)
                    shot_n += 1
                    pg.screenshot(path=f"{SHOTS}/{KEY}_{shot_n:02d}_{e['type']}.png")
            seen = len(new)
        if not heard and any(e.get("type") == "await_input" for e in new):
            heard = pg.evaluate("""async () => { let en = 0; if (session && session.connection)
                (await session.connection.getStats()).forEach(s => { if (s.type === 'inbound-rtp' && s.kind === 'audio') en = s.totalAudioEnergy || 0; });
                return en; }""") or -1.0
        cid0 = next((e["call_id"] for e in new if e.get("type") == "start"), None)
        mine = [e for e in new if e.get("call_id") == cid0 and e.get("type") in ("end", "handoff")]
        if mine:
            end = mine[-1]
            pg.wait_for_timeout(HOLD * 1000)      # 이관 후 상담원과 연결을 유지할 시간
            break
    status = pg.inner_text("#status")
    if pg.locator("#hang").is_enabled():        # 정상 종료(BYE) 후 닫기 — 그냥 닫으면 PBX 에 좀비 콜이 남음 (실측)
        pg.click("#hang")
        pg.wait_for_timeout(1500)
    b.close()

cid = next((e["call_id"] for e in events[base:] if e["type"] == "start"), None)
for e in events:
    if e.get("call_id") != cid:
        continue
    t = e["type"]
    if t in ("bot", "customer"):
        print(f"{e['t']:6.1f}s {'봇  ' if t == 'bot' else '고객'}: {e['text']}")
    elif t == "intent":
        print(f"{e['t']:6.1f}s   └ 의도 {e['intent']} ({e['engine']} {e['ms']}ms)")
    elif t == "route":
        print(f"{e['t']:6.1f}s   └ 오케스트레이터 -> {e['track']} ({e['why']})")
    elif t == "agent":
        print(f"{e['t']:6.1f}s   └ 에이전트 답변 by={e['by']} guard={e['guard']} {e['ms']}ms")
    elif t == "tool":
        print(f"{e['t']:6.1f}s   └ 도구 {e['tool']} ok={e['ok']} {e['ms']}ms")
    elif t == "trace":
        print(f"{e['t']:6.1f}s   └ 턴{e['turn']} 응답 {e.get('response_ms')}ms (asr {e.get('asr_ms')} nlu {e.get('nlu_ms')} "
              f"tool {e.get('tool_ms', 0)} tts {e.get('tts_ms')}{' cache' if e.get('tts_cached') else ''})")
    elif t in ("handoff", "end", "barge_in"):
        print(f"{e['t']:6.1f}s ** {t} {e.get('outcome', '')} {e.get('reason', '')} {e.get('dept', '')} {e.get('agent', '')} {e.get('agent_name', '')}")
print("결과:", (end or {}).get("type"), (end or {}).get("outcome", (end or {}).get("reason")), "| 화면 상태:", status)
# 텍스트 이벤트만 보면 '봇 음성이 고객에게 전혀 안 들리는' 장애를 놓친다 (실제로 놓쳤음) -> 실제 수신 음성을 판정에 포함
print("봇 음성 수신:", f"OK (에너지 {heard:.3f})" if heard > 0.001 else "실패 - 고객에게 봇 음성이 들리지 않음")
sys.exit(0 if end and heard > 0.001 else 1)
