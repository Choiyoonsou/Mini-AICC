#!/usr/bin/env python3
"""부서별 상담원 음성 생성 (개발 시 1회, gTTS 사용 = 인터넷 필요)
   입력 sipp/audio/agent_lines.json: lines = 문장 | 침묵(초, 고객이 말할 시간)
   출력 sipp/audio/agent-<부서>.wav (G.711 u-law 8kHz = SIPp 가 그대로 RTP 로 송출)

   docker run --rm -v $PWD:/w -w /w python:3.11-slim sh -c \
     'apt-get update -qq; apt-get install -y -qq sox libsox-fmt-mp3; pip install -q gTTS; python scripts/gen_agent_audio.py'
"""
import json
import subprocess
import tempfile
from pathlib import Path

from gtts import gTTS

D = Path("sipp/audio")


def sox(*a):
    subprocess.run(["sox", *map(str, a)], check=True)


for key, v in json.loads((D / "agent_lines.json").read_text(encoding="utf-8")).items():
    with tempfile.TemporaryDirectory() as t:
        parts = []
        for i, x in enumerate(v["lines"]):
            p = f"{t}/{i}.wav"
            if isinstance(x, str):
                gTTS(x, lang="ko").save(f"{t}/{i}.mp3")
                # 상담원마다 음높이를 달리해 구분, 앞뒤 무음 제거(고객 차례 감지에 쓰임)
                sox(f"{t}/{i}.mp3", "-r", 8000, "-c", 1, "-b", 16, p, "pitch", v["pitch"], "tempo", "1.08", "norm", "-3")
            else:
                sox("-n", "-r", 8000, "-c", 1, "-b", 16, p, "trim", 0, x)
            parts.append(p)
        sox(*parts, "-e", "mu-law", "-b", 8, D / f"agent-{key}.wav")
    print(key, "ok")
