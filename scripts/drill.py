#!/usr/bin/env python3
"""
장애 훈련 자동 실행 + 타임라인 기록 (데모 콘솔 API 사용 = 브라우저 버튼과 동일한 동작)

  python3 scripts/drill.py pbx     # ① PBX1 장애 -> SBC 페일오버
  python3 scripts/drill.py stt     # ② STT 장애 -> 통화 유지
  python3 scripts/drill.py loss    # ③ 내부망 패킷 손실 5%
  python3 scripts/drill.py crm     # ④ CTI/CRM(Java) 장애 -> 통화/전사 유지 + 복구 후 재적재
  python3 scripts/drill.py legacy  # ⑤ C 레거시 지연/다운 -> 서킷브레이커 + Oracle 대체 응답

각 단계 시각(T+초)을 출력 -> docs/day3.md 장애 보고서의 근거 데이터
"""
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import crm_auth

CONSOLE = "http://localhost:8000"
PROM = "http://localhost:9091"
T0 = time.time()


def ts():
    return f"T+{time.time() - T0:5.1f}s"


def say(msg):
    print(f"{ts()}  {msg}", flush=True)


def post(scn):
    urllib.request.urlopen(urllib.request.Request(f"{CONSOLE}/api/scenario/{scn}", method="POST"), timeout=10)


def state():
    return json.load(urllib.request.urlopen(f"{CONSOLE}/api/state", timeout=5))


def prom(q):
    url = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": q})
    r = json.load(urllib.request.urlopen(url, timeout=5))["data"]["result"]
    return r


def firing():
    return {a["name"] for a in state()["alerts"]}


def wait_until(desc, cond, timeout=120, step=1):
    start = time.time()
    while time.time() - start < timeout:
        if cond():
            say(f"✔ {desc} ({time.time() - start:.1f}s 소요)")
            return True
        time.sleep(step)
    say(f"✘ {desc} - {timeout}s 내 미발생")
    return False


def jobs_done(n_jobs):
    js = state()["jobs"][:n_jobs]
    return js and all(j["status"] != "running" for j in js)


def last_jobs(n):
    return [(j["kind"], j["ok"], j["fail"]) for j in state()["jobs"][:n]]


def dispatcher():
    out = subprocess.run(["docker", "exec", "sbc", "kamcmd", "dispatcher.list"],
                         capture_output=True, text=True).stdout
    uris = [l.split("URI:")[1].strip() for l in out.splitlines() if "URI:" in l]
    flags = [l.split("FLAGS:")[1].strip() for l in out.splitlines() if "FLAGS:" in l]
    return dict(zip(uris, flags))


def drill_pbx():
    say("시작: 동시 2콜 발신 (라운드로빈으로 PBX1/PBX2 에 1콜씩)")
    post("call?n=2")
    time.sleep(20)
    say(f"통화 중 상태: dispatcher={dispatcher()}")
    say("장애 주입: PBX1 중지")
    post("pbx1_down")
    wait_until("SBC dispatcher 가 PBX1 을 비활성(I*) 처리",
               lambda: dispatcher().get("sip:10.10.2.30:5060", "A").startswith("I"), 60, 0.5)
    wait_until("PbxDown 알람 발생", lambda: "PbxDown" in firing(), 90)
    say("신규 착신: 2콜 발신 (PBX1 제외 상태)")
    post("call?n=2")
    wait_until("모든 통화 작업 종료", lambda: jobs_done(2), 200, 3)
    say(f"결과: {last_jobs(2)}")
    disp = prom('sum by (pbx) (increase(kamailio_sbc_dispatch_total[4m]))')
    say("최근 4분 PBX 별 분배: " + ", ".join(f"{r['metric']['pbx']}={float(r['value'][1]):.0f}" for r in disp))
    say("복구: PBX1 기동")
    post("pbx1_up")
    wait_until("SBC dispatcher 가 PBX1 재활성(AP)",
               lambda: dispatcher().get("sip:10.10.2.30:5060", "").startswith("A"), 90, 0.5)
    wait_until("PbxDown 알람 해제", lambda: "PbxDown" not in firing(), 90)


