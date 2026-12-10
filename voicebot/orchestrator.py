"""오케스트레이터: 고객 발화를 '업무 위험도'로 나눠 세 갈래로 보낸다

  SCENARIO  금전·본인정보 (요금/로밍요금/카드변경)  -> 고정 시나리오. LLM 은 답변·실행에 개입하지 않음
  AGENT     단순 안내 (유심/영업시간/로밍 신청법 등)  -> LLM 이 안내 자료(kb.json)만 근거로 답변
  HUMAN     해지/장애/분실/상담원, 그리고 '금전인데 시나리오가 없는 것'(환불·요금제 변경 등) -> 상담원

안전 장치
  입구: 금전 단어가 있으면 무조건 AGENT 로 가지 않는다 (LLM 판단보다 앞선 규칙)
  출구: LLM 답변에 금액·자료에 없는 숫자·'처리했다'류 약속·한자가 있으면 버리고 자료 원문을 읽는다
"""
import json
import logging
import os
import re
import time
from pathlib import Path

import aiohttp

from .nlu import Nlu

log = logging.getLogger("voicebot.orch")

KB = json.loads((Path(__file__).parent / "kb.json").read_text(encoding="utf-8"))
SCENARIO = {"BILL", "ROAMING", "CARD_CHANGE"}
HUMAN = {"AGENT", "CANCEL", "OUTAGE", "LOST", "MONEY_OTHER"}

MONEY = re.compile(r"요금|청구|얼마|납부|결제|환불|이체|계좌|금액|비용|가격|할인|위약금|할부|미납|연체|보상|"
                   r"빠져나|출금|통장|돈|(?<!심)(?<!심 )카드|\d\s*원|만\s?원|천\s?원")
# 답변에서 막을 것: 금액, 실행을 약속·완료하는 표현
PROMISE = re.compile(r"(?:환불|변경|해지|신청|처리|등록|접수|개통|결제|할인)(?:을|를)?\s*(?:해\s?드렸|해\s?드리겠|해\s?드릴게|했습니다|되었습니다|완료)")
UNIT = re.compile(r"([가-힣\d]+)\s*(시|분|일|개월|주일|년|장|회|번|퍼센트|기가|메가|세|살)(?=$|[\s,.에까부이간정])")
HANJA = re.compile(r"[一-鿿぀-ヿ]")

SYSTEM = ("너는 안내문을 읽고 질문에 짧게 답하는 전화 상담원이다. 안내문에서 질문과 관련된 부분만 골라 "
          "'-요'로 끝나는 한두 문장으로 답한다. 안내문에 답이 없으면 '모름'이라고만 답한다.")
USER = "안내문: %s\n질문: %s"
# 소형 모델은 지시문만으로는 형식을 벗어남(실측: '저는 상담원이 아닙니다') -> 예시로 고정
_DOC = "우산은 안내 데스크에서 빌릴 수 있어요. 일요일에는 빌려 드리지 않아요."
SHOTS = [(USER % (_DOC, "우산 어떻게 빌려요"), "우산은 안내 데스크에서 빌리실 수 있어요."),
         (USER % (_DOC, "식당은 몇 층이에요"), "모름"),
         (USER % (_DOC, "일요일에도 빌려줘요"), "일요일에는 빌려 드리지 않아요.")]
LLM_THREADS = int(os.environ.get("LLM_THREADS", "4"))   # 컨테이너 cpus 와 같게. 더 크면 쿼터에 걸려 스레드끼리 대기 (4 tok/s -> 21 tok/s 실측)


def _ns(t):
    return re.sub(r"\s+", "", t)


def _bigrams(t):
    t = re.sub(r"[^가-힣a-z0-9]", "", t.lower())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def find_doc(text):
    """안내 자료 검색: 키워드. (자료 11건 규모라 임베딩 검색 없이 충분, 결과가 설명 가능함)"""
    t = _ns(text.lower())
    hits = [(max(len(k) for k in d["keys"] if _ns(k) in t), d) for d in KB if any(_ns(k) in t for k in d["keys"])]
    return max(hits, key=lambda x: x[0])[1] if hits else None


def check_answer(answer, doc, question):
    """-> 거부 사유 문자열 | None(통과)"""
    if not 6 <= len(answer) <= 160:
        return "length"
    if HANJA.search(answer):
        return "foreign_text"
    if MONEY.search(answer):
        return "money"
    if PROMISE.search(answer):
        return "promise"
    src = _ns(doc["text"] + doc["title"])
    if re.search(r"\d", answer):
        return "number"                       # 자료는 숫자를 한글로 적어 둠 -> 아라비아 숫자는 전부 생성물
    for m in UNIT.finditer(answer):
        if _ns(m.group(0)) not in src:
            return "ungrounded_number"
    a = _bigrams(answer)
    if len(a & (_bigrams(doc["text"] + doc["title"]) | _bigrams(question))) / max(len(a), 1) < 0.5:
        return "ungrounded"
    return None


