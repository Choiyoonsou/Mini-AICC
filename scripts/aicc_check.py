#!/usr/bin/env python3
"""
mini AICC 일일 점검 / 장애 1차 진단 스크립트

  python3 scripts/aicc_check.py          # 사람이 읽는 표
  python3 scripts/aicc_check.py --json   # 연동용 JSON

종료 코드: 0=정상, 1=경고, 2=위험  (cron/Nagios 방식 연동 가능)
  예) */5 * * * * python3 /path/aicc_check.py --json >> /var/log/aicc_check.log || <알림 전송>

점검 항목 (통화 경로 순서: 외부 -> 내부)
  1. 컨테이너 기동 상태
  2. SBC: dispatcher 의 PBX 상태, rtpengine 연결
  3. PBX: SBC 트렁크 도달성(OPTIONS), 활성 채널
  4. STT: 헬스(ASR 로딩, PBX 별 ARI 연결)
  5. 모니터링: Prometheus 수집 대상, 발생 중 알람
  6. 업무계: CTI/CRM API, Oracle 커넥션 풀, 전환 모드/레거시 서킷/게이트, C 레거시 HEALTH 전문, LLM
  7. 장애 훈련 잔존 (tc netem 이 남아 운영 통화를 열화시키는지)
  8. 녹취 저장소 용량, 미암호화(평문) 녹취 잔존 여부
"""
import json
import shutil
import time
from pathlib import Path
import subprocess
import sys
import urllib.request

import crm_auth

OK, WARN, CRIT = "OK", "WARN", "CRIT"
results = []


def add(area, item, status, detail=""):
    results.append({"area": area, "item": item, "status": status, "detail": detail})


def sh(*cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except Exception as e:
        return 1, str(e)


def http_json(url, headers=None):
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5))
    except Exception:
        return None


def check_containers():
    core = ["sbc", "rtpengine", "pbx", "pbx2", "stt", "agent"]
    mon = ["oracle", "crm-api", "legacy-billing", "voicebot", "tts", "ollama", "prometheus", "grafana", "loki", "alloy", "cadvisor", "console"]
    _, out = sh("docker", "ps", "-a", "--format", "{{.Names}} {{.State}}")
    state = dict(l.split(" ", 1) for l in out.strip().splitlines() if " " in l)
    for c in core + mon:
        s = state.get(c, "missing")
        level = OK if s == "running" else (CRIT if c in core else WARN)
        add("컨테이너", c, level, s)


def check_sbc():
    rc, out = sh("docker", "exec", "sbc", "kamcmd", "dispatcher.list")
    if rc != 0:
        add("SBC", "dispatcher", CRIT, "kamcmd 실패 - Kamailio 응답 없음")
        return
    uris = [l.split("URI:")[1].strip() for l in out.splitlines() if "URI:" in l]
    flags = [l.split("FLAGS:")[1].strip() for l in out.splitlines() if "FLAGS:" in l]
    active = 0
    for u, f in zip(uris, flags):
        up = f.startswith("A")
        active += up
        add("SBC", f"PBX {u}", OK if up else WARN, f"flags={f} ({'분배 중' if up else '분배 제외'})")
    if active == 0:
        add("SBC", "가용 PBX", CRIT, "0대 - 신규 착신 불가")
    elif active < len(uris):
        add("SBC", "가용 PBX", WARN, f"{active}/{len(uris)} - 이중화 깨짐 (단일 장애점)")
    rc, out = sh("docker", "exec", "sbc", "kamcmd", "rtpengine.show", "all")
    add("SBC", "rtpengine", OK if "disabled: 0" in out else CRIT,
        "연결됨" if "disabled: 0" in out else "비활성 - 미디어 중계 불가(무음)")


def check_pbx():
    for c in ("pbx", "pbx2"):
        rc, out = sh("docker", "exec", c, "asterisk", "-rx", "pjsip show contacts")
        if rc != 0:
            add("PBX", c, CRIT, "asterisk CLI 응답 없음")
            continue
        sbc_ok = any("sbc/" in l and "Avail" in l for l in out.splitlines())
        add("PBX", f"{c} → SBC 트렁크", OK if sbc_ok else CRIT,
            "Avail" if sbc_ok else "SBC 도달 불가")
        _, ch = sh("docker", "exec", c, "asterisk", "-rx", "core show channels count")
        line = next((l for l in ch.splitlines() if "active call" in l), "").strip()
        add("PBX", f"{c} 통화", OK, line or "-")