def drill_stt():
    say("장애 주입: STT 중지")
    post("stt_down")
    wait_until("SttDown 알람 발생", lambda: "SttDown" in firing(), 90)
    say("STT 다운 상태에서 1콜 발신")
    post("call?n=1")
    wait_until("통화 작업 종료", lambda: jobs_done(1), 150, 3)
    say(f"결과: {last_jobs(1)}")
    out = subprocess.run(["sh", "-c", "docker exec pbx grep 'Ext. s: STT fork failed' /var/log/asterisk/messages.log | tail -1;"
                          "docker exec pbx2 grep 'Ext. s: STT fork failed' /var/log/asterisk/messages.log | tail -1"],
                         capture_output=True, text=True).stdout.strip()
    say(f"PBX 로그: {out[-140:]}")
    say("복구: STT 기동")
    post("stt_up")
    wait_until("STT 헬스 정상 (모델 로딩 완료)",
               lambda: subprocess.run(["curl", "-sf", "localhost:8080/healthz"], capture_output=True).returncode == 0,
               120, 2)
    wait_until("SttDown 알람 해제", lambda: "SttDown" not in firing(), 90)


def drill_loss():
    say("1콜 발신")
    post("call?n=1")
    time.sleep(15)
    say("장애 주입: 내부망(PBX 송신) 패킷 손실 5%")
    post("loss_on")
    wait_until("RtpLossHigh 알람 발생", lambda: "RtpLossHigh" in firing(), 90)
    r = prom('sum(rate(aicc_stt_rtp_lost_total[1m])) / clamp_min(sum(rate(aicc_stt_rtp_packets_total[1m])), 1)')
    say(f"STT 수신 RTP 손실률: {float(r[0]['value'][1]) * 100:.1f}%" if r else "손실률 조회 실패")
    wait_until("통화 작업 종료", lambda: jobs_done(1), 150, 3)
    say(f"결과: {last_jobs(1)}")
    say("복구: 패킷 손실 해제")
    post("loss_off")
    wait_until("RtpLossHigh 알람 해제", lambda: "RtpLossHigh" not in firing(), 120)


def crm_call(cid):
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(f"http://localhost:8090/api/crm/calls/{cid}", headers=crm_auth.headers()), timeout=5))
    except Exception:
        return None


def drill_crm():
    utt0 = float(prom("sum(aicc_stt_utterances_total)")[0]["value"][1])
    say("1콜 발신")
    post("call?n=1")
    time.sleep(15)
    calls = json.load(urllib.request.urlopen("http://localhost:8080/api/calls", timeout=5))
    cid = max(calls, key=lambda c: c["started"])["call_id"]
    say(f"통화 중: {cid} (CRM 적재 상태={crm_call(cid) and crm_call(cid)['STATUS']})")
    say("장애 주입: CTI/CRM API 중지")
    post("crm_down")
    wait_until("CrmApiDown 알람 발생", lambda: "CrmApiDown" in firing(), 90)
    wait_until("SttCrmWebhookFailing 알람 발생", lambda: "SttCrmWebhookFailing" in firing(), 90)
    wait_until("통화 작업 종료", lambda: jobs_done(1), 150, 3)
    say(f"결과: {last_jobs(1)}")
    utt1 = float(prom("sum(aicc_stt_utterances_total)")[0]["value"][1])
    lost = prom('sum by (event, result) (aicc_stt_crm_events_total{result=~"error|dropped"})')
    say(f"CRM 다운 중 STT 전사 발화 +{utt1 - utt0:.0f}건 (전사 정상) / CRM 유실: "
        + ", ".join(f"{r['metric']['event']}:{r['metric']['result']}={float(r['value'][1]):.0f}" for r in lost))
    out = subprocess.run(["sh", "-c", "docker logs stt 2>&1 | grep 'CRM circuit OPEN' | tail -1"],
                         capture_output=True, text=True).stdout.strip()
    say(f"STT 로그: {out[-90:]}")
    say("복구: CTI/CRM API 기동")
    post("crm_up")
    wait_until("CRM 헬스 정상", lambda: subprocess.run(["curl", "-sf", "localhost:8090/actuator/health"],
                                                     capture_output=True).returncode == 0, 120, 2)
    say(f"복구 직후 {cid}: {crm_call(cid)}")
    say("재적재: scripts/crm_replay.py")
    out = subprocess.run([sys.executable, "scripts/crm_replay.py"], capture_output=True, text=True).stdout
    say("  " + out.strip().splitlines()[-1])
    say(f"재적재 후 {cid}: {crm_call(cid)}")
    wait_until("CrmApiDown 알람 해제", lambda: "CrmApiDown" not in firing(), 90)


