"""통화 녹취: 화자별 스트림을 받아 종료 시 스테레오(L=고객, R=상담원) WAV 로 저장"""
import json
import time
import wave
from pathlib import Path

import numpy as np

from . import config

SR = 16000


class Recorder:
    def __init__(self, call_id: str, started: float):
        day = time.strftime("%Y%m%d", time.localtime(started))
        self.dir = Path(config.RECORD_DIR) / day
        self.dir.mkdir(parents=True, exist_ok=True)
        # call_id(Asterisk UNIQUEID)는 '1796566176.11' 형태 -> '.' 이 확장자로 오인되지 않게 치환
        self.base = self.dir / call_id.replace(".", "_")
        self.chunks = {"customer": [], "agent": []}
        self.offset = {}          # 화자별 녹음 시작 시각(통화 시작 기준 초)

    def start(self, role: str, t_offset: float):
        self.offset[role] = t_offset

    def write(self, role: str, pcm: np.ndarray):
        self.chunks[role].append(pcm)

    def finalize(self, meta: dict):
        tracks = {}
        for role in ("customer", "agent"):
            pcm = np.concatenate(self.chunks[role]) if self.chunks[role] else np.zeros(0, np.int16)
            pad = int(self.offset.get(role, 0) * SR)
            tracks[role] = np.concatenate([np.zeros(pad, np.int16), pcm])
        n = max(len(t) for t in tracks.values())
        stereo = np.zeros((n, 2), dtype=np.int16)
        stereo[:len(tracks["customer"]), 0] = tracks["customer"]
        stereo[:len(tracks["agent"]), 1] = tracks["agent"]

        wav_path = self.base.parent / (self.base.name + ".wav")
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(stereo.tobytes())
        meta = dict(meta, recording=str(wav_path), recording_sec=round(n / SR, 1))
        (self.base.parent / (self.base.name + ".json")).write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        self.chunks = {"customer": [], "agent": []}
        return meta
