#!/usr/bin/env python3
"""롤링 배포 중 무중단 여부 측정.

배포가 진행되는 동안 crm-api 에 일정 RPS 로 요청을 보내고, 실패 건수와 응답 버전 전환 시점을 기록한다.
  python3 scripts/k8s_rolling_probe.py --seconds 60 &
  ./scripts/k8s_deploy.sh v2
→ 상담원 화면이 배포 중에 에러를 보는가? 를 숫자로 답한다.
"""
import argparse
import collections
import concurrent.futures as cf
import json
import time
import urllib.request

import crm_auth

ap = argparse.ArgumentParser()
ap.add_argument("--url", default="http://localhost:8091")
ap.add_argument("--seconds", type=int, default=60)
ap.add_argument("--rps", type=int, default=20)
ap.add_argument("--path", default="/api/crm/calls")
args = ap.parse_args()
AUTH = crm_auth.headers()


def one():
    t = time.time()
    try:
        # 버전 확인과 실제 기능(DB) 호출을 같은 연결 정책으로 (keep-alive 없이 매번 새 연결 = 상담원 브라우저 다수와 유사)
        with urllib.request.urlopen(urllib.request.Request(args.url + args.path, headers=AUTH), timeout=5) as r:
            r.read()
            code = r.status
        with urllib.request.urlopen(args.url + "/actuator/info", timeout=5) as r:
            ver = json.load(r)["app"]["version"]
        return t, code, ver, time.time() - t, ""
    except Exception as e:  # noqa: BLE001 - 어떤 실패든 집계
        return t, 0, "-", time.time() - t, type(e).__name__ + ":" + str(e)[:60]


results = []
start = time.time()
with cf.ThreadPoolExecutor(max_workers=args.rps * 2) as ex:
    futs = []
    n = 0
    while time.time() - start < args.seconds:
        futs.append(ex.submit(one))
        n += 1
        time.sleep(max(0.0, start + n / args.rps - time.time()))
    results = [f.result() for f in futs]

results.sort()
errors = [r for r in results if r[1] != 200]
lat = sorted(r[3] for r in results if r[1] == 200)
p = lambda q: lat[min(len(lat) - 1, int(len(lat) * q))] * 1000 if lat else 0  # noqa: E731

# 버전 전환 타임라인 (초 단위 버킷)
timeline = collections.OrderedDict()
for t, code, ver, _, _ in results:
    sec = int(t - start)
    timeline.setdefault(sec, collections.Counter())[ver if code == 200 else "ERR"] += 1
changes, last = [], None
for sec, c in timeline.items():
    sig = ",".join(f"{k}:{v}" for k, v in sorted(c.items()))
    if set(c) != last:
        changes.append(f"  t+{sec:>3}s  {sig}")
        last = set(c)

print(f"requests={len(results)} errors={len(errors)} "
      f"success={100 * (len(results) - len(errors)) / max(1, len(results)):.2f}% "
      f"p50={p(.5):.0f}ms p95={p(.95):.0f}ms p99={p(.99):.0f}ms")
print("버전 전환 타임라인 (구성이 바뀐 초만):")
print("\n".join(changes))
if errors:
    print("에러 예시:")
    for e in collections.Counter(r[4] for r in errors).most_common(5):
        print(f"  {e[1]}x {e[0]}")
