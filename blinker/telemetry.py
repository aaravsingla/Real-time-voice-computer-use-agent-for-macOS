"""Span/event recorder. Every loop reports here; the HUD and the benchmark both read it."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .clock import now_ms


@dataclass
class Telemetry:
    events: deque = field(default_factory=lambda: deque(maxlen=20000))
    subscribers: list = field(default_factory=list)
    counters: dict = field(default_factory=dict)

    def emit(self, lane: str, kind: str, **data: Any) -> dict:
        ev = {"t": data.pop("t", None) or now_ms(), "lane": lane, "kind": kind, **data}
        self.events.append(ev)
        for q in list(self.subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    def span(self, lane: str, kind: str, t0: float, t1: float | None = None, **data: Any) -> dict:
        t1 = t1 or now_ms()
        return self.emit(lane, kind, t=t1, t0=t0, dur=t1 - t0, **data)

    def inc(self, name: str, by: float = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + by
        self.emit("stats", "counter", name=name, value=self.counters[name])

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self.subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self.subscribers:
            self.subscribers.remove(q)

    def dump(self, path: str) -> None:
        with open(path, "w") as f:
            for e in self.events:
                f.write(json.dumps(e) + "\n")
