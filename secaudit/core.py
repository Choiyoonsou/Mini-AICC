"""점검 공통 요소: 규칙 등록, 소스 읽기(주석 제거), 판정, 구간별 점수

판정 4종
  VULN     취약. 근거(파일:줄)를 반드시 함께 낸다
  OK       방어 코드가 있음을 확인
  UNKNOWN  점검 대상 파일/코드를 못 찾음. '못 찾음'을 '안전'으로 보고하지 않기 위해 분리
  SKIP     실행 환경이 없어 건너뜀 (실측 점검에서 서비스가 꺼져 있을 때)
"""
import re
from pathlib import Path

VULN, OK, UNKNOWN, SKIP = "VULN", "OK", "UNKNOWN", "SKIP"
WEIGHT = {"critical": 10, "high": 6, "medium": 3, "low": 1}
SEV_KO = {"critical": "치명", "high": "높음", "medium": "중간", "low": "낮음"}

# 통화가 지나가는 순서
ZONES = [
    ("sbc", "SBC (통화 입구)"),
    ("pbx", "PBX / IVR"),
    ("stt", "STT / 상담원 화면"),
    ("bot", "AI 보이스봇 / LLM"),
    ("crm", "CTI / CRM API"),
    ("legacy", "C 레거시 원장"),
    ("ops", "콘솔 / 컨테이너 / 모니터링"),
    ("deploy", "K8s / CI 배포"),
]

RULES = []


class Unknown(Exception):
    """점검 대상을 찾지 못함"""


def rule(id, zone, severity, title, risk, fix, cwe="", live=False):
    """규칙 함수는 (취약 여부, 설명, 근거 목록) 을 반환한다"""
    def deco(fn):
        RULES.append({"id": id, "zone": zone, "severity": severity, "title": title, "risk": risk,
                      "fix": fix, "cwe": cwe, "live": live, "fn": fn})
        return fn
    return deco


_STR = r'"(?:\\.|[^"\\\n])*"'
_COMMENT = {
    "c": re.compile(_STR + r"|(//[^\n]*|/\*.*?\*/)", re.S),
    "hash": re.compile(_STR + r"|(\#(?!!)[^\n]*)"),          # Kamailio 의 #!define 은 주석이 아님
    "semi": re.compile(r"(^\s*;[^\n]*|\s;[^\n]*)", re.M),
}


class Source:
    """주석을 지운 소스. 주석 처리된 방어 코드를 '있음'으로 오판하지 않기 위함. 줄 번호는 원본과 같다"""

    def __init__(self, root, rel, comment=None):
        path = Path(root) / rel
        if not path.is_file():
            raise Unknown(f"파일 없음: {rel}")
        self.rel = str(rel)
        self.text = path.read_text(encoding="utf-8")
        if comment:
            self.text = _COMMENT[comment].sub(
                lambda m: re.sub(r"[^\n]", " ", m.group(0)) if m.group(1) else m.group(0), self.text)

    def at(self, pos):
        return f"{self.rel}:{self.text.count(chr(10), 0, pos) + 1}"

    def find(self, pattern, flags=0):
        """[(매치, '파일:줄')]"""
        return [(m, self.at(m.start())) for m in re.finditer(pattern, self.text, flags)]

    def has(self, pattern, flags=0):
        return re.search(pattern, self.text, flags) is not None

    def need(self, pattern, what, flags=0):
        """점검의 기준점. 없으면 코드 구조가 바뀐 것이므로 UNKNOWN"""
        hits = self.find(pattern, flags)
        if not hits:
            raise Unknown(f"{self.rel} 에서 {what} 을(를) 찾지 못함")
        return hits


def run(root, live=False, only=None):
    results = []
    for r in RULES:
        if (r["live"] and not live) or (only and r["id"] != only):
            continue
        out = {k: v for k, v in r.items() if k != "fn"}
        try:
            bad, detail, where = r["fn"](root)
            out.update(status=VULN if bad else OK, detail=detail, where=sorted(set(where), key=where.index))
        except Unknown as e:
            out.update(status=SKIP if r["live"] else UNKNOWN, detail=str(e), where=[])
        except Exception as e:                        # 규칙 하나의 오류가 전체 점검을 멈추지 않게
            out.update(status=UNKNOWN, detail=f"점검 오류 {type(e).__name__}: {e}", where=[])
        results.append(out)
    return results


def zones(results):
    """구간별 집계. 점수 = 취약 항목 가중치 합 (치명 10 / 높음 6 / 중간 3 / 낮음 1).
    실측 점검은 정적 점검과 같은 문제를 다시 확인하는 것이라 점수에 넣지 않는다 (중복 가산 방지)"""
    out = []
    for key, name in ZONES:
        rs = [r for r in results if r["zone"] == key and not r["live"]]
        bad = [r for r in rs if r["status"] == VULN]
        worst = max((r["severity"] for r in bad), key=WEIGHT.get, default=None)
        out.append({"zone": key, "name": name, "score": sum(WEIGHT[r["severity"]] for r in bad),
                    "worst": worst, "vuln": len(bad), "ok": sum(r["status"] == OK for r in rs),
                    "unknown": sum(r["status"] == UNKNOWN for r in rs)})
    return sorted(out, key=lambda z: -z["score"])


def exit_code(results):
    """aicc_check.py 와 같은 규약: 0=정상 1=경고 2=위험"""
    bad = {r["severity"] for r in results if r["status"] == VULN}
    if bad & {"critical", "high"}:
        return 2
    return 1 if bad or any(r["status"] == UNKNOWN for r in results) else 0
