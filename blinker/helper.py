"""Async client for the native helper (blinkerd) and for the Arena test app."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
from collections import defaultdict
from typing import Any, Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_DIR = os.path.join(ROOT, "native", ".build", "release")


class JsonProc:
    """A child process speaking line-delimited JSON. Requests get futures; events go to callbacks."""

    def __init__(self, argv: list[str], name: str):
        self.argv = argv
        self.name = name
        self.proc: asyncio.subprocess.Process | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future] = {}
        self._handlers: dict[str, list[Callable[[dict], None]]] = defaultdict(list)
        self._reader: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self.ready = asyncio.Event()
        self.reader: asyncio.StreamReader | None = None
        self.writer = None

    def on(self, ev: str, fn: Callable[[dict], None]) -> None:
        self._handlers[ev].append(fn)

    def off(self, ev: str, fn: Callable[[dict], None]) -> None:
        if fn in self._handlers.get(ev, []):
            self._handlers[ev].remove(fn)

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
        self.reader, self.writer = self.proc.stdout, self.proc.stdin
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._read_err())

    async def _read_err(self) -> None:
        assert self.proc and self.proc.stderr
        while line := await self.proc.stderr.readline():
            if os.environ.get("BLINKER_DEBUG"):
                print(f"[{self.name}] {line.decode(errors='replace').rstrip()}")

    async def _read(self) -> None:
        assert self.reader
        while True:
            line = await self.reader.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev = msg.get("ev")
            if ev in ("hello", "ready"):
                self.ready.set()
            mid = msg.get("id")
            if ev is None or ev in ("ack", "state"):
                fut = self._pending.pop(mid, None)
                if fut and not fut.done():
                    fut.set_result(msg)
                    if ev is None:
                        continue
            for fn in self._handlers.get(ev, ()):  # type: ignore[arg-type]
                try:
                    fn(msg)
                except Exception as e:  # never let a handler kill the reader
                    print(f"[{self.name}] handler error for {ev}: {e!r}")
            for fn in self._handlers.get("*", ()):
                fn(msg)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError(f"{self.name} exited"))

    def send(self, cmd: str, **kw: Any) -> None:
        """Fire and forget."""
        assert self.writer
        self.writer.write((json.dumps({"cmd": cmd, **kw}) + "\n").encode())

    async def call(self, cmd: str, timeout: float = 10.0, **kw: Any) -> dict:
        assert self.writer
        mid = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        self.writer.write((json.dumps({"id": mid, "cmd": cmd, **kw}) + "\n").encode())
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(mid, None)

    async def close(self) -> None:
        if self.proc is None and self.writer is not None:
            try:
                self.send("quit")
            except Exception:
                pass
            return
        if self.proc and self.proc.returncode is None:
            try:
                self.send("quit")
                await asyncio.wait_for(self.proc.wait(), 2)
            except Exception:
                self.proc.kill()


APP_PATH = os.path.join(ROOT, "native", ".build", "Blinker.app")


class Helper(JsonProc):
    """blinkerd. Default: launched as Blinker.app via `open`, so macOS permissions belong to "Blinker"
    rather than to whatever terminal started Python. BLINKER_HELPER=pipe runs it as a plain child."""

    def __init__(self) -> None:
        super().__init__([os.path.join(BIN_DIR, "blinkerd")], "blinkerd")
        self.mode = os.environ.get("BLINKER_HELPER", "app")
        self.audio_t0 = 0.0          # uptime of recognizer audio time 0 (sticky: agents may attach later)
        self.on("audio_clock", self._clock)

    def _clock(self, m: dict) -> None:
        self.audio_t0 = m["t0"]

    async def start(self) -> None:
        if self.mode == "pipe":
            return await super().start()
        path = f"/tmp/blinker-{os.getpid()}.sock"
        if os.path.exists(path):
            os.remove(path)
        connected: asyncio.Future = asyncio.get_running_loop().create_future()

        async def on_conn(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            if not connected.done():
                connected.set_result((r, w))

        self._server = await asyncio.start_unix_server(on_conn, path=path, limit=64 * 1024 * 1024)
        opener = await asyncio.create_subprocess_exec("open", "-n", "-g", APP_PATH, "--args", "--socket", path)
        await opener.wait()
        self.reader, self.writer = await asyncio.wait_for(connected, 15)
        self._reader = asyncio.create_task(self._read())


class Arena(JsonProc):
    def __init__(self) -> None:
        super().__init__([os.path.join(BIN_DIR, "arena")], "arena")
