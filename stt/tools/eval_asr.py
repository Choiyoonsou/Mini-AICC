"""
ASR 설정별 인식률(CER)·속도(RTF) 오프라인 비교

  docker exec stt python /srv/tools/eval_asr.py

- 입력: /audio/customer.wav, /audio/agent.wav (실제 통화와 같은 8kHz mu-law), /audio/dialog_ref.json (정답)
- 정답 구간대로 잘라 Whisper 에 직접 입력 -> VAD 영향 없이 ASR 성능만 비교
- CER = 글자 편집거리 / 정답 글자수 (공백·문장부호 제외)
- 숫자 발화는 '삼만 이천' vs '3만 2000' 처럼 표기 차이만으로 오류가 커서 '숫자 제외 CER' 을 따로 집계
"""
import json
import re
import subprocess
import time

import numpy as np
from faster_whisper import WhisperModel

AUDIO = "/audio"
SR = 16000
CONFIGS = [
    # (이름, 모델, beam, 도메인 프롬프트)
    ("base  beam1", "base", 1, None),
    ("small beam1 (현재)", "small", 1, None),
    ("small beam5", "small", 5, None),
    ("small beam1 +도메인프롬프트", "small", 1, "미니통신 고객센터 상담. 요금, 데이터 로밍, 자동이체 카드 변경."),
]
NUMERIC = re.compile(r"공일공|일이삼사|삼만|이천")


def load(path):
    raw = subprocess.run(["sox", path, "-t", "raw", "-r", str(SR), "-e", "signed", "-b", "16", "-c", "1", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def norm(s):
    return re.sub(r"[\s\.,\?!~\-]", "", s)


def cer(ref, hyp):
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(h)], len(r)


def main():
    ref = json.load(open(f"{AUDIO}/dialog_ref.json"))
    offset = 3.3                                          # agent.wav 는 상담원 응답 시점부터
    tracks = {"customer": load(f"{AUDIO}/customer.wav"), "agent": load(f"{AUDIO}/agent.wav")}
    segs = []
    for t in ref["turns"]:
        base = 0 if t["role"] == "customer" else offset
        a, b = int((t["start"] - base - 0.2) * SR), int((t["end"] - base + 0.3) * SR)
        segs.append((t, tracks[t["role"]][max(a, 0):b]))
    audio_sec = sum(len(x) for _, x in segs) / SR

    print(f"평가 발화 {len(segs)}개, 음성 {audio_sec:.1f}초\n")
    models, rows = {}, []
    for name, model, beam, prompt in CONFIGS:
        if model not in models:
            models[model] = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=8,
                                         download_root="/models")
        m = models[model]
        m.transcribe(np.zeros(SR, np.float32), language="ko")   # 워밍업
        e_all = n_all = e_txt = n_txt = 0
        t0 = time.time()
        worst = []
        for t, x in segs:
            out, _ = m.transcribe(x, language="ko", beam_size=beam, temperature=0.0, vad_filter=False,
                                  condition_on_previous_text=False, without_timestamps=True,
                                  initial_prompt=prompt)
            hyp = " ".join(s.text.strip() for s in out)
            e, n = cer(t["text"], hyp)
            e_all += e
            n_all += n
            if not NUMERIC.search(t["text"]):
                e_txt += e
                n_txt += n
            if e:
                worst.append((e / n, t["text"], hyp))
        rtf = (time.time() - t0) / audio_sec
        rows.append((name, e_all / n_all, e_txt / n_txt, rtf))
        print(f"[{name}] CER 전체 {e_all / n_all:.1%} / 숫자제외 {e_txt / n_txt:.1%}  RTF {rtf:.2f}")
        for c, r, h in sorted(worst, reverse=True)[:3]:
            print(f"    {c:5.0%}  정답: {r}\n           인식: {h}")

    print("\n| 설정 | CER 전체 | CER 숫자 제외 | RTF (8스레드) |\n|---|---|---|---|")
    for name, a, b, r in rows:
        print(f"| {name} | {a:.1%} | {b:.1%} | {r:.2f} |")


if __name__ == "__main__":
    main()
