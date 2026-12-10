#!/usr/bin/env python3
"""C 레거시 TCP 고정길이 전문(Proframe 스타일) 프로토콜 검증 테스트"""
import socket
import sys

def send_tr(host, port, tr_code, phone="", call_id="TEST-CALL-001", payload=""):
    req = (
        tr_code.ljust(8)[:8]
        + phone.ljust(16)[:16]
        + call_id.ljust(24)[:24]
        + payload.ljust(80)[:80]
    ).encode("utf-8")
    assert len(req) == 128
    with socket.create_connection((host, port), timeout=3) as s:
        s.sendall(req)
        buf = b""
        while len(buf) < 256:
            chunk = s.recv(256 - len(buf))
            if not chunk:
                break
            buf += chunk
    res_code = buf[0:4].decode("utf-8").strip()
    tr = buf[4:12].decode("utf-8").strip()
    cid = buf[12:36].decode("utf-8").strip()
    body = buf[36:256].decode("utf-8", errors="replace").strip()
    return res_code, tr, cid, body

if __name__ == "__main__":
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 7000
    for tr, phone, payload in [
        ("HEALTH", "", ""),
        ("INQ_CUST", "01012345678", ""),
        ("UPD_CARD", "01012345678", "5123456789012345"),
        ("INQ_CUST", "01012345678", ""),
    ]:
        res = send_tr(host, port, tr, phone, "CALL-TEST-99", payload)
        print(res)
        assert res[0] == "0000", f"Unexpected response: {res}"
    print("C legacy telegram protocol test PASSED!")
