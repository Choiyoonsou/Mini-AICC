#!/usr/bin/env python3
"""
CRM 장애 중 유실된 통화 이력 재적재 (멱등: 여러 번 돌려도 중복 없음)

STT 는 CRM 과 무관하게 통화마다 recordings/YYYYMMDD/<call>.json (마스킹 전사) 을 남긴다.
CRM 복구 후 이 파일을 원장으로 삼아 누락분만 다시 보낸다.
  - CRM 에 없는 통화          -> call-start + 전 발화 + call-end (평문 WAV 암호화까지)
  - 발화 일부만 있는 통화      -> 없는 t_start 만 추가
  - 이미 ENDED + 암호화 완료   -> skip

  python3 scripts/crm_replay.py            # 오늘
  python3 scripts/crm_replay.py 20261210   # 특정 일자
  python3 scripts/crm_replay.py --dry-run
"""
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import crm_auth

CRM = "http://localhost:8090"
ROOT = Path(__file__).resolve().parent.parent / "recordings"


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(CRM + path, data=data, method=method,
                               headers={"Content-Type": "application/json", **crm_auth.headers()})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SystemExit(f"CRM 인증 실패 (HTTP {e.code}) - .env 의 CRM_TOKEN_OPS 확인")
        return e.code, None


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    day = args[0] if args else time.strftime("%Y%m%d")
    stats = {"skip": 0, "full": 0, "partial": 0, "encrypt_only": 0}
    for meta_path in sorted((ROOT / day).glob("*.json")):
        m = json.loads(meta_path.read_text())
        cid = m["call_id"]
        wav = ROOT / day / Path(m["recording"]).name
        code, row = req("GET", f"/api/crm/calls/{cid}")
        plain_left = wav.exists()
        if (code == 200 and row["STATUS"] == "ENDED" and row["UTT_CNT"] >= len(m["transcript"])
                and not plain_left and row["ENCRYPTED_YN"] == "Y"):
            stats["skip"] += 1
            continue
        if code == 200 and row["UTT_CNT"] >= len(m["transcript"]):
            kind = "encrypt_only"
        else:
            kind = "full" if code == 404 else "partial"
        stats[kind] += 1
        print(f"{cid}: {kind} (crm_utt={row['UTT_CNT'] if row else 0}/{len(m['transcript'])}, plain_wav={plain_left})")
        if dry:
            continue
        if code == 404:
            req("POST", "/api/cti/call-start", {"call_id": cid, "sip_call_id": m.get("sip_call_id", ""),
                                                # Day1 데이터는 pbx_node 없음 (단일 PBX 시절). Oracle 은 '' 를 NULL 로 저장하므로 명시값 사용
                                                "caller": m.get("caller", ""), "pbx_node": m.get("pbx_node") or "pbx1",
                                                "agent_id": "agent1",
                                                "started": time.mktime(time.strptime(m["started"], "%Y-%m-%d %H:%M:%S"))})
        have = set()
        if code == 200 and row["UTT_CNT"]:
            _, utts = req("GET", f"/api/crm/calls/{cid}/utterances")
            have = {round(float(u["T_START"]), 2) for u in utts}
        for u in m["transcript"]:
            if round(u["t_start"], 2) in have:
                continue
            req("POST", "/api/cti/utterance", {"call_id": cid, "role": u["role"], "t_start": u["t_start"],
                                               "t_end": u["t_end"], "text": u["text"],
                                               "pii": ",".join(u.get("pii", [])), "latency_ms": u.get("latency_ms", 0)})
        rec = m["recording"] if plain_left else (row or {}).get("RECORDING_PATH") or m["recording"] + ".enc"
        req("POST", "/api/cti/call-end", {"call_id": cid, "duration_sec": m.get("duration_sec", 0), "recording": rec})
    print(f"[{day}] " + ", ".join(f"{k}={v}" for k, v in stats.items()) + (" (dry-run)" if dry else ""))


if __name__ == "__main__":
    main()