def check_stt():
    h = http_json("http://localhost:8080/healthz")
    if h is None:
        add("STT", "헬스", WARN, "응답 없음 - 통화는 정상, 전사 불가")
        return
    add("STT", "ASR 모델", OK if h["asr_ready"] else WARN, "로딩 완료" if h["asr_ready"] else "로딩 중")
    for node, up in h["ari_connected"].items():
        add("STT", f"ARI {node}", OK if up else WARN, "연결" if up else "끊김 - 해당 PBX 통화 전사 불가")
    add("STT", "전사 중 스트림", OK, str(h["active_streams"]))


def check_bot():
    """Day 7 AI 보이스봇(114). 봇 장애 시 다이얼플랜이 상담원으로 직행하므로 WARN (통화 불가 아님)"""
    h = http_json("http://localhost:8110/healthz")
    if h is None:
        add("보이스봇", "헬스", WARN, "응답 없음 - 114 호는 상담원 직행(Stasis 실패 분기)")
        return
    for node, up in h["ari_connected"].items():
        add("보이스봇", f"ARI {node}", OK if up else WARN, "연결" if up else "끊김 - 해당 PBX 의 114 호는 상담원 직행")
    add("보이스봇", "TTS 캐시(고정 안내문)", OK if h["tts_cache"] >= 10 else WARN, f"{h['tts_cache']}개")
    t = http_json("http://10.10.2.46:8100/healthz")
    add("보이스봇", "TTS 엔진", OK if t else WARN, t["engine"] if t else "응답 없음 - 캐시된 안내문만 재생 가능")
    # 좀비 콜: 고객 단말이 BYE 없이 사라진 호 (rtp_timeout 30s 로 정리되어야 함)
    for c in ("pbx", "pbx2"):
        _, out = sh("docker", "exec", c, "asterisk", "-rx", "core show channels concise")
        # concise 형식: Channel!Context!Exten!Prio!State!App!Data!CallerID!Acct!PeerAcct!AMA!Duration(초)!...
        f = [l.split("!") for l in out.splitlines() if l.startswith("PJSIP/sbc")]
        old = [x for x in f if len(x) > 11 and x[11].isdigit() and int(x[11]) > 1800]
        add("보이스봇", f"{c} 장기 통화(30분+)", OK if not old else WARN, f"{len(old)}건" + (" - 좀비 콜 의심" if old else ""))


def check_crm():
    h = http_json("http://localhost:8090/actuator/health")
    if h is None or h.get("status") != "UP":
        add("CRM", "CTI/CRM API", WARN, "응답 없음 - 통화/전사 정상, 상담이력 누락 -> 복구 후 crm_replay.py")
        return
    add("CRM", "CTI/CRM API", OK, "UP")
    m = http_json("http://localhost:8090/actuator/metrics/hikaricp.connections.pending")
    pend = m["measurements"][0]["value"] if m else -1
    add("CRM", "Oracle 커넥션 풀 대기", OK if pend == 0 else WARN, f"pending={pend:.0f}")
    m = http_json("http://localhost:8090/api/crm/mode", crm_auth.headers())
    if m:
        g = m["readiness"]
        add("CRM", "전환 모드", OK, f"{m['mode']} (NEXTGEN 게이트: 일치율 {g['matchRate']}% / 기준 {g['threshold']}%)")
        add("CRM", "레거시 서킷브레이커", OK if g["legacyCircuit"] == "CLOSED" else WARN,
            g["legacyCircuit"] + ("" if g["legacyCircuit"] == "CLOSED" else " - Screen Pop Oracle 대체 응답 중"))
        add("CRM", "LLM 요약", OK if m["llm"] != "disabled" else WARN, m["llm"])
    # C 레거시: 실제 HEALTH 전문 왕복 (포트 열림이 아니라 업무 응답까지 확인)
    rc, out = sh("docker", "exec", "crm-api", "sh", "-c",
                 "printf '%-128s' HEALTH | timeout 3 nc 10.10.2.71 7000 | head -c 120")
    ok = out.startswith("0000")
    add("CRM", "C 레거시 HEALTH 전문", OK if ok else WARN,
        out[36:100].strip() if ok else "응답 없음 - LEGACY/SHADOW 는 Oracle 대체 응답")