def screen_pop(i):
    """Screen Pop 1회: (응답 ms, 원장, 대체여부, 레거시 응답코드)"""
    t = time.time()
    r = json.load(urllib.request.urlopen(urllib.request.Request(f"http://localhost:8090/api/crm/customer/01012340001?callId=DRILL-{i}", headers=crm_auth.headers()), timeout=10))
    return (int((time.time() - t) * 1000), r.get("source"), r.get("fallback"),
            (r.get("legacy") or {}).get("resCode", "-"))


def circuit():
    r = prom('resilience4j_circuitbreaker_state{name="legacy"} == 1')
    return r[0]["metric"]["state"].upper() if r else "?"


def pops(tag, n, gap=0.5):
    out = []
    for i in range(n):
        out.append(screen_pop(f"{tag}{i}"))
        time.sleep(gap)
    say(f"  Screen Pop {n}회 [{tag}] 응답ms={[o[0] for o in out]} 원장={sorted(set(o[1] for o in out))} "
        f"대체={sum(1 for o in out if o[2])}건 레거시코드={[o[3] for o in out]}")
    return out


def drill_legacy():
    mode = json.load(urllib.request.urlopen(urllib.request.Request("http://localhost:8090/api/crm/mode", headers=crm_auth.headers())))["mode"]
    say(f"현재 전환 모드: {mode} (원장={'Oracle' if mode == 'NEXTGEN' else 'C 레거시'}), 레거시 서킷={circuit()}")
    pops("base", 3)
    say("장애 주입 A: C 레거시 응답 지연 +1.5s (netem)")
    post("legacy_slow_on")
    pops("slow", 8)
    wait_until("서킷 OPEN", lambda: circuit() == "OPEN", 30)
    wait_until("LegacyCircuitOpen 알람", lambda: "LegacyCircuitOpen" in firing(), 60)
    pops("open", 3)
    say("복구 A: 지연 해제 -> OPEN 20s 후 HALF_OPEN 시험 호출 2건 성공 시 CLOSED")
    post("legacy_slow_off")
    wait_until("서킷 HALF_OPEN", lambda: circuit() == "HALF_OPEN", 40)
    pops("half", 2)
    wait_until("서킷 CLOSED", lambda: circuit() == "CLOSED", 30)
    say("장애 주입 B: C 레거시 프로세스 다운")
    post("legacy_down")
    pops("down", 7)
    wait_until("LegacyDown 알람", lambda: "LegacyDown" in firing(), 60)
    say(f"서킷 상태: {circuit()}")
    say("복구 B: 레거시 기동")
    post("legacy_up")
    wait_until("서킷 CLOSED (HALF_OPEN 시험 통과)", lambda: (screen_pop("rec")[3] == "0000" and circuit() == "CLOSED"), 60, 3)
    pops("after", 3)
    wait_until("LegacyDown/LegacyCircuitOpen 알람 해제",
               lambda: not ({"LegacyDown", "LegacyCircuitOpen"} & firing()), 90)


if __name__ == "__main__":
    {"pbx": drill_pbx, "stt": drill_stt, "loss": drill_loss, "crm": drill_crm,
     "legacy": drill_legacy}[sys.argv[1]]()
