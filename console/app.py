"""
mini AICC 데모 콘솔 (http://localhost:8000)

브라우저에서 정상 업무 / 장애 주입 / 복구 시나리오를 버튼으로 실행하고,
상담원 화면(:8080) 과 Grafana(:3000) 를 한 화면에서 보여준다.

  - 컨테이너 제어: Docker Engine API (unix socket)   ※ docker.sock = 호스트 root 권한. 로컬 데모 전용
  - 상태 조회   : Prometheus HTTP API
"""
import asyncio
import itertools
import json
import logging
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s: %(message)s")
log = logging.getLogger("console")

PROM = "http://10.10.2.60:9090"
STATIC = Path(__file__).parent / "static"
CALL_MS = 76000                      # TTS 상담 대화 길이 + 여유
NETEM_TARGETS = ("pbx", "pbx2")      # 내부망 손실 주입 대상 (PBX 송신 구간)
SERVICES = ["sbc", "rtpengine", "pbx", "pbx2", "stt", "agent", "customer",
            "oracle", "crm-api", "legacy-billing", "ollama", "prometheus", "grafana", "loki", "alloy", "cadvisor"]


class Docker:
    def __init__(self):
        self.s = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path="/var/run/docker.sock"),
                                       base_url="http://docker",
                                       timeout=aiohttp.ClientTimeout(total=None))

    async def _json(self, method, path, **kw):
        async with self.s.request(method, path, **kw) as r:
            body = await r.read()
            if r.status >= 300 and r.status != 304:
                raise RuntimeError(f"{method} {path} -> {r.status} {body[:200]!r}")
            return json.loads(body) if body else None

    async def states(self):
        cs = await self._json("GET", "/containers/json", params={
            "all": "1", "filters": json.dumps({"label": ["com.docker.compose.project=mini-aicc"]})})
        return {c["Names"][0].lstrip("/"): c["State"] for c in cs}

    async def stop(self, name):
        await self._json("POST", f"/containers/{name}/stop", params={"t": "1"})

    async def start(self, name):
        await self._json("POST", f"/containers/{name}/start")

    async def exec(self, name, cmd):
        e = await self._json("POST", f"/containers/{name}/exec", json={
            "AttachStdout": True, "AttachStderr": True, "Tty": True, "Cmd": cmd})
        async with self.s.post(f"/exec/{e['Id']}/start", json={"Detach": False, "Tty": True}) as r:
            out = (await r.read()).decode("utf-8", "replace")
        info = await self._json("GET", f"/exec/{e['Id']}/json")
        return info.get("ExitCode"), out

    async def sidecar_out(self, netns_of, cmd):
        """sidecar 실행 후 stdout 반환 (tc qdisc show 등 상태 조회용)"""
        c = await self._json("POST", "/containers/create", json={
            "Image": "mini-aicc-sbc", "Cmd": ["sh", "-c", cmd],
            "HostConfig": {"NetworkMode": f"container:{netns_of}", "CapAdd": ["NET_ADMIN"]}})
        try:
            await self._json("POST", f"/containers/{c['Id']}/start")
            await self._json("POST", f"/containers/{c['Id']}/wait")
            async with self.s.get(f"/containers/{c['Id']}/logs",
                                  params={"stdout": "1"}) as r:
                raw = await r.read()
            # docker 로그 스트림 헤더(8바이트) 제거
            out, i = b"", 0
            while i + 8 <= len(raw):
                n = int.from_bytes(raw[i + 4:i + 8], "big")
                out += raw[i + 8:i + 8 + n]
                i += 8 + n
            return out.decode(errors="replace")
        finally:
            await self._json("DELETE", f"/containers/{c['Id']}", params={"force": "1"})

    async def sidecar(self, netns_of, cmd):
        """대상 컨테이너의 네트워크 네임스페이스를 공유하는 임시 컨테이너로 명령 실행 (tc netem 등)"""
        c = await self._json("POST", "/containers/create", json={
            "Image": "mini-aicc-sbc", "Cmd": ["sh", "-c", cmd],
            "HostConfig": {"NetworkMode": f"container:{netns_of}", "CapAdd": ["NET_ADMIN"]}})
        try:
            await self._json("POST", f"/containers/{c['Id']}/start")
            res = await self._json("POST", f"/containers/{c['Id']}/wait")
            return res.get("StatusCode")
        finally:
            await self._json("DELETE", f"/containers/{c['Id']}", params={"force": "1"})


