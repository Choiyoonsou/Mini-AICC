"""의도 분류: 규칙 우선, 규칙이 못 잡은 발화만 LLM (로컬 소형 모델, CPU)

왜 이렇게 나누나
  - 응답 지연: 규칙 ~0ms vs LLM ~1.2s(p50). 자주 오는 문의(요금/카드/상담원)는 규칙으로 즉시 처리
  - 안전: 상담원 연결·해지처럼 놓치면 안 되는 의도는 규칙이 먼저 확정 (LLM 오분류로 고객을 봇에 가두지 않음)
  - LLM 은 '표현이 다양한 나머지'만: "이번에 돈이 왜 이렇게 많이 빠졌어요" -> BILL
  - LLM 결과도 허용된 라벨 집합으로 검증. 벗어나면 UNKNOWN (자유 생성 결과를 그대로 믿지 않음 - Day 5 교훈)
"""
import json
import logging
import os
import re
import time

import aiohttp

log = logging.getLogger("voicebot.nlu")

INTENTS = {
    "AGENT": "상담원 연결 요청",
    "CANCEL": "해지/해약 문의",
    "OUTAGE": "통화 품질/장애 신고",
    "LOST": "휴대폰 분실/도난",
    "CARD_CHANGE": "자동이체 카드/결제수단 변경",
    "ROAMING": "해외 로밍 요금 문의",
    "BILL": "이번 달 요금/청구 금액 문의",
    "MONEY_OTHER": "시나리오 없는 금전 업무",
    "END": "더 문의 없음/종료",
    "UNKNOWN": "알 수 없음",
}

# 순서가 우선순위: 상담원/해지/장애(사람이 받아야 하는 것)를 먼저 본다
RULES = [
    ("AGENT", r"상담원|상담사|사람이랑|사람하고|사람 연결|직원|연결해 ?(주|줘|달)"),
    ("CANCEL", r"해지|해약|탈퇴|번호이동|번호 이동"),
    ("OUTAGE", r"안 ?터|끊겨|끊기|먹통|통화 ?품질|장애|안 ?들려|잡음"),
    ("LOST", r"잃어버|분실|도난|도둑"),
    # 금전·계약이지만 봇 시나리오가 없는 것 -> LLM 에 맡기지 않고 상담원
    ("MONEY_OTHER", r"환불|소액 ?결제|위약금|할부|미납|연체|요금제|보상|명의"),
    ("CARD_CHANGE", r"(?<!심)(?<!심 )카드|자동 ?이체|결제 ?수단|출금 ?계좌"),
    ("ROAMING", r"(로밍|해외).*(요금|얼마|비용|금액|청구|나왔)|(요금|얼마|비용|금액|청구).*(로밍|해외)"),
    ("BILL", r"요금|청구|얼마|납부|금액|빠져나|빠졌|나왔"),
    ("END", r"^(아니요|아니오|아뇨|없어요|없습니다|됐어요|됐습니다|괜찮아요|끝|그만)|수고하세요|감사합니다|고맙습니다"),
]
YES = re.compile(r"^(네|예|응|맞아|맞습니다|맞아요|그래요|좋아요|해 ?주세요)")
NO = re.compile(r"^(아니|아뇨|틀려|다시)")

# 라벨 정의 + 라벨당 예시 1개. 평가(규칙이 못 잡는 표현 12건): 0.5B 3/12 (없는 라벨 "CANCLE" 생성까지),
# 1.5B 12/12 (p50 3.1s, ollama CPU 2개 제한) -> 분류는 1.5B, 지연은 '확인해 볼게요' 필러로 체감 감소
PROMPT = """통신사 고객센터 의도 분류. 고객 발화에 맞는 라벨 하나를 JSON 으로만 답하라.
라벨:
- BILL: 이번 달 요금, 청구서, 고지서 금액 문의
- ROAMING: 해외/외국에서 쓴 데이터·통화 요금
- CARD_CHANGE: 자동이체 카드나 계좌 등 결제수단 변경
- AGENT: 사람(상담원)과 직접 통화 요청
- CANCEL: 해지, 다른 통신사로 이동
- OUTAGE: 통화·인터넷이 안 되거나 끊김
- LOST: 휴대폰 분실, 도난
- UNKNOWN: 통신 업무와 무관

예시:
발화: 요금이 왜 이렇게 많아요 -> {"intent":"BILL"}
발화: 미국에서 데이터 쓴 거 얼마예요 -> {"intent":"ROAMING"}
발화: 결제 계좌 바꿀래요 -> {"intent":"CARD_CHANGE"}
발화: 담당자 바꿔 주세요 -> {"intent":"AGENT"}
발화: 이제 그만 쓰려고요 -> {"intent":"CANCEL"}
발화: 문자가 안 가요 -> {"intent":"OUTAGE"}
발화: 핸드폰을 놓고 내렸어요 -> {"intent":"LOST"}
발화: 점심 뭐 먹지 -> {"intent":"UNKNOWN"}

발화: %s ->"""


class Nlu:
    def __init__(self, llm_url: str, model: str, timeout_s: float = 8.0):
        self.llm_url = llm_url.rstrip("/") if llm_url else ""
        self.model = model
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)

    @staticmethod
    def rule(text: str):
        t = text.strip()
        for intent, pat in RULES:
            if re.search(pat, t):
                return intent
        return None

    @staticmethod
    def yes_no(text: str):
        t = text.strip()
        if YES.search(t):
            return True
        if NO.search(t):
            return False
        return None

    async def classify(self, text: str) -> dict:
        """-> {"intent", "engine": RULE|LLM|NONE, "ms"}"""
        t0 = time.time()
        intent = self.rule(text)
        if intent:
            return {"intent": intent, "engine": "RULE", "ms": int((time.time() - t0) * 1000)}
        if not self.llm_url:
            return {"intent": "UNKNOWN", "engine": "NONE", "ms": 0}
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as s:
                async with s.post(f"{self.llm_url}/api/generate", json={
                    "model": self.model, "prompt": PROMPT % text, "format": "json", "stream": False,
                    "keep_alive": "30m",
                    "options": {"temperature": 0, "num_predict": 16, "num_ctx": 1024,
                                "num_thread": int(os.environ.get("LLM_THREADS", "4"))},
                }) as r:
                    body = await r.json()
            intent = json.loads(body.get("response", "{}")).get("intent", "UNKNOWN")
            if intent not in INTENTS:
                log.info("LLM label out of set: %r -> UNKNOWN", intent)
                intent = "UNKNOWN"
            return {"intent": intent, "engine": "LLM", "ms": int((time.time() - t0) * 1000)}
        except Exception as e:  # LLM 장애가 대화를 멈추면 안 됨 -> UNKNOWN 으로 재질문/상담원 연결 경로
            log.warning("LLM classify failed: %s", e)
            return {"intent": "UNKNOWN", "engine": "LLM_ERR", "ms": int((time.time() - t0) * 1000)}
