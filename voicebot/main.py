"""
mini AICC AI 보이스봇 (Agent AICC)

  고객 ─SIP/WebRTC─▶ SBC ─▶ PBX  exten 114: Stasis(voicebot)
                                  └ ARI ─▶ 여기: mixing bridge + ExternalMedia(slin 8k, 양방향 RTP)
     고객 음성(RTP) -> VAD 끝점 -> STT 공용 인식 API(/api/asr, 마스킹본만) -> 의도(오케스트레이터: 시나리오 / AI 에이전트 / 상담원)
        -> 도구 호출(crm-api: 본인확인 / 요금조회(Strangler) / 카드변경(레거시 원장))
        -> 응답 문장 -> TTS(오프라인) -> RTP 로 고객에게 재생 (말 끊기 = barge-in 지원)
     처리 불가 -> ARI continue -> 다이얼플랜 bot-handoff -> 상담원 연결 + 맥락을 CRM Screen Pop 으로

원칙
  - 민감정보(생년월일·카드번호)는 음성이 아니라 DTMF 로 받는다 -> STT/LLM/전사에 남지 않음 (PCI-DSS 관점)
  - 봇이 막히면 고객을 가두지 않는다: 상담원 요청·해지·장애·2회 이해 실패·본인확인 잠금·원장 조회 불가 -> 즉시 연결
  - 봇 장애는 통화 장애가 아니다: 다이얼플랜에서 Stasis 실패 시 상담원으로 직행
"""
import asyncio
import json
import logging
import os
import random
import re
import struct
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
import numpy as np
from aiohttp import web, WSMsgType
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from app.ari import Ari
from app.rtp import parse_rtp
from app.segmenter import Segmenter, Utterance
from app.crm import CrmSink

from .korean_num import read_digits, won
from .nlu import Nlu
from .orchestrator import KB, Orchestrator

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s: %(message)s")
log = logging.getLogger("voicebot")


def env(name, default, cast=str):
    return cast(os.environ.get(name, default))


ARI_NODES = dict(i.split("=", 1) for i in env("ARI_NODES", "pbx1=http://10.10.2.30:8088").split(",") if "=" in i)
ARI_USER = env("ARI_USER", "mediafork")
ARI_PASS = env("ARI_PASS", "mediafork-secret")
ARI_APP = env("ARI_APP", "voicebot")
RTP_PORT = env("BOT_RTP_PORT", 4100, int)
EXTERNAL_HOST = env("EXTERNAL_HOST", "10.10.2.45:4100")
HTTP_PORT = env("HTTP_PORT", 8110, int)
CRM_URL = env("CRM_URL", "http://10.10.2.72:8090").rstrip("/")
CRM_TOKEN = env("CRM_TOKEN", "")
CRM_AUTH = {"Authorization": f"Bearer {CRM_TOKEN}"}
ASR_URL = env("ASR_URL", "http://10.10.2.40:8080/api/asr")
TTS_URL = env("TTS_URL", "http://10.10.2.46:8100").rstrip("/")
LLM_URL = env("LLM_URL", "http://10.10.2.73:11434")
LLM_MODEL = env("NLU_MODEL", "exaone3.5:2.4b")      # 의도 분류 + 안내 답변 (요약용 0.5B 와 별개)
RECORD_DIR = env("RECORD_DIR", "/recordings")
BRAND = env("BOT_BRAND", "윤수텔레콤")              # 가상 통신사 (실제 회사명 사용 안 함)


def josa(word, with_final, without_final):
    """받침 유무로 조사 선택 (윤수텔레콤 -> 을, 미니통신 -> 을, 에스티 -> 를)"""
    c = word[-1]
    has_final = "가" <= c <= "힣" and (ord(c) - 0xAC00) % 28 != 0
    return word + (with_final if has_final else without_final)
SR = 16000
FRAME = 320                                     # 20ms @16k (내부 처리: VAD/STT/TTS 는 16k)
# PBX 와는 slin 8kHz(정적 PT 11). Asterisk 20.6 은 slin16(동적 PT 118)을 보내기는 하지만 받은 것은 조용히 버림
# (실측: 수신 0/100, slin/ulaw 는 100/100) -> 봇 음성이 고객에게 전혀 안 들렸음. 고객 구간이 G.711 8k 라 음질 손실 없음
MEDIA_FORMAT, MEDIA_PT = "slin", 11


def _lowpass(taps=63, cutoff=0.22):             # 16k 기준 3.5kHz
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff * n) * np.hamming(taps)
    return (h / h.sum()).astype(np.float32)


LPF = _lowpass()


def down8k(pcm16k):
    """16k -> 8k (에일리어싱 방지 필터 후 1/2). 짝수 길이 유지"""
    y = np.convolve(pcm16k.astype(np.float32), LPF, mode="same")[::2]
    return np.clip(y, -32768, 32767).astype(np.int16)


class Up16k:
    """8k -> 16k 스트리밍 (프레임 경계에서 끊기지 않게 필터 상태 유지)"""
    def __init__(self):
        self.hist = np.zeros(len(LPF) - 1, dtype=np.float32)

    def __call__(self, pcm8k):
        x = np.zeros(len(pcm8k) * 2, dtype=np.float32)
        x[::2] = pcm8k
        buf = np.concatenate([self.hist, x])
        self.hist = buf[-(len(LPF) - 1):]
        return np.clip(np.convolve(buf, LPF * 2, mode="valid"), -32768, 32767).astype(np.int16)


