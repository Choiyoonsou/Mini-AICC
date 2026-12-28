"""
어느 구간이 취약한지 판정한다.

  python3 -m secaudit                    # 코드·설정 점검 (서비스가 꺼져 있어도 됨)
  python3 -m secaudit --live             # + 실행 중인 서비스에서 확인 (127.0.0.1, 데이터 변경 없음)
  python3 -m secaudit --html out.html    # 브라우저용 보고서
  python3 -m secaudit --live --publish   # 대시보드(Grafana) 갱신
  python3 -m secaudit --json             # 연동용

종료 코드: 0=정상, 1=경고(중간·낮음 또는 판정불가), 2=위험(치명·높음)
"""
import argparse
import json
import sys
from pathlib import Path

from . import core, live_checks, report, static_checks  # noqa: F401  (import 시 규칙 등록)


def main():
    ap = argparse.ArgumentParser(prog="secaudit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="실행 중인 서비스 실측 점검 포함")
    ap.add_argument("--html", metavar="FILE", help="HTML 보고서 저장")
    ap.add_argument("--publish", action="store_true", help="대시보드용 결과 갱신 (secaudit-out/)")
    ap.add_argument("--json", action="store_true", help="JSON 출력")
    ap.add_argument("-v", "--verbose", action="store_true", help="양호 항목도 표시")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="점검할 저장소 경로")
    a = ap.parse_args()
    results = core.run(a.root, a.live)
    zs = core.zones(results)
    if a.html:
        Path(a.html).write_text(report.html(results, zs), encoding="utf-8")
        print(f"보고서 저장: {a.html}", file=sys.stderr)
    if a.publish:
        report.publish(Path(__file__).resolve().parent.parent / "secaudit-out", results, zs)
        print("대시보드 갱신: secaudit-out/", file=sys.stderr)
    print(json.dumps({"zones": zs, "results": results}, ensure_ascii=False, indent=1) if a.json
          else report.text(results, zs, a.verbose))
    return core.exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
