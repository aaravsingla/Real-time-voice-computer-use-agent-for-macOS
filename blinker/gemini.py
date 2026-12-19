"""Gemini backend (REST + server-sent events) and a free-tier quota throttle.

Uses the Generative Language REST API directly over aiohttp, so no extra SDK is needed. The key is read
from GEMINI_API_KEY (or GOOGLE_API_KEY) and sent only in the x-goog-api-key header, never in the URL.

Free-tier quotas are small (requests/minute, tokens/minute, requests/day), so every request goes through
`QuotaThrottle`:
  * committed requests wait for a slot (the wait is measured and reported, never hidden);
  * speculative requests (made while the user is still talking) are skipped instead of queued, so they
    never steal a slot from the request that actually has to run;
  * a 429 makes the throttle adopt the limit the server reports and back off for its retryDelay.
"""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import json
import os
import re
import time
from typing import AsyncIterator

from .clock import now_ms
from .env import ROOT
from .model import CommandParser, StreamStats

API = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODEL = os.environ.get("BLINKER_GEMINI_MODEL", "gemini-3.5-flash-lite")


class Throttled(Exception):
    """A speculative request was skipped because no quota slot was free."""


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _pacific_day() -> str:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return dt.datetime.utcnow().strftime("%Y-%m-%d")


