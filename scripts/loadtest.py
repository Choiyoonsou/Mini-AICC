#!/usr/bin/env python3
"""
STT 용량 산정 부하 테스트

  동시 통화 N 을 단계적으로 올리며 (기본 1,2,4,6,8) 각 단계마다
    - 통화 성공/실패 (SIPp)
    - STT 지연 p50/p95/max  : 녹취 JSON 의 발화별 실측치 (Prometheus 히스토그램보다 정확)
    - 발화 인식 수          : 기대치 = 통화당 11
    - ASR 대기열 최대치      : Prometheus max_over_time
    - STT 컨테이너 CPU      : cAdvisor (코어 수)
  를 측정해 표로 출력하고 docs/capacity.md 에 저장한다.

  사용: python3 scripts/loadtest.py [1,2,4,6,8]
"""
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROM = "http://localhost:9091"
CALL_MS = 76000
EXPECTED_UTT = 11
LEVELS = [int(x) for x in (sys.argv[1] if len(sys.argv) > 1 else "1,2,3,4,6").split(",")]
SLO_P95 = 5.0


def prom(q):
    url = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": q})
    try:
        r = json.load(urllib.request.urlopen(url, timeout=5))["data"]["result"]
        return float(r[0]["value"][1]) if r else 0.0
    except Exception:
        return float("nan")


def run_calls(n):
    cmd = ["docker", "exec", "customer", "sipp", "10.10.1.20:5060", "-sf", "/scenarios/uac_customer.xml",
           "-s", "1588", "-i", "10.10.1.10", "-p", "5099", "-mi", "10.10.1.10",
           "-min_rtp_port", "45000", "-max_rtp_port", "45999",
           "-m", str(n), "-l", str(n), "-r", str(n), "-d", str(CALL_MS), "-nostdin", "-timeout", "200s"]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    ok = re.findall(r"Successful call\s*\|\s*\d+\s*\|\s*(\d+)", out)
    fail = re.findall(r"Failed call\s*\|\s*\d+\s*\|\s*(\d+)", out)
    return (int(ok[-1]) if ok else 0), (int(fail[-1]) if fail else n)


def call_results(since, until):
    """통화 시작 시각(call_id 의 epoch)으로 단계에 귀속.
    파일 mtime 기준은 적체 시 다음 단계로 섞이므로 사용하지 않는다."""
    lat, utts, calls = [], [], 0
    for f in glob.glob(os.path.join(ROOT, "recordings", "*", "*.json")):
        d = json.load(open(f))
        try:
            started = float(d["call_id"].split("-", 1)[1])
        except (KeyError, IndexError, ValueError):
            continue
        if not since <= started < until:
            continue
        calls += 1
        utts.append(len(d["transcript"]))
        lat += [e["latency_ms"] / 1000 for e in d["transcript"]]
    return calls, utts, lat


def pct(xs, p):
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main():
    cfg = subprocess.run(["docker", "exec", "stt", "sh", "-c",
                          "echo $WHISPER_MODEL workers=$ASR_WORKERS threads=$WHISPER_THREADS beam=$ASR_BEAM"],
                         capture_output=True, text=True).stdout.strip()
    print(f"STT 설정: {cfg}\n")
    rows = []
    for n in LEVELS:
        t0 = time.time()
        print(f"[동시 {n}콜] 발신 ...", flush=True)
        ok, fail = run_calls(n)
        t_end = time.time()
        # 적체 해소 대기: 대기열/스트림이 0 이 될 때까지 (다음 단계와 섞이지 않게)
        drain = 0.0
        while time.time() - t_end < 600:
            if prom("sum(aicc_stt_asr_queue_depth)") == 0 and prom("sum(aicc_stt_active_streams)") == 0:
                break
            time.sleep(2)
        drain = time.time() - t_end
        time.sleep(4)                                    # 녹취 JSON 저장 대기
        win = int(time.time() - t0)
        calls, utts, lat = call_results(t0 - 5, t_end)
        qmax = prom(f"max_over_time(sum(aicc_stt_asr_queue_depth)[{win}s:2s])")
        # 컨테이너 재시작 시 시계열이 여러 개 생기므로 반드시 sum
        cpu_q = 'sum(rate(container_cpu_usage_seconds_total{name="stt"}[30s]))'
        cpu = prom(f"avg_over_time(({cpu_q})[{int(t_end - t0)}s:5s])")
        cpu_max = prom(f"max_over_time(({cpu_q})[{win}s:5s])")
        row = {
            "n": n, "ok": ok, "fail": fail, "forked": calls,
            "utt": f"{sum(utts)}/{n * EXPECTED_UTT}",
            "p50": statistics.median(lat) if lat else float("nan"),
            "p95": pct(lat, 95), "max": max(lat) if lat else float("nan"),
            "qmax": qmax, "cpu": cpu, "cpu_max": cpu_max, "drain": drain,
        }
        row["slo"] = "OK" if row["p95"] <= SLO_P95 and fail == 0 else "초과"
        rows.append(row)
        print("   성공 {ok}/{n}  전사 {forked}통화  발화 {utt}  지연 p50 {p50:.1f}s p95 {p95:.1f}s "
              "max {max:.1f}s  대기열max {qmax:.0f}  CPU avg {cpu:.1f} / max {cpu_max:.1f}코어  적체해소 {drain:.0f}s -> {slo}"
              .format(**row), flush=True)
        time.sleep(10)

    head = ("| 동시 통화 | 통화 성공 | 발화 인식 | 지연 p50 | 지연 p95 | 지연 max | ASR 대기열 max "
            "| STT CPU 평균/최대 (코어) | 통화 종료 후 적체 해소 | SLO(p95≤5s) |\n|---|---|---|---|---|---|---|---|---|---|\n")
    body = "".join(
        "| {n} | {ok}/{n} | {utt} | {p50:.1f}s | {p95:.1f}s | {max:.1f}s | {qmax:.0f} | {cpu:.1f} / {cpu_max:.1f} | {drain:.0f}s | {slo} |\n"
        .format(**r) for r in rows)
    md = (f"# STT 용량 측정 결과\n\n- 측정 시각: {time.strftime('%Y-%m-%d %H:%M')}\n"
          f"- STT 설정: `{cfg}` (CPU 8코어 PC)\n- 통화: TTS 상담 대화 74초, 통화당 발화 11건\n"
          f"- 지연 = 발화 종료(마지막 유성 프레임) → 텍스트 생성, 녹취 JSON 실측\n\n" + head + body)
    out = os.path.join(ROOT, "docs", "capacity_raw.md")
    with open(out, "a") as f:
        f.write(md + "\n")
    print("\n" + head + body + f"\n-> {out} 에 추가 저장")


if __name__ == "__main__":
    main()
