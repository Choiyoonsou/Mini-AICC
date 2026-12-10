"""STT 결과 개인정보 마스킹 (3중 방어)

STT 는 숫자를 불안정하게 받아쓴다.
  예) "오육칠팔 이에요"  -> "5678-2예요" ('이에요' 의 '이' 를 숫자 2 로 인식)
      "일이삼사 오육칠팔" -> "1위 23-4 ..." (숫자 일부가 글자로 섞임)
그래서 형식(정규식)만으로는 일부 자리가 새어 나간다. 다음 3단계로 막는다.

  1) 패턴  : 전화/카드/주민번호 등 형식이 맞으면 형식에 맞게 부분 마스킹
  2) 밀도  : 한 발화에 숫자(아라비아+한글숫자)가 7자리 이상이면 발화 내 모든 숫자 마스킹
  3) 문맥  : 직전 상담원 발화가 번호/카드/계좌/생년월일 등을 요청했으면
             고객의 다음 발화의 숫자는 개수와 무관하게 모두 마스킹

마스킹은 화면 표시/저장 전에 적용하고, 원문은 기본적으로 저장하지 않는다 (config.STORE_RAW_TEXT).
"""
import re

from . import metrics

KDIGIT = "공영일이삼사오육륙칠팔구"
_SEP = r"[\s,.\-]*"

PATTERNS = [
    ("rrn", re.compile(r"\d{6}\s*-\s*[1-4]\d{6}")),
    ("card", re.compile(r"\d{4}" + (r"[\s\-]?\d{4}" * 3))),
    ("phone", re.compile(r"01[016789][\s\-]?\d{3,4}[\s\-]?\d{4}")),
    ("number", re.compile(r"\d(?:[\s\-]?\d){8,}")),
    ("number_kr", re.compile(f"[{KDIGIT}](?:{_SEP}[{KDIGIT}]){{6,}}")),
]

# 상담원이 개인정보를 요청하는 표현 -> 다음 고객 발화는 민감 구간
SENSITIVE_ASK = re.compile(r"번호|카드|계좌|생년월일|주민|비밀번호|인증")

DENSITY_DIGITS = 7
_ARABIC = re.compile(r"\d")
# 한글 숫자는 2개 이상 연속(구분자 허용)일 때만 숫자로 본다 (단어 속 '이','일' 오탐 방지)
_KR_RUN = re.compile(f"[{KDIGIT}](?:{_SEP}[{KDIGIT}])+")


def _keep_edges(s: str, head: int, tail: int) -> str:
    digits = [i for i, c in enumerate(s) if c.isdigit()]
    hide = set(digits[head:len(digits) - tail])
    return "".join("*" if i in hide else c for i, c in enumerate(s))


def _mask(kind: str, s: str) -> str:
    if kind == "phone":
        return _keep_edges(s, 3, 4)
    if kind == "card":
        return _keep_edges(s, 4, 4)
    if kind == "number_kr":
        return "[번호]"
    return _ARABIC.sub("*", s)


def _digit_count(text: str) -> int:
    return len(_ARABIC.findall(text)) + sum(
        len(re.sub(r"[^" + KDIGIT + "]", "", m.group(0))) for m in _KR_RUN.finditer(text))


def _mask_all_digits(text: str) -> str:
    text = _KR_RUN.sub("[번호]", text)
    return _ARABIC.sub("*", text)


def is_sensitive_ask(agent_text: str) -> bool:
    return bool(SENSITIVE_ASK.search(agent_text))


def mask(text: str, sensitive_context: bool = False):
    found = []
    # 판정은 원문 기준 (1단계 마스킹 후엔 숫자가 * 로 바뀌어 개수가 줄어듦)
    dense = _digit_count(text) >= DENSITY_DIGITS
    ctx = sensitive_context and _digit_count(text) > 0

    # 1) 패턴
    for kind, pat in PATTERNS:
        def repl(m, kind=kind):
            found.append(kind)
            return _mask(kind, m.group(0))
        text = pat.sub(repl, text)

    # 2) 밀도 / 3) 문맥 : 남은 숫자 전부 제거
    if dense or ctx:
        masked = _mask_all_digits(text)
        if masked != text:
            found.append("density" if dense else "context")
            text = masked

    for k in found:
        metrics.PII.labels(k).inc()
    return text, found