class QuotaThrottle:
    """Sliding-window limiter for requests/min and tokens/min, plus a persisted requests/day counter
    (the free tier resets daily at midnight Pacific)."""

    def __init__(self, rpm: float, tpm: float, rpd: float, state_path: str | None = None) -> None:
        self.rpm, self.tpm, self.rpd = rpm, tpm, rpd
        self.reqs: collections.deque[float] = collections.deque()           # monotonic send times
        self.toks: collections.deque[tuple[float, int]] = collections.deque()
        self.blocked_until = 0.0
        self.state_path = state_path
        self.day, self.day_count = _pacific_day(), 0
        self.waits_ms: list[float] = []
        self.skipped = 0
        self.rate_limited = 0
        self._lock = asyncio.Lock()
        self._load()

    # -- persistence of the daily count -------------------------------------------------------
    def _load(self) -> None:
        if self.state_path and os.path.exists(self.state_path):
            try:
                s = json.load(open(self.state_path))
                if s.get("day") == self.day:
                    self.day_count = int(s.get("count", 0))
            except Exception:  # noqa: BLE001
                pass

    def _save(self) -> None:
        if self.state_path:
            try:
                json.dump({"day": self.day, "count": self.day_count, "rpm": self.rpm, "rpd": self.rpd},
                          open(self.state_path, "w"))
            except Exception:  # noqa: BLE001
                pass

    # -- accounting ----------------------------------------------------------------------------
    def _prune(self, t: float) -> None:
        while self.reqs and t - self.reqs[0] >= 60:
            self.reqs.popleft()
        while self.toks and t - self.toks[0][0] >= 60:
            self.toks.popleft()
        d = _pacific_day()
        if d != self.day:
            self.day, self.day_count = d, 0

    def delay(self, tokens: int = 0, slots: int = 1) -> float:
        """Seconds until `slots` requests of about `tokens` tokens each could be sent. inf if the daily cap is hit."""
        t = time.monotonic()
        self._prune(t)
        if self.day_count + slots > self.rpd:
            return float("inf")
        d = max(0.0, self.blocked_until - t)
        over = len(self.reqs) + slots - int(self.rpm)
        if over > 0:
            d = max(d, self.reqs[over - 1] + 60 - t)
        used = sum(n for _, n in self.toks)
        if used + tokens * slots > self.tpm and self.toks:
            acc = used + tokens * slots - self.tpm
            for ts, n in self.toks:
                acc -= n
                if acc <= 0:
                    d = max(d, ts + 60 - t)
                    break
        return d

    async def acquire(self, tokens: int, wait: bool) -> float:
        """Reserve a slot. Returns ms spent waiting. Raises Throttled if wait=False and none is free."""
        t0 = time.monotonic()
        async with self._lock:
            while True:
                d = self.delay(tokens)
                if d == 0:
                    break
                if d == float("inf"):
                    raise Throttled(f"daily request quota reached ({self.day_count}/{int(self.rpd)})")
                if not wait:
                    self.skipped += 1
                    raise Throttled(f"no free slot for {d:.1f}s")
                await asyncio.sleep(min(d, 5.0) + 0.01)
            t = time.monotonic()
            self.reqs.append(t)
            self.toks.append((t, tokens))
            self.day_count += 1
            self._save()
        w = (time.monotonic() - t0) * 1000
        if wait:
            self.waits_ms.append(w)
        return w

    def correct_tokens(self, estimated: int, actual: int) -> None:
        """Replace the estimate of the most recent request with the token count the server reported."""
        for i in range(len(self.toks) - 1, -1, -1):
            if self.toks[i][1] == estimated:
                self.toks[i] = (self.toks[i][0], actual)
                return

    def on_429(self, body: dict) -> float:
        """Adopt the quota the server reports and back off. Returns the back-off in seconds."""
        self.rate_limited += 1
        retry = 10.0
        for d in body.get("error", {}).get("details", []):
            typ = d.get("@type", "")
            if typ.endswith("RetryInfo"):
                m = re.match(r"([\d.]+)s", d.get("retryDelay", ""))
                if m:
                    retry = float(m.group(1))
            if typ.endswith("QuotaFailure"):
                for v in d.get("violations", []):
                    qid, val = v.get("quotaId", ""), v.get("quotaValue")
                    try:
                        val = float(val)
                    except (TypeError, ValueError):
                        continue
                    if "PerDay" in qid and "Request" in qid:
                        self.rpd = min(self.rpd, val)
                        if self.day_count < val:
                            self.day_count = int(val)        # the server says the day is used up
                    elif "PerMinute" in qid and "Token" in qid:
                        self.tpm = min(self.tpm, val)
                    elif "PerMinute" in qid:
                        self.rpm = min(self.rpm, val)
        self.blocked_until = max(self.blocked_until, time.monotonic() + retry)
        self._save()
        return retry

    def status(self) -> dict:
        t = time.monotonic()
        self._prune(t)
        return {"rpm": self.rpm, "tpm": self.tpm, "rpd": self.rpd, "last_min": len(self.reqs),
                "today": self.day_count, "skipped": self.skipped, "rate_limited": self.rate_limited,
                "waits": len([w for w in self.waits_ms if w > 1]), "wait_ms_total": round(sum(self.waits_ms))}


def _parts(content: list[dict]) -> list[dict]:
    out = []
    for p in content:
        if p["type"] == "text":
            out.append({"text": p["text"]})
        elif p["type"] == "image":
            src = p["source"]
            out.append({"inlineData": {"mimeType": src["media_type"], "data": src["data"]}})
    return out