STATIC = Path(__file__).parent / "static"

# ---------------------------------------------------------------- metrics
BUCKETS = (0.25, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 15)
CALLS = Counter("aicc_bot_calls_total", "봇이 받은 통화")
OUTCOME = Counter("aicc_bot_outcome_total", "봇 처리 결과", ["outcome", "reason"])
RESP = Histogram("aicc_bot_response_seconds", "고객 발화 끝 -> 봇 첫 음성 송출", buckets=BUCKETS)
STAGE = Histogram("aicc_bot_stage_seconds", "단계별 소요", ["stage"], buckets=BUCKETS)
NLU_ENGINE = Counter("aicc_bot_nlu_total", "의도 분류 엔진", ["engine", "intent"])
ROUTE = Counter("aicc_bot_route_total", "오케스트레이터 분기", ["track", "engine"])
GUARD = Counter("aicc_bot_agent_answer_total", "AI 에이전트 답변 (by=LLM 통과 / KB 원문 대체 / NONE)", ["by", "guard"])
BARGE = Counter("aicc_bot_barge_in_total", "고객 말 끊기(재생 중단)")
ACTIVE = Gauge("aicc_bot_active_calls", "봇 진행 중 통화")
TOOL = Counter("aicc_bot_tool_total", "도구 호출", ["tool", "result"])

DEPT_NAME = {"BILLING_ROAMING": "요금·납부팀", "TECH_SUPPORT": "기술·분실지원팀", "RETENTION": "해지방어팀", "VIP_CARE": "VIP 전담"}

PROMPTS = {
    "greet": f"안녕하세요, {BRAND} 고객센터 AI 상담원입니다. 요금 조회, 카드 변경, 이용 안내를 도와드릴 수 있어요. 무엇을 도와드릴까요?",
    "more": "더 도와드릴 일이 있을까요?",
    "retry": "죄송해요, 잘 이해하지 못했어요. 다시 한 번 말씀해 주시겠어요?",
    "birth": "본인 확인을 위해 생년월일 여섯 자리를 휴대폰 버튼으로 눌러 주세요.",
    "card_input": "변경하실 카드 번호 열여섯 자리를 버튼으로 눌러 주세요.",
    "handoff": "상담원에게 연결해 드릴게요. 지금까지 확인한 내용은 상담원에게 전달됩니다. 잠시만 기다려 주세요.",
    "bye": f"{josa(BRAND, '을', '를')} 이용해 주셔서 감사합니다. 좋은 하루 보내세요.",
    "no_input": "말씀이 없으셔서 다시 여쭤볼게요. 무엇을 도와드릴까요?",
    "agent_more": "더 궁금한 점 있으세요?",
    "go_ahead": "네, 말씀해 주세요.",
    "agent_unknown": "그 내용은 제가 정확히 안내드리기 어려워요. 상담원에게 연결해 드릴까요?",
    "filler": "네, 확인해 볼게요.",
}


class Hangup(Exception):
    pass


