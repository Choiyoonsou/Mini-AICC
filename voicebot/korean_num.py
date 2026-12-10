"""숫자 -> 한국어 읽기 (TTS 입력용). TTS 엔진은 '121000' 을 자릿수 단위로 읽거나 틀리게 읽는 경우가 많아
금액·자릿수는 봇이 직접 한글로 풀어서 넘긴다."""
DIGITS = "영일이삼사오육칠팔구"
SMALL = ["", "십", "백", "천"]
BIG = ["", "만", "억", "조"]


def _four(n: int) -> str:
    out = []
    for i in range(3, -1, -1):
        d = (n // (10 ** i)) % 10
        if d == 0:
            continue
        # 십/백/천 앞의 '일'은 생략 (일백 -> 백). 일의 자리 1 은 '일'
        out.append(("" if (d == 1 and i > 0) else DIGITS[d]) + SMALL[i])
    return "".join(out)


def read_number(n: int) -> str:
    """121000 -> '십이만 천'"""
    if n == 0:
        return "영"
    parts, i = [], 0
    while n > 0:
        chunk = n % 10000
        if chunk:
            word = _four(chunk)
            # '일만' 은 '만' 으로 읽음
            if i == 1 and chunk == 1:
                word = ""
            parts.append(word + BIG[i])
        n //= 10000
        i += 1
    return " ".join(reversed(parts))


def won(n: int) -> str:
    return read_number(n) + " 원"


def read_digits(s: str) -> str:
    """'3456' -> '삼 사 오 육' (카드 끝자리처럼 자릿수 그대로 읽을 때)"""
    return " ".join(DIGITS[int(c)] for c in s if c.isdigit())


if __name__ == "__main__":
    for v in (0, 1, 10, 11, 100, 1000, 10000, 12000, 32000, 89000, 121000, 1000000, 1234567):
        print(v, won(v))