class GeminiModel:
    name = "gemini"
    # Gemini's native convention for points in an image: [0, 1000] on each axis, independent of pixel size.
    coords = "norm1000"

    def __init__(self, model: str = GEMINI_MODEL) -> None:
        self.key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not self.key:
            raise RuntimeError("GEMINI_API_KEY is not set (add it to blinker/.env)")
        self.model = model
        self.thinking = os.environ.get("BLINKER_GEMINI_THINKING", "minimal")
        # Defaults are conservative free-tier values; a 429 tightens them to what the server reports.
        self.throttle = QuotaThrottle(rpm=_f("BLINKER_GEMINI_RPM", 15), tpm=_f("BLINKER_GEMINI_TPM", 250_000),
                                      rpd=_f("BLINKER_GEMINI_RPD", 1000),
                                      state_path=os.path.join(ROOT, f".quota-{model}.json"))
        self._session = None
        # Free tier: no charge. Set BLINKER_GEMINI_PRICE_IN / _OUT ($ per 1M tokens) to cost paid usage.
        self.price_in = _f("BLINKER_GEMINI_PRICE_IN", 0.0)
        self.price_out = _f("BLINKER_GEMINI_PRICE_OUT", 0.0)

    async def _sess(self):
        import aiohttp
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(keepalive_timeout=90, limit=8),
                headers={"x-goog-api-key": self.key, "content-type": "application/json"})
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def warm(self, system: str) -> dict:
        """Open the TLS connection with a metadata GET, which does not spend generation quota."""
        import aiohttp
        t0 = now_ms()
        try:
            s = await self._sess()
            async with s.get(f"{API}/models/{self.model}", timeout=aiohttp.ClientTimeout(total=10)) as r:
                await r.read()
                return {"ms": now_ms() - t0, "status": r.status, "quota": self.throttle.status()}
        except Exception as e:  # noqa: BLE001
            return {"ms": now_ms() - t0, "error": repr(e)}

    def _body(self, system: str, content: list[dict], max_tokens: int) -> dict:
        gen: dict = {"maxOutputTokens": max_tokens, "temperature": 0}
        if self.thinking:
            gen["thinkingConfig"] = {"thinkingLevel": self.thinking}
        return {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": _parts(content)}],
                "generationConfig": gen}

    async def stream(self, system: str, content: list[dict], stats: StreamStats, max_tokens: int = 400,
                     speculative: bool = False) -> AsyncIterator[tuple[dict, float]]:
        import aiohttp
        n_img = sum(1 for p in content if p["type"] == "image")
        est = (len(system) + sum(len(p.get("text", "")) for p in content)) // 4 + 1100 * n_img + max_tokens
        waited = await self.throttle.acquire(est, wait=not speculative)
        stats.throttle_ms = waited
        parser = CommandParser()
        stats.t_start = now_ms()
        s = await self._sess()
        url = f"{API}/models/{self.model}:streamGenerateContent?alt=sse"
        for attempt in range(2):
            async with s.post(url, json=self._body(system, content, max_tokens),
                              timeout=aiohttp.ClientTimeout(total=30, sock_read=12)) as r:
                if r.status == 400 and self.thinking and attempt == 0:
                    txt = await r.text()
                    if "hinking" in txt:            # this model rejects the thinking level: try the next one
                        self.thinking = "low" if self.thinking == "minimal" else None
                        continue
                    raise RuntimeError(f"gemini 400: {txt[:300]}")
                if r.status == 429:
                    try:
                        body = await r.json(content_type=None)
                    except Exception:  # noqa: BLE001
                        body = {}
                    back = self.throttle.on_429(body)
                    raise RuntimeError(f"gemini 429 (rate limited, backing off {back:.0f}s): "
                                       f"{body.get('error', {}).get('message', '')[:200]}")
                if r.status != 200:
                    raise RuntimeError(f"gemini {r.status}: {(await r.text())[:300]}")
                usage: dict = {}
                async for raw in r.content:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    d = json.loads(line[5:])
                    usage = d.get("usageMetadata", usage)
                    for c in d.get("candidates", []):
                        for p in c.get("content", {}).get("parts", []):
                            txt = p.get("text")
                            if not txt or p.get("thought"):
                                continue
                            if stats.t_first_token is None:
                                stats.t_first_token = now_ms()
                            stats.text += txt
                            for cmd in parser.feed(txt):
                                yield cmd, now_ms()
                cached = usage.get("cachedContentTokenCount", 0)
                stats.usage = {"input_tokens": usage.get("promptTokenCount", 0) - cached,
                               "cache_read_input_tokens": cached,
                               "output_tokens": usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)}
                self.throttle.correct_tokens(est, usage.get("totalTokenCount", est))
                stats.prices = {"input": self.price_in, "output": self.price_out,
                                "cache_read": self.price_in / 4, "cache_write": self.price_in}
                break
        stats.t_end = now_ms()