def check_fault_injection():
    """장애 훈련에서 주입한 tc netem 이 남아 있으면 운영 통화가 조용히 열화된다 (Day 5 실측: 30분간 5% 손실 잔존)"""
    for c in ("pbx", "pbx2", "sbc", "stt", "legacy-billing"):
        rc, out = sh("docker", "run", "--rm", "--net", f"container:{c}", "--cap-add", "NET_ADMIN",
                     "mini-aicc-sbc", "tc", "qdisc", "show", "dev", "eth0", timeout=20)
        if rc != 0:
            continue
        if "netem" in out:
            add("장애주입", c, CRIT, "tc netem 잔존: " + out.split("netem", 1)[1].strip()[:60] + " -> 콘솔 '전체 원복'")
    if not any(r["area"] == "장애주입" for r in results):
        add("장애주입", "tc netem 잔존", OK, "없음")


def check_monitoring():
    t = http_json("http://localhost:9091/api/v1/targets")
    if t is None:
        add("모니터링", "Prometheus", WARN, "응답 없음 - 관측 불가")
        return
    down = [x["scrapeUrl"].split("/")[2] for x in t["data"]["activeTargets"] if x["health"] != "up"]
    add("모니터링", "수집 대상", OK if not down else WARN, "전체 정상" if not down else "down: " + ", ".join(down))
    a = http_json("http://localhost:9091/api/v1/alerts") or {"data": {"alerts": []}}
    firing = [x for x in a["data"]["alerts"] if x["state"] == "firing"]
    for x in firing:
        sev = x["labels"].get("severity", "")
        add("알람", x["labels"]["alertname"], CRIT if sev in ("critical", "major") else WARN,
            x["annotations"].get("summary", ""))
    if not firing:
        add("알람", "발생 중 알람", OK, "없음")


def check_storage():
    u = shutil.disk_usage(".")
    pct = u.used / u.total * 100
    add("저장소", "녹취 디스크", OK if pct < 80 else (WARN if pct < 90 else CRIT),
        f"사용률 {pct:.0f}% (여유 {u.free / 2**30:.1f}GB)")
    # 통화 종료 후 10분 넘게 평문 WAV 가 남아 있으면 암호화 누락 (CRM 장애 중 종료된 통화 등)
    root = Path(__file__).resolve().parent.parent / "recordings"
    stale = [p for p in root.glob("*/*.wav") if time.time() - p.stat().st_mtime > 600]
    add("저장소", "평문 녹취 잔존", OK if not stale else WARN,
        "없음 (전량 AES-256-GCM)" if not stale else f"{len(stale)}건 - crm_replay.py <일자> 로 암호화")


def main():
    for f in (check_containers, check_sbc, check_pbx, check_stt, check_bot, check_crm, check_fault_injection,
              check_monitoring, check_storage):
        f()
    worst = 2 if any(r["status"] == CRIT for r in results) else 1 if any(r["status"] == WARN for r in results) else 0
    if "--json" in sys.argv:
        print(json.dumps({"result": [OK, WARN, CRIT][worst], "checks": results}, ensure_ascii=False))
    else:
        icon = {OK: "\033[32m OK \033[0m", WARN: "\033[33mWARN\033[0m", CRIT: "\033[31mCRIT\033[0m"}
        for r in results:
            if r["status"] != OK or "-v" in sys.argv or r["area"] in ("SBC", "STT", "CRM", "장애주입", "알람"):
                print(f"[{icon[r['status']]}] {r['area']:<6} {r['item']:<28} {r['detail']}")
        n = {s: sum(r["status"] == s for r in results) for s in (OK, WARN, CRIT)}
        print(f"\n종합: {[OK, WARN, CRIT][worst]}  (OK {n[OK]} / WARN {n[WARN]} / CRIT {n[CRIT]}, 전체 -v)")
    sys.exit(worst)


if __name__ == "__main__":
    main()
