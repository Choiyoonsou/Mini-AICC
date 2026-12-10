"""
상담 대화 대본(dialog.json) -> gTTS -> 고객/상담원 음원(8kHz mono mu-law WAV) 생성

통화 타임라인 (고객 기준 t=0 은 IVR 응답 시점)
  0.0s ~ 3.3s : IVR 안내멘트 + 상담원 호출  (agent_answer_offset_sec)
  3.3s ~      : 상담원 응답 -> 대화 시작
고객 SIPp 는 t=0 부터, 상담원 SIPp 는 응답 시점(3.3s) 부터 각자 음원을 재생하므로
상담원 트랙은 offset 만큼 앞을 잘라서 저장한다.

출력: /audio/customer.wav, /audio/agent.wav, /audio/dialog_ref.json (정답 대본, CER 평가용)
"""
import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np
from gtts import gTTS

SR = 8000
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "/audio")
DIALOG = Path(sys.argv[1] if len(sys.argv) > 1 else "/srv/tools/dialog.json")

# 같은 TTS 목소리라 화자 구분을 위해 피치/속도 조정
VOICE_FX = {
    "agent": ["tempo", "1.1", "pitch", "150"],
    "customer": ["tempo", "1.05", "pitch", "-250"],
}


def tts_pcm(text: str, role: str, tmp: Path) -> np.ndarray:
    mp3 = tmp / "t.mp3"
    wav = tmp / "t.wav"
    gTTS(text=text, lang="ko").save(str(mp3))
    subprocess.run(
        ["sox", str(mp3), "-r", str(SR), "-c", "1", "-b", "16", "-e", "signed-integer",
         str(wav), "norm", "-3", *VOICE_FX[role]],
        check=True,
    )
    with wave.open(str(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def save_ulaw(pcm: np.ndarray, path: Path, tmp: Path):
    raw = tmp / "raw.wav"
    with wave.open(str(raw), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.astype(np.int16).tobytes())
    subprocess.run(["sox", str(raw), "-e", "mu-law", "-b", "8", str(path)], check=True)


def main():
    d = json.loads(DIALOG.read_text())
    offset, gap = d["agent_answer_offset_sec"], d["gap_sec"]
    OUT.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        t_cur = offset + 0.8          # 상담원 응답 후 첫 인사까지 약간의 텀
        placed = []
        for i, turn in enumerate(d["turns"]):
            pcm = tts_pcm(turn["text"], turn["role"], tmp)
            dur = len(pcm) / SR
            placed.append((turn["role"], t_cur, pcm, turn["text"]))
            print(f"  [{t_cur:6.2f}s +{dur:4.1f}s] {turn['role']:8s} {turn['text']}")
            t_cur += dur + gap

        # RTP 패킷(20ms=160샘플) 배수로 맞춤. 아니면 마지막 패킷이 0x00 패딩되는데
        # mu-law 0x00 은 최대 음량 -> 통화 끝에 '딱' 클릭 -> VAD/STT 오인식
        total = (int((t_cur + 1.0) * SR) // 160 + 1) * 160 / SR
        tracks = {r: np.zeros(int(total * SR), dtype=np.int16) for r in ("customer", "agent")}
        ref = []
        for role, start, pcm, text in placed:
            s = int(start * SR)
            tracks[role][s:s + len(pcm)] = pcm
            ref.append({"role": role, "start": round(start, 2),
                        "end": round(start + len(pcm) / SR, 2), "text": text})

        save_ulaw(tracks["customer"], OUT / "customer.wav", tmp)
        agent = tracks["agent"][int(offset * SR):]
        save_ulaw(agent[:len(agent) // 160 * 160], OUT / "agent.wav", tmp)

    (OUT / "dialog_ref.json").write_text(
        json.dumps({"title": d["title"], "duration_sec": round(total, 1), "turns": ref},
                   ensure_ascii=False, indent=2))
    print(f"\n총 대화 길이 {total:.1f}s  ->  통화 유지시간(-d) 권장: {int(total + 2) * 1000} ms")


if __name__ == "__main__":
    main()
