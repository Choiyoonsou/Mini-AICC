"""VAD 기반 발화 끝점 검출 (streaming endpointing)

  - 20ms 프레임 단위 webrtcvad 판정
  - 연속 유성 3프레임(60ms) -> 발화 시작 (앞 300ms pre-roll 포함)
  - 무음 VAD_END_SILENCE_MS 지속 -> 발화 종료 -> 인식 요청
  - 최대 길이 초과 시 강제 분할 (긴 발화의 지연 상한)
"""
import collections
import time
from dataclasses import dataclass

import numpy as np
import webrtcvad

from . import config, metrics

SR = 16000
FRAME = 320                 # 20ms @16k
FRAME_MS = 20


@dataclass
class Utterance:
    pcm: np.ndarray
    t_start: float          # 스트림 시작 기준 오디오 시간(초)
    t_end: float
    speech_end_wall: float  # 마지막 유성 프레임 수신 시각 (지연 측정 기준)


class Segmenter:
    def __init__(self, on_utterance):
        self.vad = webrtcvad.Vad(config.VAD_MODE)
        self.on_utterance = on_utterance
        self.buf = np.zeros(0, dtype=np.int16)
        self.n_frames = 0                     # 지금까지 처리한 프레임 수 (오디오 시계)
        self.preroll = collections.deque(maxlen=15)   # 300ms
        self.voiced_run = 0
        self.in_speech = False
        self.frames = []
        self.silence_ms = 0
        self.start_frame = 0
        self.last_voiced_wall = 0.0
        self.end_sil = config.VAD_END_SILENCE_MS
        self.max_frames = config.VAD_MAX_UTTERANCE_MS // FRAME_MS
        self.min_frames = config.VAD_MIN_UTTERANCE_MS // FRAME_MS
        self.min_voiced = 10                  # 실제 유성 프레임 200ms 미만이면 잡음(클릭 등)으로 간주
        self.voiced_count = 0

    def feed(self, pcm: np.ndarray):
        self.buf = np.concatenate([self.buf, pcm])
        while len(self.buf) >= FRAME:
            frame, self.buf = self.buf[:FRAME], self.buf[FRAME:]
            self._process(frame)

    def _process(self, frame):
        now = time.time()
        voiced = self.vad.is_speech(frame.tobytes(), SR)
        self.n_frames += 1

        if not self.in_speech:
            self.preroll.append(frame)
            self.voiced_run = self.voiced_run + 1 if voiced else 0
            if self.voiced_run >= 3:
                self.in_speech = True
                self.frames = list(self.preroll)
                self.start_frame = self.n_frames - len(self.frames)
                self.silence_ms = 0
                self.voiced_count = self.voiced_run
                self.last_voiced_wall = now
            return

        self.frames.append(frame)
        if voiced:
            self.voiced_count += 1
            self.silence_ms = 0
            self.last_voiced_wall = now
        else:
            self.silence_ms += FRAME_MS

        if self.silence_ms >= self.end_sil or len(self.frames) >= self.max_frames:
            self._emit()

    def _emit(self):
        frames, self.frames = self.frames, []
        self.in_speech = False
        self.voiced_run = 0
        self.preroll.clear()
        # 끝 무음 제거 (뒤쪽 hangover 는 인식에 불필요)
        trim = max(0, self.silence_ms // FRAME_MS - 10)
        if trim:
            frames = frames[:-trim]
        if len(frames) < self.min_frames or self.voiced_count < self.min_voiced:
            metrics.DROPPED.labels("too_short").inc()
            return
        self.on_utterance(Utterance(
            pcm=np.concatenate(frames),
            t_start=self.start_frame * FRAME_MS / 1000,
            t_end=(self.start_frame + len(frames)) * FRAME_MS / 1000,
            speech_end_wall=self.last_voiced_wall,
        ))

    def flush(self):
        if self.in_speech and self.frames:
            self._emit()
