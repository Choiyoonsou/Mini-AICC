"""
mini AICC 실시간 STT 서버

  Asterisk (dialplan CURL) --POST /api/fork-->  여기
     -> ARI: 고객/상담원 채널 각각 Snoop(spy=in) + ExternalMedia(slin16) + mixing bridge
     -> RTP(UDP 4000) 수신 -> VAD 끝점검출 -> Whisper -> PII 마스킹
     -> WebSocket(/ws) 으로 상담원 화면에 실시간 전송, 통화 종료 시 녹취/전사 저장

원칙: 이 서버의 장애가 통화(PBX)에 영향을 주면 안 된다.
  - fork 요청은 즉시 응답(202)하고 실제 포크는 비동기로 수행
  - 포크 실패 시 메트릭만 남기고 통화는 그대로 진행
"""
import asyncio
import json
from urllib.parse import urlparse
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from aiohttp import web, WSMsgType
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import config, metrics, pii
from .crm import sink as crm
from .ari import Ari
from .asr import Asr
from .recorder import Recorder
from .rtp import RtpReceiver
from .segmenter import Segmenter, Utterance

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s: %(message)s")
for noisy in ("httpx", "huggingface_hub", "faster_whisper"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("stt")

STATIC = Path(__file__).parent / "static"


@dataclass
class Call:
    id: str                 # "<pbx_node>-<Asterisk UNIQUEID>" (PBX 간 UNIQUEID 충돌 방지)
    pbx_node: str
    sip_call_id: str
    caller: str
    started: float
    streams: dict = field(default_factory=dict)
    transcript: list = field(default_factory=list)
    pending: set = field(default_factory=set)
    recorder: Recorder = None
    ended: float = None
    finalized: bool = False

    def summary(self):
        return {"call_id": self.id, "pbx_node": self.pbx_node,
                "sip_call_id": self.sip_call_id, "caller": self.caller,
                "started": self.started, "ended": self.ended,
                "transcript": self.transcript}


class Stream:
    def __init__(self, app, call: Call, role: str, ari: Ari):
        self.app, self.call, self.role, self.ari = app, call, role, ari
        self.snoop_id = self.em_id = self.bridge_id = None
        self.src = None             # (PBX IP, RTP 송신 포트)
        self.last_seq = None
        self.lost = 0
        self.started_wall = time.time()
        self.offset = self.started_wall - call.started     # 통화 시작 기준
        self.stopped = False
        self.seg = Segmenter(self._on_utterance)

    def feed(self, pcm):
        self.call.recorder.write(self.role, pcm)
        self.seg.feed(pcm)

    def _on_utterance(self, utt: Utterance):
        task = asyncio.create_task(self.app.process_utterance(self, utt))
        task.utt_role, task.utt_start = self.role, self.offset + utt.t_start
        self.call.pending.add(task)
        task.add_done_callback(self.call.pending.discard)


class SttApp:
    def __init__(self):
        self.asr = Asr()
        self.bot_asr = Asr(config.BOT_WHISPER_MODEL, workers=1, threads=config.BOT_WHISPER_THREADS, name="bot") \
            if config.BOT_WHISPER_MODEL else self.asr
        self.rtp = RtpReceiver()
        # PBX 노드별 ARI 클라이언트 (Active-Active PBX: 채널이 있는 PBX 에 snoop 해야 함)
        self.aris = {node: Ari(node, url, config.ARI_USER, config.ARI_PASS, config.ARI_APP,
                               self.on_ari_event)
                     for node, url in config.ARI_NODES.items()}
        self.pbx_ip = {node: urlparse(url).hostname for node, url in config.ARI_NODES.items()}
        self.calls: dict[str, Call] = {}
        self.by_snoop: dict[tuple, Stream] = {}     # (node, snoop channel id) -> Stream
        self.clients: set[web.WebSocketResponse] = set()

    # ---------------------------------------------------------------- fork
    async def handle_fork(self, req: web.Request):
        f = await req.post()
        # 응답은 Asterisk 다이얼플랜(CURL)이 파싱하기 쉬운 plain text: "OK ..." / "ERR ..."
        node = f.get("pbx_node") or next(iter(self.aris))
        ari = self.aris.get(node)
        if ari is None:
            metrics.FORK_FAIL.labels("unknown_pbx").inc()
            return web.Response(text=f"ERR unknown_pbx {node}", status=400)
        if not (self.asr.ready and ari.connected):
            log.warning("FORK rejected not_ready node=%s asr=%s ari=%s", node, self.asr.ready, ari.connected)
            metrics.FORK_FAIL.labels("not_ready").inc()
            return web.Response(text="ERR not_ready", status=503)
        raw_id = f.get("call_id")
        call_id = f"{node}-{raw_id}"
        if not raw_id or call_id in self.calls:
            metrics.FORK_FAIL.labels("bad_call_id").inc()
            log.warning("FORK rejected bad_call_id call=%s (dup=%s)", call_id, call_id in self.calls)
            return web.Response(text="ERR bad_call_id", status=400)

        call = Call(id=call_id, pbx_node=node, sip_call_id=f.get("sip_call_id", ""),
                    caller=f.get("caller", ""), started=float(f.get("started") or time.time()))
        call.recorder = Recorder(call_id, call.started)
        self.calls[call_id] = call
        self._trim_history()
        metrics.CALLS.labels(node).inc()
        log.info("FORK call=%s sip=%s caller=%s", call_id, call.sip_call_id, call.caller)

        for role, key in (("customer", "customer_chan"), ("agent", "agent_chan")):
            if f.get(key):
                asyncio.create_task(self.start_fork(call, role, f[key], ari))
        await self.broadcast({"type": "call_start", "call": call.summary()})
        crm.emit("call-start", {"call_id": call_id, "sip_call_id": call.sip_call_id,
                                "caller": call.caller, "pbx_node": node, "agent_id": f.get("agent_id") or "agent1",
                                "started": call.started})
        return web.Response(text=f"OK {call_id}", status=202)

    async def start_fork(self, call: Call, role: str, chan_id: str, ari: Ari):
        st = Stream(self, call, role, ari)
        call.streams[role] = st
        call.recorder.start(role, st.offset)
        stage = "snoop"
        try:
            snoop = await ari.post(f"/channels/{chan_id}/snoop", spy="in", app=config.ARI_APP,
                                        appArgs=f"snoop,{call.id},{role}")
            st.snoop_id = snoop["id"]
            self.by_snoop[(ari.node, st.snoop_id)] = st

            stage = "external_media"
            em = await ari.post("/channels/externalMedia", app=config.ARI_APP,
                                     external_host=config.EXTERNAL_HOST, format="slin16",
                                     encapsulation="rtp", transport="udp",
                                     connection_type="client", data=f"em,{call.id},{role}")
            st.em_id = em["id"]
            port = (em.get("channelvars") or {}).get("UNICASTRTP_LOCAL_PORT")
            if not port:
                port = (await ari.get(f"/channels/{st.em_id}/variable",
                                      variable="UNICASTRTP_LOCAL_PORT"))["value"]
            st.src = (self.pbx_ip[ari.node], int(port))
            self.rtp.register(st.src, st)

            stage = "bridge"
            br = await ari.post("/bridges", type="mixing", name=f"fork-{call.id}-{role}")
            st.bridge_id = br["id"]
            # ARI 경합: snoop/externalMedia 채널이 StasisStart 전이면 422 "Channel not in Stasis application".
            # (부하 중 1건 실측: 고객 측 전사·녹취 전체 유실) -> 짧게 재시도
            for attempt in range(10):
                try:
                    await ari.post(f"/bridges/{st.bridge_id}/addChannel",
                                   channel=f"{st.snoop_id},{st.em_id}")
                    break
                except Exception as e:
                    if "not in Stasis" not in str(e) or attempt == 9:
                        raise
                    metrics.FORK_RETRY.inc()
                    await asyncio.sleep(0.05)
            metrics.ACTIVE_STREAMS.inc()
            log.info("  %s fork up: pbx=%s chan=%s snoop=%s rtp_src=%s:%s",
                     role, ari.node, chan_id, st.snoop_id, *st.src)
        except Exception as e:
            metrics.FORK_FAIL.labels(stage).inc()
            log.error("  %s fork failed at %s: call=%s %s", role, stage, call.id, e)
            await self.stop_stream(st, counted=False)

    async def stop_stream(self, st: Stream, counted=True):
        if st.stopped:
            return
        st.stopped = True
        if st.src:
            self.rtp.unregister(st.src)
        st.seg.flush()
        self.by_snoop.pop((st.ari.node, st.snoop_id), None)
        for path in ([f"/channels/{st.em_id}"] if st.em_id else []) + \
                    ([f"/bridges/{st.bridge_id}"] if st.bridge_id else []):
            try:
                await st.ari.delete(path)
            except Exception as e:
                log.warning("cleanup %s: %s", path, e)
        if counted and st.bridge_id:
            metrics.ACTIVE_STREAMS.dec()
        log.info("  %s fork down: call=%s lost_rtp=%d", st.role, st.call.id, st.lost)
        if all(s.stopped for s in st.call.streams.values()):
            asyncio.create_task(self.finalize_call(st.call))

    async def finalize_call(self, call: Call):
        if call.finalized:
            return
        call.finalized = True
        if call.pending:
            await asyncio.gather(*list(call.pending), return_exceptions=True)
        call.ended = time.time()
        meta = {
            "call_id": call.id, "pbx_node": call.pbx_node,
            "sip_call_id": call.sip_call_id, "caller": call.caller,
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(call.started)),
            "duration_sec": round(call.ended - call.started, 1),
            "transcript": call.transcript,
        }
        meta = await asyncio.get_running_loop().run_in_executor(None, call.recorder.finalize, meta)
        log.info("CALL END call=%s utterances=%d recording=%s",
                 call.id, len(call.transcript), meta["recording"])
        await self.broadcast({"type": "call_end", "call_id": call.id, "ended": call.ended,
                              "recording": meta["recording"]})
        crm.emit("call-end", {"call_id": call.id, "duration_sec": meta["duration_sec"],
                              "recording": meta["recording"]})

    def _trim_history(self, keep=50):
        done = sorted((c for c in self.calls.values() if c.finalized), key=lambda c: c.started)
        for c in done[:-keep]:
            self.calls.pop(c.id, None)

    # ---------------------------------------------------------------- ARI events
    async def on_ari_event(self, node: str, ev: dict):
        t = ev.get("type")
        if t in ("StasisEnd", "ChannelDestroyed"):
            st = self.by_snoop.get((node, ev.get("channel", {}).get("id")))
            if st:
                await self.stop_stream(st)

    # ---------------------------------------------------------------- ASR
    async def process_utterance(self, st: Stream, utt: Utterance):
        metrics.QUEUE.inc()
        try:
            text, proc = await self.asr.transcribe(utt.pcm)
        finally:
            metrics.QUEUE.dec()
        latency = time.time() - utt.speech_end_wall
        if not text:
            metrics.DROPPED.labels("empty").inc()
            return
        sensitive = False
        if st.role == "customer":
            sensitive = await self._sensitive_context(st.call, st.offset + utt.t_start)
        masked, found = pii.mask(text, sensitive_context=sensitive)
        metrics.UTTERANCES.labels(st.role).inc()
        metrics.LATENCY.observe(latency)
        entry = {
            "role": st.role,
            "t_start": round(st.offset + utt.t_start, 2),
            "t_end": round(st.offset + utt.t_end, 2),
            "text": masked,
            "pii": found,
            "latency_ms": int(latency * 1000),
            "asr_ms": int(proc * 1000),
        }
        if config.STORE_RAW_TEXT:
            entry["raw"] = text
        st.call.transcript.append(entry)
        st.call.transcript.sort(key=lambda e: e["t_start"])
        log.info("  [%s %6.2fs] %-8s %s  (latency %dms, asr %dms%s)", st.call.id, entry["t_start"],
                 st.role, masked, entry["latency_ms"], entry["asr_ms"],
                 f", PII={found}" if found else "")
        await self.broadcast({"type": "utterance", "call_id": st.call.id, **entry})
        crm.emit("utterance", {"call_id": st.call.id, "role": st.role, "t_start": entry["t_start"],
                               "t_end": entry["t_end"], "text": masked, "pii": ",".join(found),
                               "latency_ms": entry["latency_ms"]})   # 마스킹본만 전송 (원문은 STT 밖으로 안 나감)

    async def _sensitive_context(self, call: Call, t_start: float) -> bool:
        """이 고객 발화 직전의 상담원 발화가 개인정보 요청이었는지"""
        me = asyncio.current_task()
        earlier = [t for t in call.pending if t is not me and getattr(t, "utt_role", "") == "agent"
                   and t.utt_start < t_start]
        if earlier:   # 상담원 질문이 아직 인식 중이면 잠시 대기 (부하 시 순서 역전 대비)
            await asyncio.wait(earlier, timeout=3)
        prev = [e for e in call.transcript if e["role"] == "agent" and e["t_start"] < t_start]
        return bool(prev) and pii.is_sensitive_ask(prev[-1]["text"])

    # ---------------------------------------------------------------- web
    async def broadcast(self, msg: dict):
        data = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.clients):
            try:
                await ws.send_str(data)
            except Exception:
                self.clients.discard(ws)

    async def handle_ws(self, req):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        self.clients.add(ws)
        calls = sorted(self.calls.values(), key=lambda c: c.started)[-20:]
        await ws.send_str(json.dumps({"type": "snapshot", "calls": [c.summary() for c in calls]},
                                     ensure_ascii=False))
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
        self.clients.discard(ws)
        return ws

    async def handle_asr(self, req: web.Request):
        """공용 인식 API (보이스봇 등 다른 서비스용). 본문 = PCM 16bit LE mono 16kHz.
        같은 Whisper 모델·워커 풀을 공유 -> 모델을 서비스마다 따로 띄우지 않음(메모리).
        원문은 이 서버 밖으로 내보내지 않는다는 원칙 유지: 마스킹본 + PII 태그만 반환."""
        asr = self.bot_asr if req.query.get("profile", "bot") == "bot" else self.asr
        if not asr.ready:
            return web.json_response({"error": "asr not ready"}, status=503)
        body = await req.read()
        if len(body) < 3200 or len(body) > 16000 * 2 * 30:          # 0.1s ~ 30s
            return web.json_response({"error": "bad audio length"}, status=400)
        pcm = np.frombuffer(body, dtype="<i2").astype(np.int16)
        metrics.QUEUE.inc()
        try:
            text, proc = await asr.transcribe(pcm)
        finally:
            metrics.QUEUE.dec()
        masked, found = pii.mask(text) if text else ("", [])
        return web.json_response({"text": masked, "pii": found, "asr_ms": int(proc * 1000),
                                  "audio_ms": int(len(pcm) / 16), "model": asr.model_name})

    async def handle_health(self, _):
        ari = {n: a.connected for n, a in self.aris.items()}
        ok = self.asr.ready and any(ari.values())      # PBX 1대라도 연결되어 있으면 서비스 가능
        return web.json_response({"asr_ready": self.asr.ready, "ari_connected": ari,
                                  "active_streams": sum(1 for c in self.calls.values()
                                                        for s in c.streams.values() if not s.stopped)},
                                 status=200 if ok else 503)

    async def handle_calls(self, _):
        return web.json_response([c.summary() for c in self.calls.values()])

    async def handle_metrics(self, _):
        return web.Response(body=generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    async def handle_index(self, _):
        return web.FileResponse(STATIC / "index.html")

    # ---------------------------------------------------------------- 이벤트 루프 감시
    async def watch_loop_lag(self, interval=0.25):
        """루프가 막히면 PBX 의 fork 요청(CURL 2s 타임아웃)이 실패한다 -> 지연을 수치로 남긴다"""
        loop = asyncio.get_running_loop()
        window, mx = time.time(), 0.0
        while True:
            t = loop.time()
            await asyncio.sleep(interval)
            lag = max(0.0, loop.time() - t - interval)
            metrics.LOOP_LAG.observe(lag)
            mx = max(mx, lag)
            if lag > 0.5:
                log.warning("EVENT LOOP LAG %.2fs (fork/ws 응답 지연)", lag)
            if time.time() - window > 60:
                metrics.LOOP_LAG_MAX.set(mx)
                window, mx = time.time(), 0.0
            elif lag > metrics.LOOP_LAG_MAX._value.get():
                metrics.LOOP_LAG_MAX.set(lag)

    # ---------------------------------------------------------------- main
    async def run(self):
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self.rtp,
                                            local_addr=(config.RTP_BIND, config.RTP_PORT))
        log.info("RTP listening on %s:%d", config.RTP_BIND, config.RTP_PORT)

        app = web.Application()
        app.add_routes([
            web.get("/", self.handle_index),
            web.get("/ws", self.handle_ws),
            web.post("/api/fork", self.handle_fork),
            web.post("/api/asr", self.handle_asr),
            web.get("/api/calls", self.handle_calls),
            web.get("/healthz", self.handle_health),
            web.get("/metrics", self.handle_metrics),
        ])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", config.HTTP_PORT).start()
        log.info("HTTP on :%d", config.HTTP_PORT)

        asyncio.create_task(crm.run())
        asyncio.create_task(self.watch_loop_lag())
        for ari in self.aris.values():
            await ari.start()
        await self.asr.load()
        if self.bot_asr is not self.asr:
            await self.bot_asr.load()
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(SttApp().run())
