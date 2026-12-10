"""오프라인 한국어 TTS 서버 (VITS ONNX, CPU)

POST /tts {"text": "...", "speed": 1.0} -> PCM 16bit LE mono 16kHz (전화망 광대역 slin16 과 같은 포맷)
  헤더 X-Synth-Ms(합성 시간), X-Audio-Ms(음성 길이) -> RTF 관측
GET /metrics -> 합성 시간 히스토그램
"""
import asyncio
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import onnxruntime as ort
from aiohttp import web
from piper_phonemize import phonemize_espeak

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s tts: %(message)s")
log = logging.getLogger("tts")

MODEL_DIR = os.environ.get("MODEL_DIR", "/srv/model")
THREADS = int(os.environ.get("TTS_THREADS", "2"))
SPEED = float(os.environ.get("TTS_SPEED", "1.0"))     # length_scale 의 역수 (1.1 = 10% 빠르게)
SRC_SR, OUT_SR = 22050, 16000

TOK = {}
for line in open(f"{MODEL_DIR}/tokens.txt", encoding="utf-8"):
    line = line.rstrip("\n")
    if line:
        sym, idx = line.rsplit(" ", 1)
        TOK[sym if sym else " "] = int(idx)
so = ort.SessionOptions()
so.intra_op_num_threads = THREADS
SESS = ort.InferenceSession(f"{MODEL_DIR}/ko_KO-kss_low.onnx", so, providers=["CPUExecutionProvider"])
pool = ThreadPoolExecutor(max_workers=2)
stats = {"count": 0, "synth_ms_sum": 0, "audio_ms_sum": 0}


def to_ids(text: str):
    # piper 규약: ^ _ p1 _ p2 _ ... $  (음소 사이 blank(0)), 단어 경계는 공백 토큰
    ids = [TOK["^"], 0]
    for sent in phonemize_espeak(text, "ko"):
        for p in sent:
            if p in TOK:
                ids += [TOK[p], 0]
    ids.append(TOK["$"])
    return ids


def synth(text: str, speed: float) -> np.ndarray:
    ids = to_ids(text)
    audio = SESS.run(None, {
        "input": np.array([ids], dtype=np.int64),
        "input_lengths": np.array([len(ids)], dtype=np.int64),
        "scales": np.array([0.667, 1.0 / speed, 0.8], dtype=np.float32),   # noise, length, noise_w
    })[0].squeeze()
    n = int(len(audio) * OUT_SR / SRC_SR)
    audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
    peak = float(np.max(np.abs(audio))) or 1.0
    return (audio / peak * 0.7 * 32767).astype("<i2")


async def handle_tts(req):
    body = await req.json()
    text = (body.get("text") or "").strip()
    if not text or len(text) > 300:
        return web.json_response({"error": "text required (<=300 chars)"}, status=400)
    t0 = time.time()
    pcm = await asyncio.get_running_loop().run_in_executor(pool, synth, text, float(body.get("speed", SPEED)))
    ms = int((time.time() - t0) * 1000)
    audio_ms = int(len(pcm) / OUT_SR * 1000)
    stats["count"] += 1
    stats["synth_ms_sum"] += ms
    stats["audio_ms_sum"] += audio_ms
    log.info("synth %4dms audio %5dms rtf=%.3f '%s'", ms, audio_ms, ms / max(audio_ms, 1), text[:30])
    return web.Response(body=pcm.tobytes(), content_type="application/octet-stream",
                        headers={"X-Synth-Ms": str(ms), "X-Audio-Ms": str(audio_ms)})


async def handle_health(_):
    return web.json_response({"ok": True, "engine": "vits-kss-onnx", "threads": THREADS})


async def handle_metrics(_):
    return web.Response(text=(
        f"aicc_tts_requests_total {stats['count']}\n"
        f"aicc_tts_synth_ms_sum {stats['synth_ms_sum']}\n"
        f"aicc_tts_audio_ms_sum {stats['audio_ms_sum']}\n"), content_type="text/plain")


if __name__ == "__main__":
    synth("준비", SPEED)
    log.info("ready (vits-kss onnx, threads=%d)", THREADS)
    app = web.Application()
    app.add_routes([web.post("/tts", handle_tts), web.get("/healthz", handle_health), web.get("/metrics", handle_metrics)])
    web.run_app(app, port=8100, access_log=None)
