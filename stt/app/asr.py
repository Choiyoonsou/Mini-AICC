"""faster-whisper 래퍼 (CPU, int8). 인식은 스레드풀에서 수행해 이벤트 루프를 막지 않음."""
import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from faster_whisper import WhisperModel

from . import config, metrics

log = logging.getLogger("asr")

# Whisper 가 무음/잡음에서 자주 만들어내는 환각 문구 (방송 자막 학습 영향)
HALLUCINATIONS = (
    "시청해주셔서 감사합니다", "시청해 주셔서 감사합니다", "구독과 좋아요",
    "MBC 뉴스", "KBS 뉴스", "다음 영상에서 만나요", "자막 제공",
)


class Asr:
    def __init__(self, model=None, workers=None, threads=None, name="assist"):
        # name: assist = 상담 전사(정확도 우선, small) / bot = 보이스봇 대화(응답 속도 우선, base)
        self.name = name
        self.model_name = model or config.WHISPER_MODEL
        self.workers = workers or config.ASR_WORKERS
        self.threads = threads or config.WHISPER_THREADS
        self.model = None
        self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix=f"asr-{name}")
        self.ready = False

    async def load(self):
        t = time.time()
        log.info("loading whisper[%s] model=%s compute=%s workers=%d threads=%d", self.name,
                 self.model_name, config.WHISPER_COMPUTE, self.workers, self.threads)
        self.model = await asyncio.get_running_loop().run_in_executor(
            None, lambda: WhisperModel(
                self.model_name, device="cpu", compute_type=config.WHISPER_COMPUTE,
                cpu_threads=self.threads, num_workers=self.workers,
                download_root=config.MODEL_DIR))
        # 워밍업 (첫 추론 지연 제거)
        await self.transcribe(np.zeros(16000, dtype=np.int16))
        self.ready = True
        log.info("whisper[%s] ready in %.1fs", self.name, time.time() - t)

    def _run(self, pcm: np.ndarray):
        audio = pcm.astype(np.float32) / 32768.0
        segments, _ = self.model.transcribe(
            audio, language="ko", beam_size=config.BOT_ASR_BEAM if self.name == "bot" else config.ASR_BEAM, temperature=0.0,
            vad_filter=False, condition_on_previous_text=False, without_timestamps=True,
            initial_prompt=config.ASR_PROMPT or None)
        texts = []
        for s in segments:
            if s.no_speech_prob > 0.6 and s.avg_logprob < -1.0:
                continue
            if s.compression_ratio > 2.4:        # 같은 토큰 반복 = 환각 (Whisper 표준 휴리스틱)
                log.info("dropped repetitive segment (cr=%.1f): %s", s.compression_ratio, s.text[:40])
                continue
            texts.append(s.text.strip())
        return " ".join(texts).strip()

    async def transcribe(self, pcm: np.ndarray):
        t0 = time.time()
        text = await asyncio.get_running_loop().run_in_executor(self.pool, self._run, pcm)
        proc = time.time() - t0
        dur = len(pcm) / 16000
        if self.ready and self.name == "assist":
            metrics.ASR_PROC.observe(proc)
            metrics.RTF.observe(proc / max(dur, 0.01))
        if any(h in text for h in HALLUCINATIONS):
            metrics.DROPPED.labels("hallucination").inc()
            log.info("dropped hallucination: %s", text)
            return "", proc
        return text, proc