class Orchestrator:
    def __init__(self, nlu: Nlu, timeout_s=12.0):
        self.nlu = nlu
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)

    @staticmethod
    def _out(track, intent, engine, why, doc=None, ms=0, followup=False):
        return {"track": track, "intent": intent, "engine": engine, "why": why, "doc": doc, "ms": ms, "followup": followup}

    def quick(self, text, last_doc=None):
        """규칙만으로 즉시 결정. LLM 이 필요하면 None"""
        intent = self.nlu.rule(text)
        money = bool(MONEY.search(text))
        doc = None if money else find_doc(text)
        if intent in HUMAN:
            return self._out("HUMAN", intent, "RULE", "금전 업무인데 시나리오 없음" if intent == "MONEY_OTHER" else "사람이 받아야 하는 업무")
        if intent in SCENARIO:
            return self._out("SCENARIO", intent, "RULE", "금전·본인정보 업무")
        if doc:                               # END 보다 먼저: "아니요, 유심도 궁금해요" 를 종료로 보면 안 됨
            return self._out("AGENT", "INFO", "RULE", f"단순 안내 · 자료 '{doc['title']}'", doc)
        if intent == "END":
            return self._out("END", "END", "RULE", "종료")
        if last_doc and not money:
            return self._out("AGENT", "INFO", "RULE", f"이어지는 질문 · 자료 '{last_doc['title']}'", last_doc, followup=True)
        return None

    async def slow(self, text):
        r = await self.nlu.classify(text)
        intent, eng, ms = r["intent"], r["engine"], r["ms"]
        if intent in SCENARIO:
            return self._out("SCENARIO", intent, eng, "금전·본인정보 업무", ms=ms)
        if intent in HUMAN:
            return self._out("HUMAN", intent, eng, "사람이 받아야 하는 업무", ms=ms)
        if MONEY.search(text):                # 금전 같은데 확신이 없다 -> LLM 에 맡기지 않는다
            return self._out("HUMAN", "MONEY_OTHER", eng, "금전 단어 있음 + 의도 불확실", ms=ms)
        return self._out("UNKNOWN", "UNKNOWN", eng, "이해하지 못함", ms=ms)

    async def answer(self, question, doc, followup=False):
        """-> {"text": 답변|None(자료에 없음), "by": LLM|KB|NONE, "guard": 사유|None, "ms"}"""
        t0 = time.time()
        msgs = [{"role": "system", "content": SYSTEM}]
        for u, v in SHOTS:
            msgs += [{"role": "user", "content": u}, {"role": "assistant", "content": v}]
        msgs.append({"role": "user", "content": USER % (doc["text"], question)})
        raw, guard = "", None
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as s:
                async with s.post(f"{self.nlu.llm_url}/api/chat", json={
                    "model": self.nlu.model, "messages": msgs, "stream": False, "keep_alive": "30m",
                    "options": {"temperature": 0, "num_predict": 60, "num_ctx": 1024, "num_thread": LLM_THREADS, "stop": ["\n"]},
                }) as r:
                    if r.status != 200:
                        raise RuntimeError(f"llm {r.status}")
                    raw = ((await r.json()).get("message") or {}).get("content", "").strip().strip('"')
            # 소형 모델이 자주 틀리는 '네/아니요' 판정은 떼고 사실만 말한다 ("아니요, 토요일에는 다섯 시까지 운영해요" 실측)
            raw = re.sub(r"^(네|예|아니요|아니오)[,. ]+", "", raw)
            # 길이 제한에서 잘린 꼬리 문장은 버린다
            if raw and raw[-1] not in ".?!요다" and re.search(r"[.?!]", raw):
                raw = re.match(r".*[.?!]", raw, re.S).group(0)
            unknown = "모름" in raw or "모르겠" in raw
            guard = "no_answer" if unknown else check_answer(raw, doc, question)
        except Exception as e:
            log.warning("agent LLM failed: %s", e)
            guard = f"llm_error:{type(e).__name__}"
        ms = int((time.time() - t0) * 1000)
        if guard is None:
            return {"text": raw, "by": "LLM", "guard": None, "ms": ms}
        log.info("agent guard=%s raw=%r", guard, raw)
        if followup:                          # 자료와 무관한 질문일 수 있음 -> 원문을 읽지 않고 상담원 연결을 제안
            return {"text": None, "by": "NONE", "guard": guard, "ms": ms}
        # 자료는 맞는데 답변이 검증에 걸림 -> 사람이 검수한 원문을 그대로 읽는다
        lead = "제가 안내드릴 수 있는 내용은 이렇습니다. " if guard in ("no_answer", "ungrounded", "ungrounded_number") else ""
        return {"text": lead + doc["text"], "by": "KB", "guard": guard, "ms": ms}
