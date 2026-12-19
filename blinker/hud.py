"""Live HUD: a local web page that renders the four concurrent loops as timeline lanes."""
from __future__ import annotations

import asyncio
import json
import os

from aiohttp import WSMsgType, web

HUD_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hud")


class HUD:
    def __init__(self, tel, agent=None, port: int = 8765) -> None:
        self.tel, self.agent, self.port = tel, agent, port
        self.runner: web.AppRunner | None = None

    async def index(self, _req: web.Request) -> web.FileResponse:
        return web.FileResponse(os.path.join(HUD_DIR, "index.html"))

    async def ws(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        q = self.tel.subscribe()

        async def pump() -> None:
            while True:
                ev = await q.get()
                batch = [ev]
                while not q.empty() and len(batch) < 200:
                    batch.append(q.get_nowait())
                await ws.send_str(json.dumps(batch, default=str))

        task = asyncio.create_task(pump())
        try:
            await ws.send_str(json.dumps([{"lane": "meta", "kind": "hello",
                                           "cfg": self.agent.cfg.__dict__ if self.agent else {}}], default=str))
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and self.agent:
                    data = json.loads(msg.data)
                    if data.get("type") == "command" and data.get("text"):
                        self.agent.submit_text(data["text"])
        finally:
            task.cancel()
            self.tel.unsubscribe(q)
        return ws

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/ws", self.ws)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
        return f"http://127.0.0.1:{self.port}/"

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()
