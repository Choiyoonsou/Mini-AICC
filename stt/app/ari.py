"""Asterisk ARI 최소 클라이언트 (REST + 이벤트 WebSocket, 자동 재연결)"""
import asyncio
import json
import logging

import aiohttp

from . import metrics

log = logging.getLogger("ari")


class AriError(Exception):
    pass


class Ari:
    def __init__(self, node, base_url, user, password, app, on_event):
        self.node = node
        self.base = base_url.rstrip("/") + "/ari"
        self.auth = aiohttp.BasicAuth(user, password)
        self.app = app
        self.on_event = on_event
        self.session = None
        self.connected = False

    async def start(self):
        self.session = aiohttp.ClientSession(
            auth=self.auth, timeout=aiohttp.ClientTimeout(total=5))
        asyncio.create_task(self._event_loop())

    async def _event_loop(self):
        ws_url = self.base.replace("http", "ws", 1) + "/events"
        backoff = 1
        while True:
            try:
                async with self.session.ws_connect(
                        ws_url, params={"app": self.app}, heartbeat=20,
                        timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
                    self.connected = True
                    metrics.ARI_UP.labels(self.node).set(1)
                    backoff = 1
                    log.info("ARI[%s] connected: %s app=%s", self.node, ws_url, self.app)
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                await self.on_event(self.node, json.loads(msg.data))
                            except Exception:
                                log.exception("event handler error")
            except Exception as e:
                log.warning("ARI[%s] disconnected (%s), retry in %ss", self.node, e, backoff)
            self.connected = False
            metrics.ARI_UP.labels(self.node).set(0)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15)

    async def _req(self, method, path, **params):
        params = {k: v for k, v in params.items() if v is not None}
        async with self.session.request(method, self.base + path, params=params) as r:
            body = await r.text()
            if r.status >= 300:
                raise AriError(f"{method} {path} -> {r.status} {body}")
            return json.loads(body) if body else None

    async def post(self, path, **params):
        return await self._req("POST", path, **params)

    async def get(self, path, **params):
        return await self._req("GET", path, **params)

    async def delete(self, path, **params):
        try:
            return await self._req("DELETE", path, **params)
        except AriError as e:
            # 이미 정리된 리소스(404)는 무시
            if "-> 404" not in str(e):
                raise
