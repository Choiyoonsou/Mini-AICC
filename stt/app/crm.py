"""STT -> Enterprise Java CRM/CTI 웹훅 전송기

원칙 (fork-stt 서킷브레이커와 동일한 철학): CRM 장애가 STT/통화로 전파되면 안 된다.
  - 호출부는 put_nowait 만 한다 (절대 await 로 CRM 응답을 기다리지 않음)
  - 단일 워커가 순서대로 전송 -> call-start 가 utterance 보다 먼저 도착 (Oracle FK 보장)
  - 큐 상한 초과 시 버리고 메트릭(dropped)만 남김 -> 메모리 폭주 방지
  - CRM 이 연속 실패하면 30초간 전송을 건너뜀 (서킷 OPEN) -> 타임아웃 대기 누적 방지
"""
import asyncio
import logging
import time

import aiohttp

from . import config, metrics

log = logging.getLogger("stt.crm")


class CrmSink:
    def __init__(self, base_url: str, token: str = "", maxsize: int = 1000):
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.base = base_url.rstrip("/")
        self.q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.open_until = 0.0
        self.fails = 0

    @property
    def enabled(self):
        return bool(self.base)

    def emit(self, event: str, payload: dict):
        if not self.enabled:
            return
        try:
            self.q.put_nowait((event, payload))
            metrics.CRM_QUEUE.set(self.q.qsize())
        except asyncio.QueueFull:
            metrics.CRM_SENT.labels(event, "dropped").inc()

    async def run(self):
        if not self.enabled:
            log.info("CRM_URL 미설정 - CRM 연동 비활성")
            return
        log.info("CRM webhook -> %s", self.base)
        timeout = aiohttp.ClientTimeout(total=3, connect=1)
        async with aiohttp.ClientSession(timeout=timeout, headers=self.headers) as s:
            while True:
                event, payload = await self.q.get()
                metrics.CRM_QUEUE.set(self.q.qsize())
                if time.time() < self.open_until:
                    metrics.CRM_SENT.labels(event, "dropped").inc()
                    continue
                try:
                    async with s.post(f"{self.base}/api/cti/{event}", json=payload) as r:
                        if r.status >= 400:
                            raise RuntimeError(f"HTTP {r.status} {(await r.text())[:120]}")
                    metrics.CRM_SENT.labels(event, "ok").inc()
                    self.fails = 0
                except Exception as e:
                    metrics.CRM_SENT.labels(event, "error").inc()
                    self.fails += 1
                    log.warning("CRM %s 실패 (%s) call=%s", event, e, payload.get("call_id"))
                    if self.fails >= 3:
                        self.open_until = time.time() + 30
                        self.fails = 0
                        log.warning("CRM circuit OPEN 30s - 이벤트는 버리고 STT 는 계속 동작")


sink = CrmSink(config.CRM_URL, config.CRM_TOKEN)