class Handoff(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- 녹취 (L=고객, R=봇)
class BotRecorder:
    def __init__(self, call_id, started):
        self.started = started
        day = time.strftime("%Y%m%d", time.localtime(started))
        self.dir = Path(RECORD_DIR) / day
        self.base = call_id.replace(".", "_") + "_bot"   # 상담원 구간 녹취(STT)와 파일명 분리
        self.tracks = {"customer": [], "bot": []}

    def write(self, role, pcm):
        self.tracks[role].append((time.time() - self.started, pcm))

    def finalize(self):
        n = int((time.time() - self.started) * SR) + SR
        out = np.zeros((n, 2), dtype=np.int16)
        for ch, role in enumerate(("customer", "bot")):
            pos = 0
            for t, pcm in self.tracks[role]:
                # 고객 트랙은 연속 수신 -> 이어붙임, 봇은 재생 시각 기준 배치
                start = pos if role == "customer" else int(t * SR)
                end = min(n, start + len(pcm))
                out[start:end, ch] = pcm[:end - start]
                pos = end
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / (self.base + ".wav")
        with wave.open(str(path), "wb") as w:
            w.setnchannels(2), w.setsampwidth(2), w.setframerate(SR)
            w.writeframes(out.tobytes())
        return str(path)


# ---------------------------------------------------------------- 통화 세션
@dataclass
class Session:
    app: "BotApp"
    ari: Ari
    node: str
    chan_id: str
    caller: str
    sip_call_id: str
    call_id: str = ""
    started: float = field(default_factory=time.time)
    bridge_id: str = ""
    em_id: str = ""
    src: tuple = None                   # Asterisk ExternalMedia RTP 주소 (수신 출처 = 송신 목적지)
    ssrc: int = field(default_factory=lambda: random.getrandbits(32))
    seq: int = field(default_factory=lambda: random.getrandbits(16))
    ts: int = 0
    utt_q: asyncio.Queue = field(default_factory=asyncio.Queue)
    dtmf_q: asyncio.Queue = field(default_factory=asyncio.Queue)
    playing: bool = False
    interruptible: bool = True
    handed_off: bool = False
    finished: bool = False
    grade: str = ""
    barged: bool = False
    hung: bool = False
    verified: bool = False
    intent: str = None
    turns: int = 0
    done: list = field(default_factory=list)      # 처리 완료 업무
    misses: int = 0
    agent_doc: dict = None                         # AI 에이전트가 마지막으로 안내한 자료 (이어지는 질문용)
    offered: bool = False                          # 상담원 연결을 제안한 상태
    utt_t: float = 0.0                              # 마지막 고객 발화 끝 시각 (응답 지연 기준)
    trace: dict = field(default_factory=dict)
    segmenter: Segmenter = None
    recorder: BotRecorder = None
    up: Up16k = field(default_factory=Up16k)

    def __post_init__(self):
        self.call_id = f"{self.node}-{self.chan_id}"
        self.segmenter = Segmenter(self._on_utt)
        self.recorder = BotRecorder(self.call_id, self.started)

    # ---- 수신 ----
    def feed(self, pcm8k):
        pcm = self.up(pcm8k)
        self.recorder.write("customer", pcm)
        self.segmenter.feed(pcm)
        # barge-in: 봇이 말하는 중 고객 음성이 200ms 이상 이어지면 재생 중단
        if self.playing and self.interruptible and self.segmenter.in_speech and self.segmenter.voiced_count >= 10:
            self.barged = True

    def _on_utt(self, utt: Utterance):
        self.utt_q.put_nowait(utt)

    # ---- 송신 (TTS 재생) ----
    async def play_pcm(self, pcm: np.ndarray, first_cb=None):
        sock = self.app.transport
        pcm = np.pad(pcm, (0, -len(pcm) % FRAME))
        wire = down8k(pcm)
        t_next = time.monotonic()
        for i in range(0, len(pcm), FRAME):
            if self.hung or self.barged:
                return False
            frame = pcm[i:i + FRAME]
            out = wire[i // 2:(i + FRAME) // 2]
            hdr = struct.pack("!BBHII", 0x80, MEDIA_PT, self.seq & 0xFFFF, self.ts & 0xFFFFFFFF, self.ssrc)
            sock.sendto(hdr + out.astype(">i2").tobytes(), self.src)
            if i == 0 and first_cb:
                first_cb()
            self.recorder.write("bot", frame)
            self.seq += 1
            self.ts += FRAME // 2
            t_next += 0.02
            await asyncio.sleep(max(0, t_next - time.monotonic()))
        return True

    async def say(self, text: str, interruptible=True):
        """문장 단위로 합성하며 재생 (첫 문장 합성이 끝나면 바로 재생 시작 -> 체감 지연 감소)"""
        if self.hung:
            raise Hangup()
        self.app.event(self, "bot", text=text)
        self.app.crm.emit("utterance", {"call_id": self.call_id, "role": "bot", "t_start": round(time.time() - self.started, 2),
                                        "t_end": round(time.time() - self.started, 2), "text": text, "pii": "", "latency_ms": 0})
        sentences = [s for s in re.split(r"(?<=[.?!])\s+", text) if s.strip()]
        q: asyncio.Queue = asyncio.Queue()

        async def produce():
            for s in sentences:
                q.put_nowait(await self.app.tts(s))
            q.put_nowait(None)

        prod = asyncio.create_task(produce())
        self.playing, self.barged, self.interruptible = True, False, interruptible
        first = True
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                pcm, synth_ms, cached = item
                cb = None
                if first:
                    self.trace["tts_ms"] = synth_ms
                    self.trace["tts_cached"] = cached

                    def cb():
                        if self.utt_t:
                            dt = time.time() - self.utt_t
                            RESP.observe(dt)
                            self.trace["response_ms"] = int(dt * 1000)
                            self.app.event(self, "trace", **self.trace)
                            self.utt_t = 0
                    first = False
                ok = await self.play_pcm(pcm, cb)
                if not ok:
                    break
        finally:
            self.playing = False
            prod.cancel()
        self.app.event(self, "speak_end", barged=self.barged)   # 화면/시나리오 재생기가 '봇 말 끝남'을 알 수 있게
        if self.barged:
            BARGE.inc()
            self.app.event(self, "barge_in")
        if self.hung:
            raise Hangup()

    # ---- 입력 ----
    async def listen(self, timeout=10.0):
        """고객 발화 1건 -> 마스킹된 텍스트. 무응답이면 None"""
        self.app.event(self, "await_input", mode="speech")
        try:
            utt = await asyncio.wait_for(self.utt_q.get(), timeout)
        except asyncio.TimeoutError:
            if self.hung:
                raise Hangup()
            return None
        if utt is None:
            raise Hangup()
        self.trace = {"turn": self.turns + 1}
        t0 = time.time()
        text = await self.app.asr(utt.pcm)
        self.trace["asr_ms"] = int((time.time() - t0) * 1000)
        STAGE.labels("asr").observe(time.time() - t0)
        self.utt_t = utt.speech_end_wall
        self.turns += 1
        if text:
            self.app.event(self, "customer", text=text)
            self.app.crm.emit("utterance", {"call_id": self.call_id, "role": "customer",
                                            "t_start": round(utt.speech_end_wall - self.started - (utt.t_end - utt.t_start), 2),
                                            "t_end": round(utt.speech_end_wall - self.started, 2), "text": text, "pii": "",
                                            "latency_ms": self.trace["asr_ms"]})
        return text

    async def collect_dtmf(self, n: int, timeout=15.0, label="DTMF"):
        """DTMF n 자리 ('#' 으로 조기 종료). 값은 로그/전사/CRM 에 남기지 않는다"""
        while not self.dtmf_q.empty():
            self.dtmf_q.get_nowait()
        digits = ""
        self.app.event(self, "await_input", mode="dtmf", need=n)
        deadline = time.time() + timeout
        while len(digits) < n:
            try:
                d = await asyncio.wait_for(self.dtmf_q.get(), max(0.1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            if d is None:
                raise Hangup()
            if d == "#":
                break
            digits += d
            self.app.event(self, "dtmf", count=len(digits), need=n)
        while not self.utt_q.empty():                    # DTMF 단계 중 말소리는 버림 (다음 질문의 답으로 오인 방지)
            if self.utt_q.get_nowait() is None:
                raise Hangup()
        self.app.event(self, "customer", text=f"[{label} {len(digits)}자리 입력 - 값 미기록]")
        self.app.crm.emit("utterance", {"call_id": self.call_id, "role": "customer", "t_start": round(time.time() - self.started, 2),
                                        "t_end": round(time.time() - self.started, 2),
                                        "text": f"[{label} {len(digits)}자리 DTMF 입력]", "pii": "DTMF", "latency_ms": 0})
        return digits

    # ---- 대화 흐름 ----
    async def run(self):
        try:
            await self.say(PROMPTS["greet"])
            silent = 0
            while True:
                text = await self.listen()
                if text is None:
                    silent += 1
                    if silent >= 2:
                        await self.say(PROMPTS["bye"], interruptible=False)
                        return await self.finish("RESOLVED" if self.done else "ABANDONED", "no_input")
                    await self.say(PROMPTS["no_input"])
                    continue
                silent = 0
                if not text.strip():
                    continue
                await self.dispatch(text)
                if self.finished:
                    return
        except Handoff as h:
            await self.handoff(h.reason)
        except Hangup:
            await self.finish("RESOLVED" if self.done else "ABANDONED", "customer_hangup")
        except Exception as e:
            log.exception("session error call=%s", self.call_id)
            # 봇 내부 오류도 고객에겐 상담원 연결로 (통화를 끊지 않음)
            await self.handoff(f"bot_error:{type(e).__name__}")

    async def dispatch(self, text):
        """오케스트레이터 판정 -> 시나리오 / AI 에이전트 / 상담원"""
        orch = self.app.orch
        r = orch.quick(text, self.agent_doc)
        yn = self.app.nlu.yes_no(text) if len(text) <= 12 and (r is None or r["followup"]) else None
        offered, self.offered = self.offered, False
        if yn and offered:
            raise Handoff("customer_request")
        if yn:
            return await self.say(PROMPTS["go_ahead"])
        if r is None:
            # 규칙 미스 -> LLM 분류(~1s). 기다리는 동안 무음이면 고객은 끊긴 줄 앎 -> 짧은 필러를 먼저 재생
            self.app.event(self, "nlu_path", engine="LLM")
            task = asyncio.create_task(orch.slow(text))
            await self.say(PROMPTS["filler"])
            r = await task
        NLU_ENGINE.labels(r["engine"], r["intent"]).inc()
        ROUTE.labels(r["track"], r["engine"]).inc()
        STAGE.labels("nlu").observe(r["ms"] / 1000)
        self.trace.update(nlu_ms=r["ms"], nlu_engine=r["engine"], intent=r["intent"])
        self.app.event(self, "intent", intent=r["intent"], engine=r["engine"], ms=r["ms"])
        self.app.event(self, "route", track=r["track"], why=r["why"], engine=r["engine"])
        if r["track"] == "AGENT":
            return await self.agent_answer(text, r["doc"], r["followup"])
        self.agent_doc = None
        await self.handle(r["intent"])

    async def agent_answer(self, text, doc, followup):
        """단순 안내: LLM 이 자료만 근거로 답변. 검증(orchestrator.check_answer)을 통과한 문장만 말한다"""
        self.misses = 0
        self.agent_doc = doc
        task = asyncio.create_task(self.app.orch.answer(text, doc, followup))
        await self.say(PROMPTS["filler"])
        a = await task
        GUARD.labels(a["by"], (a["guard"] or "pass").split(":")[0]).inc()
        STAGE.labels("agent_llm").observe(a["ms"] / 1000)
        self.app.event(self, "agent", by=a["by"], guard=a["guard"], ms=a["ms"], doc=doc["title"])
        if a["text"] is None:
            self.offered = True
            return await self.say(PROMPTS["agent_unknown"])
        self.intent = self.intent or "이용안내"
        item = f"안내({doc['title']})"
        if item not in self.done:
            self.done.append(item)
        await self.say(a["text"] + " " + PROMPTS["agent_more"])

    async def handle(self, intent):
        if intent in ("AGENT", "CANCEL", "OUTAGE", "LOST", "MONEY_OTHER"):
            self.intent = self.intent or {"AGENT": None, "CANCEL": "해지문의", "OUTAGE": "통화품질_장애신고",
                                          "LOST": "분실신고", "MONEY_OTHER": "금전_기타문의"}[intent]
            raise Handoff({"AGENT": "customer_request", "CANCEL": "cancel_retention", "OUTAGE": "outage_report",
                           "LOST": "lost_phone", "MONEY_OTHER": "money_no_scenario"}[intent])
        if intent == "END":
            await self.say(PROMPTS["bye"], interruptible=False)
            return await self.finish("RESOLVED" if self.done else "ABANDONED", "customer_end")
        if intent == "UNKNOWN":
            self.misses += 1
            if self.misses >= 2:
                raise Handoff("nlu_fail_2x")
            return await self.say(PROMPTS["retry"])
        self.misses = 0
        if intent in ("BILL", "ROAMING"):
            self.intent = "요금_청구문의" if intent == "BILL" else "해외로밍_요금문의"
            await self.verify()
            cust = await self.app.tool_inquire(self)
            base, roam, total = int(cust["BASE"]), int(cust["ROAMING"]), int(cust["TOTAL"])
            if intent == "BILL":
                msg = f"이번 달 청구 금액은 {won(total)}입니다. 기본료 {won(base)}"
                msg += f", 해외 로밍 {won(roam)}이 포함되어 있어요." if roam else "이에요."
            else:
                msg = (f"이번 달 해외 데이터 로밍 요금은 {won(roam)}입니다." if roam
                       else "이번 달에는 해외 로밍 요금이 없어요.")
            self.done.append(f"{'요금조회' if intent == 'BILL' else '로밍요금조회'}(" +
                             (f"청구 {total:,}원" if intent == "BILL" else f"로밍 {roam:,}원") + " 안내)")
            await self.say(msg + " " + PROMPTS["more"])
            return
        if intent == "CARD_CHANGE":
            self.intent = "자동이체_카드변경"
            await self.verify()
            for attempt in range(2):
                await self.say(PROMPTS["card_input"], interruptible=False)
                card = await self.collect_dtmf(16, timeout=30, label="카드번호")
                if len(card) == 16:
                    break
                if attempt == 0:
                    await self.say(f"{len(card)}자리만 입력되었어요.", interruptible=False)
            else:
                raise Handoff("card_input_fail")
            await self.say(f"끝자리 {read_digits(card[-4:])} 카드로 변경할까요? 맞으면 1번, 아니면 2번을 눌러 주세요.", interruptible=False)
            yn = await self.collect_dtmf(1, timeout=15, label="확인")
            if yn != "1":
                await self.say("변경을 취소했어요. " + PROMPTS["more"])
                return
            ok = await self.app.tool_card(self, card)
            card = None                                       # 메모리에서도 즉시 폐기
            if not ok:
                raise Handoff("card_update_failed")
            self.done.append("자동이체 카드변경 완료(레거시 원장 반영)")
            await self.say("자동이체 카드 변경이 완료되었어요. " + PROMPTS["more"])

    async def verify(self):
        if self.verified:
            return
        for _ in range(3):
            await self.say(PROMPTS["birth"], interruptible=False)
            birth = await self.collect_dtmf(6, timeout=20, label="생년월일")
            if len(birth) < 6:
                await self.say("입력이 완료되지 않았어요.", interruptible=False)
                continue
            r = await self.app.tool_verify(self, birth)
            birth = None
            if r.get("ok"):
                self.verified = True
                await self.say("본인 확인되었습니다.", interruptible=False)
                return
            if r.get("locked"):
                raise Handoff("verify_locked")
            await self.say(f"정보가 일치하지 않아요. {r.get('remaining', 0)}번 더 시도할 수 있어요.", interruptible=False)
        raise Handoff("verify_failed")

    # ---- 종료 / 연결 ----
    def department(self, reason):
        """이관 사유·의도 -> 부서(스킬 그룹). VIP 고객의 일반 연결 요청은 VIP 전담으로"""
        if reason == "cancel_retention":
            return "RETENTION"
        if reason in ("outage_report", "lost_phone"):
            return "TECH_SUPPORT"
        if self.grade == "VIP" and reason == "customer_request":
            return "VIP_CARE"
        return "BILLING_ROAMING"

    async def handoff(self, reason):
        if self.finished:
            return
        skill = self.department(reason)
        agent = await self.app.tool_acd(self, skill)
        agent_id = agent.get("AGENT_ID", "agent1")
        dept = DEPT_NAME.get(skill, skill)
        note = (f"[AI봇 이관 → {dept}] 사유={reason} / 의도={self.intent or '-'} / 본인확인={'완료' if self.verified else '미완료'} / "
                f"봇 처리={','.join(self.done) or '없음'} / 대화 {self.turns}턴. 고객에게 같은 내용을 다시 묻지 마세요.")
        self.app.event(self, "handoff", reason=reason, note=note, skill=skill, dept=dept,
                       agent=agent_id, agent_name=agent.get("AGENT_NAME", ""), matched=agent.get("SKILL_GROUP") == skill)
        self.app.crm.emit("bot-result", {"call_id": self.call_id, "outcome": "HANDOFF", "reason": reason,
                                         "intent": self.intent, "verified": self.verified, "turns": self.turns, "note": note,
                                         "agent_id": agent_id, "skill": skill,
                                         # 이관 호도 봇 기록을 요약으로: 0.5B 가 '해지 문의'를 '처리: 해지' 로 오요약 (실측)
                                         "summary": f"[AI봇 이관 → {dept}] 의도 {self.intent or '-'} / 본인확인 {'완료' if self.verified else '미완료'} / "
                                                    f"봇 처리: {', '.join(self.done) or '없음'}"})
        try:
            # PBX 다이얼플랜(bot-handoff)이 이 상담원에게 연결. '__' = 상담원 채널까지 상속
            await self.ari.post(f"/channels/{self.chan_id}/variable", variable="__AGENT_ID", value=agent_id)
            await self.ari.post(f"/channels/{self.chan_id}/variable", variable="__DEPT", value=skill)
            # 모의 상담원 대사: 담당 부서가 배정됐을 때만 부서 대사, 대체 배정이면 공통 대사
            script = ("general" if agent.get("SKILL_GROUP") != skill else "lost" if reason == "lost_phone" else
                      {"BILLING_ROAMING": "billing", "TECH_SUPPORT": "outage", "RETENTION": "retention", "VIP_CARE": "vip"}.get(skill, "general"))
            await self.ari.post(f"/channels/{self.chan_id}/variable", variable="__SCRIPT", value=script)
        except Exception as e:
            log.warning("set agent var failed: %s", e)
        try:
            await self.say(PROMPTS["handoff"], interruptible=False)      # 이미 끊겼으면 Hangup
        except Hangup:
            # finished 를 먼저 세우면 finish() 가 건너뛰어져 CRM 에 ACTIVE 로 영구 잔존 (실측) -> 이관 확정 후에만 세운다
            return await self.finish("ABANDONED", "hangup_during_handoff")
        except Exception as e:                                             # TTS 장애: 안내 없이라도 연결
            log.warning("handoff prompt failed call=%s: %s", self.call_id, e)
        self.finished = True
        OUTCOME.labels("HANDOFF", reason).inc()
        await self.cleanup_media()
        self.handed_off = True
        try:
            await self.ari.post(f"/channels/{self.chan_id}/continue", context="bot-handoff", extension="s", priority=1)
        except Exception as e:
            log.warning("continue failed call=%s: %s", self.call_id, e)
        rec = self.save_recording()
        if rec:
            # 이관 호는 봇 쪽 call-end 가 없음 -> 봇 구간 녹취를 따로 암호화 요청 (평문 잔존 방지)
            self.app.crm.emit("recording-encrypt", {"call_id": self.call_id, "recording": rec})

    async def finish(self, outcome, reason):
        if self.finished:
            return
        self.finished = True
        OUTCOME.labels(outcome, reason).inc()
        self.app.event(self, "end", outcome=outcome, reason=reason)
        rec = self.save_recording()
        # 봇이 끝까지 처리한 호: 요약은 봇의 처리 기록 그대로 (LLM 이 대화를 재해석할 필요 없음 - 0.5B 오요약 실측)
        summary = (f"[AI봇 {'자동해결' if outcome == 'RESOLVED' else '미완료'}] 본인확인 {'완료' if self.verified else '미완료'} / "
                   f"처리: {', '.join(self.done) or '없음'} / 종료사유 {reason}")
        self.app.crm.emit("bot-result", {"call_id": self.call_id, "outcome": outcome, "reason": reason,
                                         "intent": self.intent, "verified": self.verified, "turns": self.turns, "note": "",
                                         "summary": summary})
        self.app.crm.emit("call-end", {"call_id": self.call_id, "duration_sec": round(time.time() - self.started, 1),
                                       "recording": rec})
        await self.cleanup_media()
        if not self.hung:
            await self.ari.delete(f"/channels/{self.chan_id}")

    def save_recording(self):
        if getattr(self, "_rec", None):
            return self._rec
        try:
            self._rec = self.recorder.finalize()
        except Exception as e:
            log.warning("recording failed: %s", e)
            self._rec = ""
        return self._rec

    async def cleanup_media(self):
        self.app.sessions_by_src.pop(self.src, None)
        for path in (f"/channels/{self.em_id}" if self.em_id else None, f"/bridges/{self.bridge_id}" if self.bridge_id else None):
            if path:
                try:
                    await self.ari.delete(path)
                except Exception:
                    pass


# ---------------------------------------------------------------- 앱
class BotApp(asyncio.DatagramProtocol):
    def __init__(self):
        self.aris = {n: Ari(n, url, ARI_USER, ARI_PASS, ARI_APP, self.on_ari_event) for n, url in ARI_NODES.items()}
        self.pbx_ip = {n: url.split("//")[1].split(":")[0] for n, url in ARI_NODES.items()}
        self.sessions = {}               # chan_id -> Session
        self.sessions_by_src = {}        # (ip, port) -> Session
        self.transport = None
        self.ws_clients = set()
        self.history = []                # 최근 이벤트 (새로 연 화면용)
        self.nlu = Nlu(LLM_URL, LLM_MODEL)
        self.orch = Orchestrator(self.nlu)
        self.crm = CrmSink(CRM_URL, CRM_TOKEN)
        self.http = None
        self.tts_cache = {}

    # ---- RTP ----
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        s = self.sessions_by_src.get(addr)
        if s is None:
            return
        p = parse_rtp(data)
        if p is None or len(p[3]) < 160:
            # telephone-event(RFC 4733, 4바이트) 등 비음성 페이로드: 음성으로 디코딩하면 잡음 + 송신 PT 오염
            return
        s.feed(np.frombuffer(p[3], dtype=">i2").astype(np.int16))

    # ---- 외부 호출 ----
    async def asr(self, pcm: np.ndarray) -> str:
        async with self.http.post(ASR_URL, data=pcm.astype("<i2").tobytes(),
                                  timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                raise RuntimeError(f"asr {r.status}")
            return (await r.json()).get("text", "")

    async def tts(self, text: str):
        """-> (pcm16k, synth_ms, cached). 고정 안내문은 캐시 (첫 음성까지 시간 단축)"""
        if text in self.tts_cache:
            return self.tts_cache[text], 0, True
        t0 = time.time()
        async with self.http.post(f"{TTS_URL}/tts", json={"text": text},
                                  timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200:
                raise RuntimeError(f"tts {r.status}")
            pcm = np.frombuffer(await r.read(), dtype="<i2").astype(np.int16)
        ms = int((time.time() - t0) * 1000)
        STAGE.labels("tts").observe(ms / 1000)
        if len(self.tts_cache) < 200 and not re.search(r"원|끝자리", text):   # 금액·카드 문장은 캐시 안 함
            self.tts_cache[text] = pcm
        return pcm, ms, False

    async def _tool(self, s: Session, name, method, url, **kw):
        t0 = time.time()
        try:
            async with self.http.request(method, url, timeout=aiohttp.ClientTimeout(total=5), headers=CRM_AUTH, **kw) as r:
                body = await r.json(content_type=None)
                ok = r.status < 300
        except Exception as e:
            body, ok = {"error": str(e)}, False
        ms = int((time.time() - t0) * 1000)
        STAGE.labels("tool").observe(ms / 1000)
        TOOL.labels(name, "ok" if ok else "error").inc()
        s.trace.setdefault("tool_ms", 0)
        s.trace["tool_ms"] += ms
        self.event(s, "tool", tool=name, ok=ok, ms=ms)
        return ok, body

    async def tool_verify(self, s, birth):
        ok, body = await self._tool(s, "verify", "POST", f"{CRM_URL}/api/crm/customer/{s.caller}/verify",
                                    json={"birth": birth, "callId": s.call_id})
        return body if ok else {"ok": False}

    async def tool_inquire(self, s):
        ok, body = await self._tool(s, "inquire", "GET", f"{CRM_URL}/api/crm/customer/{s.caller}",
                                    params={"callId": s.call_id})
        cust = (body or {}).get("customer") if ok else None
        if cust:
            s.grade = cust.get("GRADE", "")
        # Day 5 연계: 원장(레거시) 장애로 대체 데이터(검증 전)면 금액을 말하지 않는다 -> 상담원
        if not cust or body.get("fallback"):
            raise Handoff("ledger_unavailable")
        return cust

    async def lookup(self, s):
        """통화 시작 시 고객 등급 조회 (말하지 않음, 라우팅용 - VIP 전담 연결 판단)"""
        try:
            async with self.http.get(f"{CRM_URL}/api/crm/customer/{s.caller}", params={"callId": s.call_id}, headers=CRM_AUTH,
                                     timeout=aiohttp.ClientTimeout(total=3)) as r:
                s.grade = ((await r.json()).get("customer") or {}).get("GRADE", "")
            self.event(s, "lookup", grade=s.grade)
        except Exception:
            pass

    async def tool_acd(self, s, skill):
        """CTI ACD: 스킬 그룹 우선, 없으면 대기 중인 다른 상담원 (CRM 의 기존 배정 로직 재사용)"""
        ok, body = await self._tool(s, "acd_assign", "POST", f"{CRM_URL}/api/cti/acd/assign", params={"skill": skill})
        if ok and body.get("assigned"):
            return body["agent"]
        return {"AGENT_ID": "agent1", "AGENT_NAME": "(대기 상담원 없음)", "SKILL_GROUP": ""}

    async def tool_card(self, s, card):
        ok, body = await self._tool(s, "card_update", "POST", f"{CRM_URL}/api/crm/customer/{s.caller}/card",
                                    json={"cardNumber": card, "callId": s.call_id})
        return ok and bool((body or {}).get("ok"))

    # ---- ARI ----
    async def on_ari_event(self, node, ev):
        t = ev.get("type")
        ch = ev.get("channel") or {}
        cid = ch.get("id")
        if t == "StasisStart":
            args = ev.get("args") or []
            if args and args[0] == "em":
                return                                    # 우리가 만든 ExternalMedia 채널
            asyncio.create_task(self.start_session(node, ch, args))
        elif t == "ChannelDtmfReceived" and cid in self.sessions:
            self.sessions[cid].dtmf_q.put_nowait(ev.get("digit"))
        elif t in ("StasisEnd", "ChannelHangupRequest", "ChannelDestroyed") and cid in self.sessions:
            s = self.sessions.pop(cid)
            ACTIVE.set(len(self.sessions))
            if t == "StasisEnd" and s.handed_off:
                return                                    # 상담원 연결(continue)로 Stasis 를 떠난 정상 경로
            s.hung = True                                 # 고객 끊음 -> 대기 중인 listen/DTMF 를 깨워 정리
            s.utt_q.put_nowait(None)
            s.dtmf_q.put_nowait(None)

    async def start_session(self, node, ch, args):
        ari = self.aris[node]
        caller = (args[0] if args else "") or (ch.get("caller") or {}).get("number", "")
        s = Session(self, ari, node, ch["id"], caller, args[1] if len(args) > 1 else "")
        self.sessions[s.chan_id] = s
        CALLS.inc()
        ACTIVE.set(len(self.sessions))
        try:
            br = await ari.post("/bridges", type="mixing", name=f"bot-{s.call_id}")
            s.bridge_id = br["id"]
            em = await ari.post("/channels/externalMedia", app=ARI_APP, external_host=EXTERNAL_HOST,
                                format=MEDIA_FORMAT, encapsulation="rtp", transport="udp",
                                connection_type="client", data="em")
            s.em_id = em["id"]
            port = (em.get("channelvars") or {}).get("UNICASTRTP_LOCAL_PORT")
            if not port:
                port = (await ari.get(f"/channels/{s.em_id}/variable", variable="UNICASTRTP_LOCAL_PORT"))["value"]
            s.src = (self.pbx_ip[node], int(port))
            self.sessions_by_src[s.src] = s
            for attempt in range(10):
                try:
                    await ari.post(f"/bridges/{s.bridge_id}/addChannel", channel=f"{s.chan_id},{s.em_id}")
                    break
                except Exception as e:
                    if "not in Stasis" not in str(e) or attempt == 9:
                        raise
                    await asyncio.sleep(0.05)
        except Exception as e:
            log.error("media setup failed call=%s: %s -> 상담원 직행", s.call_id, e)
            OUTCOME.labels("HANDOFF", "media_setup_failed").inc()
            await s.cleanup_media()
            s.handed_off = True
            await ari.post(f"/channels/{s.chan_id}/continue", context="bot-handoff", extension="s", priority=1)
            return
        log.info("BOT call=%s caller=%s rtp=%s:%s", s.call_id, caller, *s.src)
        asyncio.create_task(self.lookup(s))
        self.crm.emit("call-start", {"call_id": s.call_id, "sip_call_id": s.sip_call_id, "caller": caller,
                                     "pbx_node": node, "agent_id": "voicebot", "channel": "BOT", "started": s.started})
        self.event(s, "start", caller=caller, sip=s.sip_call_id)
        await s.run()
        ACTIVE.set(len(self.sessions))

    # ---- 화면 ----
    def event(self, s: Session, kind, **kw):
        msg = {"type": kind, "call_id": s.call_id, "t": round(time.time() - s.started, 2), **kw}
        if kind in ("trace",):
            STAGE.labels("response").observe(kw.get("response_ms", 0) / 1000)
        self.history.append(msg)
        self.history = self.history[-300:]
        data = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.ws_clients):
            asyncio.create_task(ws.send_str(data))

    async def handle_ws(self, req):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        self.ws_clients.add(ws)
        for m in self.history[-100:]:
            await ws.send_str(json.dumps(m, ensure_ascii=False))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self.ws_clients.discard(ws)
        return ws

    async def handle_health(self, _):
        ari = {n: a.connected for n, a in self.aris.items()}
        return web.json_response({"ari_connected": ari, "active": len(self.sessions),
                                  "tts_cache": len(self.tts_cache)}, status=200 if any(ari.values()) else 503)

    async def handle_metrics(self, _):
        return web.Response(body=generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    async def llm_warm(self):
        """LLM 콜드 스타트 방지: 기동 시 + 10분마다 분류 1건 (모델이 메모리에서 내려가면 첫 호출 5초+ - 실측)"""
        while True:
            # 분류·답변을 '동시에' 보내 LLM 캐시 슬롯을 하나씩 차지하게 한다 (OLLAMA_NUM_PARALLEL=2).
            # 순서대로 보내면 한 슬롯을 번갈아 덮어써 분류가 8초+ 로 늘어남 (실측)
            for _ in range(4):                    # 콜드 로딩은 타임아웃을 넘길 수 있음 -> 성공할 때까지
                r, a = await asyncio.gather(self.nlu.classify("오늘 날씨 어때요"), self.orch.answer("유심 교체 어떻게 해요", KB[0]))
                if r["engine"] == "LLM" and not (a["guard"] or "").startswith("llm_error"):
                    break
            log.info("LLM warm: classify %s %dms, answer %s %dms", r["engine"], r["ms"], a["by"], a["ms"])
            await asyncio.sleep(600)

    async def prewarm(self):
        """고정 안내문 미리 합성 -> 인사말/재질문/본인확인 안내는 대기 없이 바로 재생"""
        for _ in range(60):
            try:
                for k, text in PROMPTS.items():
                    for sent in [x for x in re.split(r"(?<=[.?!])\s+", text) if x.strip()]:
                        await self.tts(sent)
                for extra in ("본인 확인되었습니다.", "입력이 완료되지 않았어요.", "더 도와드릴 일이 있을까요?"):
                    await self.tts(extra)
                log.info("TTS prewarm done: %d phrases", len(self.tts_cache))
                return
            except Exception as e:
                log.info("TTS not ready (%s), retry", e)
                await asyncio.sleep(5)

    async def run(self):
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", RTP_PORT))
        self.http = aiohttp.ClientSession()
        app = web.Application()
        app.add_routes([
            web.get("/", lambda r: web.FileResponse(STATIC / "index.html")),
            web.get("/ws", self.handle_ws),
            web.get("/healthz", self.handle_health),
            web.get("/metrics", self.handle_metrics),
            web.static("/static", STATIC),
        ])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", HTTP_PORT).start()
        log.info("voicebot HTTP :%d RTP :%d", HTTP_PORT, RTP_PORT)
        asyncio.create_task(self.crm.run())
        for a in self.aris.values():
            await a.start()
        asyncio.create_task(self.prewarm())
        asyncio.create_task(self.llm_warm())
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(BotApp().run())