class Console:
    def __init__(self):
        self.docker = self.http = None      # 세션은 이벤트 루프 안(run)에서 생성
        self.events = []
        self.jobs = {}
        self.job_seq = itertools.count(1)
        self.slots = set()
        self.netem = False
        self.legacy_slow = False

    def event(self, level, msg):
        self.events.append({"t": time.time(), "level": level, "msg": msg})
        self.events = self.events[-100:]
        log.info("[%s] %s", level, msg)

    # ------------------------------------------------------------ 상태
    async def prom(self, q):
        try:
            async with self.http.get(f"{PROM}/api/v1/query", params={"query": q}) as r:
                return (await r.json())["data"]["result"]
        except Exception:
            return None

    async def state(self, _):
        states, pbx_up, up, sessions, streams, p95, alerts = await asyncio.gather(
            self.docker.states(), self.prom("kamailio_sbc_pbx_up"), self.prom("up"),
            self.prom('sum(rtpengine_sessions{type="own"})'), self.prom("sum(aicc_stt_active_streams)"),
            self.prom("histogram_quantile(0.95, sum(rate(aicc_stt_latency_seconds_bucket[5m])) by (le))"),
            self.prom('ALERTS{alertstate="firing"}'))
        crm_ok, crm_err, mig_mode, legacy_cb = await asyncio.gather(
            self.prom('sum(aicc_stt_crm_events_total{result="ok"})'),
            self.prom('sum(aicc_stt_crm_events_total{result=~"error|dropped"})'),
            self.prom("aicc_migration_mode"),
            self.prom('resilience4j_circuitbreaker_state{name="legacy"} == 1'))

        def val(res, default=None):
            try:
                v = float(res[0]["value"][1])
                return None if v != v else v          # NaN -> None
            except Exception:
                return default

        return web.json_response({
            "containers": {n: states.get(n, "missing") for n in SERVICES},
            "pbx_up": {r["metric"]["pbx"]: r["value"][1] == "1" for r in (pbx_up or [])},
            "targets": {r["metric"]["job"] + ("/" + r["metric"]["pbx"] if "pbx" in r["metric"] else ""):
                        r["value"][1] == "1" for r in (up or [])},
            "sbc_calls": val(sessions, 0),
            "stt_calls": (val(streams, 0) or 0) / 2,
            "stt_p95": val(p95),
            "crm_events": {"ok": val(crm_ok, 0), "lost": val(crm_err, 0)},
            "migration_mode": ["LEGACY", "SHADOW", "NEXTGEN"][int(val(mig_mode, 0) or 0)] if mig_mode else "-",
            "legacy_circuit": (legacy_cb[0]["metric"]["state"].upper() if legacy_cb else "-"),
            "legacy_slow": self.legacy_slow,
            "alerts": [{"name": a["metric"]["alertname"], "severity": a["metric"].get("severity", ""),
                        "pbx": a["metric"].get("pbx", "")} for a in (alerts or [])],
            "prometheus_ok": up is not None,
            "netem": self.netem,
            "jobs": sorted(self.jobs.values(), key=lambda j: -j["id"])[:6],
            "events": self.events[-40:][::-1],
        })

    # ------------------------------------------------------------ 통화 발생 (SIPp)
    async def run_calls(self, n: int):
        slot = next(i for i in range(1, 40) if i not in self.slots)
        self.slots.add(slot)
        jid = next(self.job_seq)
        job = {"id": jid, "kind": f"상담 통화 {n}건", "status": "running", "started": time.time(),
               "ok": 0, "fail": 0}
        self.jobs[jid] = job
        self.event("info", f"[작업#{jid}] 상담 통화 {n}건 발신 (통화당 {CALL_MS // 1000}초)")
        cmd = ["sipp", "10.10.1.20:5060", "-sf", "/scenarios/uac_customer.xml", "-s", "1588",
               "-i", "10.10.1.10", "-p", str(5060 + slot), "-mi", "10.10.1.10",
               "-min_rtp_port", str(41000 + slot * 100), "-max_rtp_port", str(41099 + slot * 100),
               "-m", str(n), "-l", str(n), "-r", str(n), "-d", str(CALL_MS),
               "-nostdin", "-timeout", "200s"]
        try:
            _, out = await self.docker.exec("customer", cmd)
            ok = re.findall(r"Successful call\s*\|\s*\d+\s*\|\s*(\d+)", out)
            fail = re.findall(r"Failed call\s*\|\s*\d+\s*\|\s*(\d+)", out)
            job["ok"] = int(ok[-1]) if ok else 0
            job["fail"] = int(fail[-1]) if fail else n - job["ok"]
            job["status"] = "done"
            self.event("good" if job["fail"] == 0 else "critical",
                       f"[작업#{jid}] 완료: 성공 {job['ok']} / 실패 {job['fail']}")
        except Exception as e:
            job["status"] = "error"
            self.event("critical", f"[작업#{jid}] 실행 오류: {e}")
        finally:
            self.slots.discard(slot)

    # ------------------------------------------------------------ 시나리오
    async def scenario(self, req):
        name = req.match_info["name"]
        try:
            if name == "call":
                n = max(1, min(int(req.query.get("n", "1")), 8))
                asyncio.create_task(self.run_calls(n))
            elif name in ("pbx1_down", "pbx1_up", "stt_down", "stt_up", "crm_down", "crm_up",
                          "legacy_down", "legacy_up"):
                target, label = {"pbx1": ("pbx", "PBX1"), "stt": ("stt", "STT 서버"),
                                 "crm": ("crm-api", "CTI/CRM API"),
                                 "legacy": ("legacy-billing", "C 레거시 영업전산망")}[name.split("_")[0]]
                if name.endswith("down"):
                    await self.docker.stop(target)
                    self.event("critical", f"장애 주입: {label} 중지")
                else:
                    await self.docker.start(target)
                    self.event("good", f"복구: {label} 기동")
            elif name in ("loss_on", "loss_off"):
                cmd = ("tc qdisc replace dev eth0 root netem loss 5%" if name == "loss_on"
                       else "tc qdisc del dev eth0 root 2>/dev/null; true")
                for c in NETEM_TARGETS:
                    await self.docker.sidecar(c, cmd)
                self.netem = name == "loss_on"
                self.event("critical" if self.netem else "good",
                           "장애 주입: 내부망(PBX 송신) 패킷 손실 5%" if self.netem
                           else "복구: 내부망 패킷 손실 해제")
            elif name in ("legacy_slow_on", "legacy_slow_off"):
                cmd = ("tc qdisc replace dev eth0 root netem delay 1500ms" if name == "legacy_slow_on"
                       else "tc qdisc del dev eth0 root 2>/dev/null; true")
                await self.docker.sidecar("legacy-billing", cmd)
                self.legacy_slow = name == "legacy_slow_on"
                self.event("critical" if self.legacy_slow else "good",
                           "장애 주입: C 레거시 응답 지연 +1.5s (네트워크)" if self.legacy_slow
                           else "복구: C 레거시 지연 해제")
            elif name == "reset":
                for c in ("pbx", "pbx2", "stt", "crm-api", "legacy-billing"):
                    await self.docker.start(c)
                await self.docker.sidecar("legacy-billing", "tc qdisc del dev eth0 root 2>/dev/null; true")
                self.legacy_slow = False
                for c in NETEM_TARGETS:
                    await self.docker.sidecar(c, "tc qdisc del dev eth0 root 2>/dev/null; true")
                self.netem = False
                self.event("good", "전체 원복: PBX1/PBX2/STT/CRM/레거시 기동, 패킷 손실·지연 해제")
            else:
                return web.json_response({"error": "unknown scenario"}, status=404)
        except Exception as e:
            self.event("critical", f"시나리오 {name} 실패: {e}")
            return web.json_response({"error": str(e)}, status=500)
        return web.json_response({"ok": True})

    async def index(self, _):
        return web.FileResponse(STATIC / "index.html")

    async def run(self):
        self.docker = Docker()
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3))
        app = web.Application()
        app.add_routes([web.get("/", self.index), web.get("/api/state", self.state),
                        web.post("/api/scenario/{name}", self.scenario)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8000).start()
        self.event("info", "데모 콘솔 시작")
        await self.detect_injected_faults()
        await asyncio.Event().wait()

    async def detect_injected_faults(self):
        """메모리 플래그가 아니라 실제 tc 상태를 확인 (콘솔 재기동 후 주입 상태가 '해제'로 잘못 표시되던 문제)"""
        try:
            pbx = [await self.docker.sidecar_out(c, "tc qdisc show dev eth0") for c in NETEM_TARGETS]
            leg = await self.docker.sidecar_out("legacy-billing", "tc qdisc show dev eth0")
        except Exception as e:
            self.event("warn", f"장애 주입 상태 확인 실패: {e}")
            return
        self.netem = any("netem" in o for o in pbx)
        self.legacy_slow = "netem" in leg
        if self.netem or self.legacy_slow:
            self.event("critical", "기동 시 감지: 이전에 주입한 장애가 남아 있음 "
                       f"(PBX 손실={self.netem}, 레거시 지연={self.legacy_slow}) - 전체 원복 필요")


if __name__ == "__main__":
    asyncio.run(Console().run())
