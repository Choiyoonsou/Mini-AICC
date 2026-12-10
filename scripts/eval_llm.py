#!/usr/bin/env python3
"""
상담 요약 LLM 평가 (모델 선택 근거 데이터)

운영(crm-api)과 같은 프롬프트 파일 + 같은 검증 규칙으로, 실제 녹취 전사 N건에 대해 모델별 정확도/지연을 잰다.
  docker run --rm --network mini-aicc_core_net -v $PWD:/w:ro python:3.12-slim \
      python -I /w/scripts/eval_llm.py qwen2.5:0.5b qwen2.5:1.5b

채점 (정답 기준: 상담 시나리오 sipp/audio/dialog_ref.json 의 사실)
  inquiry : 요금/로밍/청구 언급          amount : '3만 2000원' 계열 금액을 전사 그대로 추출
  action  : 카드 변경/등록 언급           halluc : 검증에서 버려진 금액 수 (전사에 없거나 숫자 아닌 것)
  reject  : 검증 실패로 LLM 요약을 버리고 규칙 요약 유지한 건수
"""
import glob, json, os, re, sys, time, urllib.request

ROOT = "/w"
PROMPT = open(f"{ROOT}/crm-api/src/main/resources/prompts/summary_system.txt", encoding="utf-8").read()
# crm-api AiAgentService.WON 과 동일 규칙: 표기가 달라도 값(원)이 전사에 있어야 인정
WON = re.compile(r"(\d[\d,]*)\s*만(?:\s*(\d[\d,]*)\s*천)?(?:\s*(\d[\d,]*))?\s*원?"
                 r"|(\d[\d,]*)\s*천\s*원?|(\d[\d,]*)\s*원")


def amounts_in(text):
    n = lambda x: int(x.replace(",", ""))
    out = []
    for m in WON.finditer(text or ""):
        g = m.groups()
        if g[0]:
            out.append(n(g[0]) * 10000 + (n(g[1]) * 1000 if g[1] else 0) + (n(g[2]) if g[2] else 0))
        elif g[3]:
            out.append(n(g[3]) * 1000)
        else:
            out.append(n(g[4]))
    return out
N = int(os.environ.get("N", "10"))


def dialogs():
    fs = sorted(glob.glob(f"{ROOT}/recordings/2026*/*.json"), key=os.path.getmtime, reverse=True)
    out = []
    for f in fs:
        m = json.load(open(f))
        if len(m["transcript"]) >= 10:          # 전체 상담 대화가 녹취된 통화만
            out.append("\n".join(("상담원: " if u["role"] == "agent" else "고객: ") + u["text"] for u in m["transcript"]))
        if len(out) == N:
            break
    return out


def run(model, conv):
    body = json.dumps({"model": model, "stream": False, "format": "json", "keep_alive": "24h",
                       "options": {"temperature": 0, "num_predict": 200, "num_thread": 2},
                       "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": conv}]}).encode()
    t = time.time()
    r = json.load(urllib.request.urlopen(urllib.request.Request(
        "http://10.10.2.73:11434/api/chat", body, {"Content-Type": "application/json"}), timeout=300))
    return r["message"]["content"], time.time() - t


def score(out, conv):
    s = {"json": 0, "inquiry": 0, "amount": 0, "action": 0, "halluc": 0, "reject": 0}
    try:
        j = json.loads(out)
    except Exception:
        s["reject"] = 1
        return s, None
    s["json"] = 1
    inq = (j.get("inquiry") or "").strip()
    agent_lines = [l for l in conv.splitlines() if l.startswith("상담원: ")]
    if not inq or (len(inq) >= 10 and any(inq in l for l in agent_lines)):
        s["reject"] = 1
    s["inquiry"] = int(bool(re.search("요금|로밍|청구", inq)))
    spoken = set(amounts_in(conv))
    ok = []
    for a in j.get("amounts") or []:
        v = amounts_in(str(a))
        if v and v[0] in spoken:
            ok.append(v[0])
        elif str(a).strip():
            s["halluc"] += 1
    s["amount"] = int(32000 in ok)
    s["action"] = int(any("카드" in str(x) for x in (j.get("actions") or [])))
    return s, j


if __name__ == "__main__":
    convs = dialogs()
    print(f"평가 전사 {len(convs)}건\n")
    for model in sys.argv[1:]:
        run(model, convs[0])                              # 모델 로딩 (워밍업, 미집계)
        tot, lat = {}, []
        for i, c in enumerate(convs):
            out, sec = run(model, c)
            sc, j = score(out, c)
            lat.append(sec)
            for k, v in sc.items():
                tot[k] = tot.get(k, 0) + v
            if i < 2:
                print(f"  [{model} 예시{i+1}] {json.dumps(j, ensure_ascii=False) if j else out[:120]}")
        lat.sort()
        n = len(convs)
        print(f"== {model}: 지연 p50 {lat[n//2]:.1f}s / max {lat[-1]:.1f}s | JSON {tot['json']}/{n} | "
              f"문의 {tot['inquiry']}/{n} | 금액 {tot['amount']}/{n} | 처리 {tot['action']}/{n} | "
              f"버린 금액 {tot['halluc']} | 요약 거부 {tot['reject']}/{n}\n")
