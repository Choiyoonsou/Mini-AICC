"""결과 출력: 터미널 / HTML(단일 파일) / Prometheus 지표(대시보드용)"""
import os
import time
from html import escape

from pathlib import Path

from .core import OK, SEV_KO, SKIP, UNKNOWN, VULN, WEIGHT, ZONES

NAME = dict(ZONES)
ST_KO = {VULN: "취약", OK: "양호", UNKNOWN: "판정불가", SKIP: "건너뜀"}


def ordered(results):
    rank = {VULN: 0, UNKNOWN: 1, SKIP: 2, OK: 3}
    return sorted(results, key=lambda r: (rank[r["status"]], -WEIGHT[r["severity"]], r["live"], r["id"]))


def headline(results, zs):
    n = sum(r["status"] == VULN and not r["live"] for r in results)
    top = zs[0]
    if not top["score"]:
        return "취약 항목 없음"
    return f"가장 취약한 구간: {top['name']} (취약 {top['vuln']}건, 최고 {SEV_KO[top['worst']]}) / 전체 취약 {n}건"


def text(results, zs, verbose=False):
    out = [headline(results, zs), "", "구간별 위험 점수"]
    peak = max(z["score"] for z in zs) or 1
    for z in zs:
        bar = "█" * round(20 * z["score"] / peak)
        unk = f", 판정불가 {z['unknown']}" if z["unknown"] else ""
        out.append(f"  {z['score']:>3}  {bar:<20}  {z['name']}: 취약 {z['vuln']}, 양호 {z['ok']}{unk}")
    out.append("")
    for r in ordered(results):
        if r["status"] == OK and not verbose:
            continue
        sev = SEV_KO[r["severity"]] if r["status"] == VULN else "-"
        out.append(f"[{ST_KO[r['status']]}/{sev}] {r['id']} {r['title']}: {r['detail']}")
        if r["status"] == VULN and not r["live"]:
            more = f" 외 {len(r['where']) - 4}곳" if len(r["where"]) > 4 else ""
            out += [f"    위치: {', '.join(r['where'][:4])}{more}", f"    위험: {r['risk']}", f"    조치: {r['fix']}"]
    n_ok = sum(r["status"] == OK for r in results)
    if not verbose:
        out += ["", f"양호 {n_ok}건은 생략 (-v 로 표시)"]
    return "\n".join(out)


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2430;--mut:#5d6878;--line:#dfe3e9;--critical:#b3261e;--high:#c2570c;--medium:#8a6a00;--low:#4b6584;--ok:#23704a}
@media(prefers-color-scheme:dark){:root{--bg:#14181e;--card:#1c222b;--fg:#e6eaf0;--mut:#9aa6b6;--line:#303947;--critical:#ff8a80;--high:#ffab70;--medium:#e6c860;--low:#a3bbd6;--ok:#7fd0a5}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,"Noto Sans KR",sans-serif}
main{max-width:960px;margin:auto;padding:32px 16px}h1{font-size:22px;margin:0}h2{font-size:17px;margin:32px 0 8px}.mut{color:var(--mut)}
.zone{display:grid;grid-template-columns:210px 1fr 150px;gap:12px;align-items:center;padding:7px 0;border-bottom:1px solid var(--line)}
.bar{height:12px;border-radius:3px;background:currentColor;min-width:2px}
details{background:var(--card);border:1px solid var(--line);border-radius:6px;margin:6px 0;padding:10px 14px}summary{cursor:pointer}
.tag{font-weight:700;margin-right:8px}.critical{color:var(--critical)}.high{color:var(--high)}.medium{color:var(--medium)}.low{color:var(--low)}.ok{color:var(--ok)}
dl{display:grid;grid-template-columns:56px 1fr;gap:4px 12px;margin:10px 0 0}dt{color:var(--mut)}dd{margin:0;overflow-wrap:anywhere}code{font-size:13px}
@media(max-width:640px){.zone{grid-template-columns:1fr}}
"""


def html(results, zs):
    e = escape
    peak = max(z["score"] for z in zs) or 1
    rows = "".join(
        f'<div class="zone"><b>{e(z["name"])}</b><div class="{z["worst"] or "ok"}">'
        f'<div class="bar" style="width:{100 * z["score"] / peak:.0f}%"></div></div>'
        f'<span>{z["score"]}점 · 취약 {z["vuln"]} / 양호 {z["ok"]}</span></div>' for z in zs)
    items = ""
    for r in ordered(results):
        vuln = r["status"] == VULN
        cls = r["severity"] if vuln else "ok" if r["status"] == OK else "mut"
        label = SEV_KO[r["severity"]] if vuln else ST_KO[r["status"]]
        body = f'<dt>판정</dt><dd>{e(r["detail"])}</dd>'
        if r["where"]:
            body += f'<dt>위치</dt><dd>{"<br>".join("<code>" + e(w) + "</code>" for w in r["where"])}</dd>'
        body += f'<dt>위험</dt><dd>{e(r["risk"])}</dd><dt>조치</dt><dd>{e(r["fix"])}</dd>'
        if r["cwe"]:
            body += f'<dt>분류</dt><dd>{e(r["cwe"])}</dd>'
        items += (f'<details{" open" if vuln and r["severity"] == "critical" and not r["live"] else ""}><summary>'
                  f'<span class="tag {cls}">{label}</span>{e(r["title"])} '
                  f'<span class="mut">{r["id"]} · {e(NAME[r["zone"]])}</span></summary><dl>{body}</dl></details>')
    return (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>mini AICC 보안 점검</title><style>{CSS}</style></head><body><main><h1>{e(headline(results, zs))}</h1>'
            f'<p class="mut">{time.strftime("%Y-%m-%d %H:%M")} · 점수 = 취약 항목 합계 (치명 10, 높음 6, 중간 3, 낮음 1)</p>'
            f'<h2>구간별 위험 점수</h2>{rows}<h2>점검 항목</h2>{items}</main></body></html>')


def prom(results, zs):
    """Prometheus 텍스트 형식"""
    def line(name, value, **labels):
        q = ",".join('%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")) for k, v in labels.items())
        return f"{name}{{{q}}} {value}" if q else f"{name} {value}"

    out = ["# TYPE aicc_secaudit_zone_score gauge"]
    out += [line("aicc_secaudit_zone_score", z["score"], zone=z["name"]) for z in zs]
    static = [r for r in results if not r["live"]]
    out.append("# TYPE aicc_secaudit_findings gauge")
    out += [line("aicc_secaudit_findings", sum(r["status"] == VULN and r["severity"] == s for r in static), severity=s) for s in WEIGHT]
    out.append("# TYPE aicc_secaudit_checks gauge")
    out += [line("aicc_secaudit_checks", sum(r["status"] == s for r in static), status=s) for s in (VULN, OK, UNKNOWN)]
    out.append("# TYPE aicc_secaudit_finding gauge")         # 취약 항목 1건 = 1줄, 값 = 가중치 (표 정렬용)
    for r in results:
        if r["status"] == VULN:
            where = ", ".join("/".join(w.split("/")[-2:]) for w in r["where"][:2]) + (f" 외 {len(r['where']) - 2}곳" if len(r["where"]) > 2 else "")
            out.append(line("aicc_secaudit_finding", WEIGHT[r["severity"]], id=r["id"], zone=NAME[r["zone"]], severity=r["severity"],
                            title=r["title"], where=where or "실행 중인 서비스", fix=r["fix"]))
    out += ["# TYPE aicc_secaudit_last_run_seconds gauge", line("aicc_secaudit_last_run_seconds", int(time.time()))]
    return "\n".join(out) + "\n"


def publish(directory, results, zs):
    """대시보드용 파일 갱신. 수집 도중 반쯤 쓰인 파일을 읽지 않도록 원자적으로 교체"""
    d = Path(directory)
    d.mkdir(exist_ok=True)
    for name, body in (("metrics", prom(results, zs)), ("index.html", html(results, zs))):
        tmp = d / (name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, d / name)
