"""The Blinker agent: perception, listening, inference and execution run as concurrent loops.

Every optimization is a flag on AgentConfig so the benchmark can turn them on one at a time against
the same code path. `AgentConfig.traditional()` is the classic sequential computer-use loop.
"""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field, replace
from typing import Any

from .clock import now_ms
from .fastpath import MacroCache, clean, merge_final, norm, reflex
from .helper import Helper
from .model import SYSTEM_AX, SYSTEM_VISION, StreamStats, build_user_content
from .screen import Snapshot, from_reply
from .telemetry import Telemetry

TERMINAL = ("done", "wait", "ask")


@dataclass
class AgentConfig:
    name: str = "blinker"
    grounding: str = "ax"              # "ax": element ids resolved live | "vision": screenshot pixel coords
    send_image: bool = False           # attach a screenshot even in ax mode
    stream_exec: bool = True           # execute each command as soon as it is streamed
    one_action_per_turn: bool = False  # classic CUA: one action, then a fresh screenshot
    fresh_perception: bool = True      # keep the screen model fresh in the background (off = capture on demand)
    endpoint: str = "vad"              # "final": wait for the recognizer's final | "vad": silence + coverage
    endpoint_ms: float = 220           # silence needed before committing an utterance
    speculate: bool = True             # start inference on stable partial transcripts while the user talks
    spec_stable_ms: float = 140        # partial transcript must be unchanged this long
    reflex: bool = True                # deterministic commands with no model call
    macros: bool = True                # replay plans learned from previous successes
    warm: bool = True                  # pre-open the connection and pre-fill the prompt cache
    cache: bool = True                 # prompt caching on the system prompt
    validate: bool = True              # label / occlusion / liveness checks right before acting
    screen_aware_stt: bool = True      # bias speech recognition with on-screen labels
    force_finalize: bool = True        # force the recognizer to flush instead of waiting for its own final
    finalize_ms: float = 150           # silence before the forced flush (pipelined with the endpoint wait)
    reopen_ms: float = 1200            # speech resuming this soon after a commit re-opens the utterance
    max_turns: int = 6
    snap_min_interval_ms: float = 25
    jpeg_maxdim: int = 1280

    @staticmethod
    def traditional() -> "AgentConfig":
        return AgentConfig(name="traditional", grounding="vision", stream_exec=False, one_action_per_turn=True,
                           fresh_perception=False, endpoint="final", speculate=False, reflex=False, macros=False,
                           warm=False, cache=False, validate=False, screen_aware_stt=False,
                           force_finalize=False)

    def with_(self, **kw: Any) -> "AgentConfig":
        return replace(self, **kw)


_task_ids = itertools.count(1)


@dataclass
class Task:
    id: int = field(default_factory=lambda: next(_task_ids))
    created: float = field(default_factory=now_ms)
    finals: str = ""
    volatile: str = ""
    norm: str = ""
    version: int = 0
    run_version: int = -1
    committed: bool = False
    t_commit: float | None = None
    t_last_text: float = field(default_factory=now_ms)
    t_speech_end: float | None = None
    covered_until: float = 0.0
    speaking: bool = False
    flushed: bool = False
    fast_tried: bool = False
    throttle_ms: float = 0.0           # time committed requests spent waiting for a quota slot
    reopened: int = 0
    finalize_requested: bool = False
    status: str = "listening"          # listening | active | done | failed | asked | cancelled
    history: list[str] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    turn: int = 0
    need_turn: bool = False
    via: str = "model"
    llm_calls: int = 0
    llm_cancelled: int = 0
    cost: float = 0.0
    ttfts: list[float] = field(default_factory=list)
    t_first_action: float | None = None
    t_done: float | None = None
    ok_actions: int = 0
    stale_actions: int = 0
    plan: list[dict] = field(default_factory=list)
    app: str = ""

    @property
    def text(self) -> str:
        return (self.finals + " " + self.volatile).strip()

    @property
    def open(self) -> bool:
        return self.status in ("listening", "active")


class NoiseMask:
    """Learns screen regions whose pixels change while the accessibility tree does not."""

    def __init__(self, hits_needed: int = 3, ttl_ms: float = 4000) -> None:
        self.cands: list[list] = []      # [x0, y0, x1, y1, hits, t_last]
        self.hits_needed, self.ttl_ms = hits_needed, ttl_ms

    @staticmethod
    def _bbox(rects: list) -> list | None:
        if not rects:
            return None
        x0 = min(r[0] for r in rects); y0 = min(r[1] for r in rects)
        x1 = max(r[0] + r[2] for r in rects); y1 = max(r[1] + r[3] for r in rects)
        return [x0, y0, x1, y1]

    def learn(self, rects: list) -> None:
        b = self._bbox(rects)
        if not b:
            return
        t = now_ms()
        for c in self.cands:
            if b[0] >= c[0] - 8 and b[1] >= c[1] - 8 and b[2] <= c[2] + 8 and b[3] <= c[3] + 8:
                c[4] += 1; c[5] = t
                return
            if not (b[2] < c[0] or b[0] > c[2] or b[3] < c[1] or b[1] > c[3]):   # overlap: grow
                c[0], c[1], c[2], c[3] = min(c[0], b[0]), min(c[1], b[1]), max(c[2], b[2]), max(c[3], b[3])
                c[4] += 1; c[5] = t
                return
        self.cands.append([*b, 1, t])

    def covers(self, rects: list) -> bool:
        if not rects or not self.cands:
            return False
        t = now_ms()
        self.cands = [c for c in self.cands if t - c[5] < self.ttl_ms]
        live = [c for c in self.cands if c[4] >= self.hits_needed]
        return all(any(r[0] >= c[0] - 2 and r[1] >= c[1] - 2 and r[0] + r[2] <= c[2] + 2 and r[1] + r[3] <= c[3] + 2
                       for c in live) for r in rects)

    def reset(self) -> None:
        # Real UI change: keep learned regions but require fresh evidence.
        for c in self.cands:
            c[4] = min(c[4], self.hits_needed - 1)


class Agent:
    def __init__(self, helper: Helper, model, cfg: AgentConfig, tel: Telemetry | None = None) -> None:
        self.h = helper
        self.model = model
        self.cfg = cfg
        self.tel = tel or Telemetry()
        self.macros = MacroCache(enabled=cfg.macros)
        self.snap: Snapshot | None = None
        self.epoch = 0
        self.task: Task | None = None
        self.done_tasks: list[Task] = []
        self.wake = asyncio.Event()
        self.dirty = asyncio.Event()
        self.ui_changed = asyncio.Event()
        self.q: asyncio.Queue = asyncio.Queue()
        self.inflight: asyncio.Task | None = None
        self.inflight_version = -1
        self.audio_t0 = 0.0
        self.frames = 0
        self.snapshots = 0
        self.filtered = 0
        self.noise = NoiseMask()
        self.noise_skipped = 0
        self._pending_rects: list = []
        self._loops: list[asyncio.Task] = []
        self._endpoint_timer: asyncio.Task | None = None
        self._finalize_timer = None
        self._last_ctx_labels: tuple = ()
        self._last_snap_t = 0.0
        self.system = SYSTEM_VISION if cfg.grounding == "vision" else SYSTEM_AX
        self.coords = getattr(model, "coords", "pixels")
        if cfg.grounding == "vision" and self.coords == "norm1000":
            # Ask for the backend's native point convention instead of fighting it.
            self.system = self.system.replace(
                "x,y are pixel coordinates in the screenshot",
                "x,y are coordinates in the screenshot normalized to 0-1000 (0,0 top-left, 1000,1000 bottom-right)")
        self.task_done_cb = None
        self.last_committed: Task | None = None
        self._final_seen = asyncio.Event()
        self.t_started = now_ms()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        h = self.h
        h.on("frame", self._on_frame)
        h.on("stt", self._on_stt)
        h.on("vad", self._on_vad)
        h.on("audio_play", self._on_audio_play)
        h.on("audio_clock", self._on_audio_clock)
        if self.cfg.warm:
            w = await self.model.warm(self.system)
            self.tel.emit("infer", "warm", **{k: v for k, v in w.items() if k != "usage"})
        if self.cfg.fresh_perception:
            await self.refresh_snapshot(force=True)
        self._loops = [asyncio.create_task(self._observe_loop(), name="observe"),
                       asyncio.create_task(self._infer_loop(), name="infer"),
                       asyncio.create_task(self._execute_loop(), name="execute"),
                       asyncio.create_task(self._stats_loop(), name="stats")]

    async def _stats_loop(self) -> None:
        last = (self.frames, self.noise_skipped, self.snapshots, self.epoch)
        while True:
            await asyncio.sleep(1.0)
            cur = (self.frames, self.noise_skipped, self.snapshots, self.epoch)
            d = [c - p for c, p in zip(cur, last)]
            self.tel.emit("stats", "funnel", dirty=d[0], signal=d[0] - d[1], snapshots=d[2], ui=d[3],
                          calls=self.tel.counters.get("llm_calls", 0))
            last = cur

    async def stop(self) -> None:
        for t in self._loops:
            t.cancel()
        if self.inflight:
            self.inflight.cancel()
        for ev, fn in (("frame", self._on_frame), ("stt", self._on_stt), ("vad", self._on_vad),
                       ("audio_play", self._on_audio_play), ("audio_clock", self._on_audio_clock)):
            self.h.off(ev, fn)

    def reset(self) -> None:
        """Forget the current task (between benchmark trials)."""
        if self.inflight:
            self.inflight.cancel()
        while not self.q.empty():
            self.q.get_nowait()
        if self.task and self.task.open:
            self.task.status = "cancelled"
        self.task = None

    # ------------------------------------------------------------------ OBSERVE
    def _on_frame(self, msg: dict) -> None:
        """Tier 0 (free): dirty rects. Regions that keep changing without changing the UI structure
        (animations, video, blinking cursors) are learned as noise and stop triggering snapshots."""
        self.frames += 1
        if not self.cfg.fresh_perception:
            return
        rects = msg.get("dirty") or []
        if self.noise.covers(rects):
            self.noise_skipped += 1
            return
        self._pending_rects = rects
        self.dirty.set()

    async def refresh_snapshot(self, force: bool = False) -> Snapshot | None:
        t0 = now_ms()
        want_jpeg = self.cfg.grounding == "vision" or self.cfg.send_image
        try:
            r = await self.h.call("snapshot", ax=self.cfg.grounding == "ax" or not want_jpeg, jpeg=want_jpeg,
                                  maxdim=self.cfg.jpeg_maxdim, quality=0.7, timeout=3)
        except Exception as e:
            self.tel.emit("observe", "error", error=repr(e))
            return self.snap
        self.snapshots += 1
        self._last_snap_t = now_ms()
        prev = self.snap
        changed = force or prev is None or r.get("sig") != prev.sig or r.get("pid") != prev.pid or want_jpeg
        if changed:
            self.epoch += 1
            self.snap = from_reply(r, self.epoch)
            self.ui_changed.set()
            self.tel.span("observe", "snapshot", t0, epoch=self.epoch, n=len(self.snap.elements),
                          ax_ms=r.get("ax_ms"), app=self.snap.app, changed=True)
            if self.cfg.screen_aware_stt:
                labels = tuple(self.snap.labels()[:80])
                if labels != self._last_ctx_labels:
                    self._last_ctx_labels = labels
                    self.h.send("listen_context", words=list(labels))
            self.noise.reset()
        else:
            self.filtered += 1
            prev.t = r.get("t", now_ms())   # confirmed fresh, nothing new for the model
            self.noise.learn(self._pending_rects)
            self.tel.span("observe", "snapshot", t0, epoch=self.epoch, changed=False, ax_ms=r.get("ax_ms"))
        return self.snap

    async def _observe_loop(self) -> None:
        """Back pressure: frames never queue. A burst of 30 dirty frames collapses into one snapshot."""
        while True:
            await self.dirty.wait()
            self.dirty.clear()
            gap = self.cfg.snap_min_interval_ms - (now_ms() - self._last_snap_t)
            if gap > 0:
                await asyncio.sleep(gap / 1000)
                self.dirty.clear()
            await self.refresh_snapshot()

    # ------------------------------------------------------------------ LISTEN
    def _on_audio_clock(self, msg: dict) -> None:
        pass                            # Helper keeps the sticky audio clock (self.h.audio_t0)

    def _on_audio_play(self, msg: dict) -> None:
        self.tel.emit("listen", "audio_play", **{k: msg[k] for k in ("speech_start", "speech_end", "source") if k in msg})

    def _new_task(self) -> Task:
        if self.task and self.task.open:
            self.task.status = "cancelled"
        self.task = Task()
        self.tel.emit("listen", "task_new", task=self.task.id)
        return self.task

    def _on_stt(self, msg: dict) -> None:
        text = msg.get("text", "")
        # Late results for audio that belongs to an utterance we already committed (the recognizer
        # finalizes after we have endpointed) must not spawn a duplicate task.
        lc = self.last_committed
        start_t = self.h.audio_t0 + msg.get("a0", 0) * 1000
        if self.h.audio_t0 + msg.get("a1", 0) * 1000 < self.t_started:
            return      # speech from before this agent existed
        if lc is not None and lc.t_speech_end and start_t < lc.t_speech_end - 30:
            if not lc.open or lc is not self.task:
                if msg["kind"] == "final" and norm(text) != lc.norm:
                    self.tel.emit("listen", "final_mismatch", task=lc.id, acted_on=lc.text, final=text)
                    self.tel.inc("final_mismatch")
                return
        t = self.task
        if t is None or not t.open:
            if not text.strip():
                return
            t = self._new_task()
        if msg["kind"] == "final":
            # Forced finalization can return only the tail of the sentence (or just "..."): keep the
            # partial transcript unless the final actually contains words the partial does not.
            c, v = clean(text), clean(t.volatile)
            t.finals = (t.finals + " " + merge_final(v, c)).strip()
            t.volatile = ""
            self._final_seen.set()
        else:
            t.volatile = clean(text)
        t.covered_until = max(t.covered_until, self.h.audio_t0 + msg.get("a1", 0) * 1000)
        n = norm(t.text)
        self.tel.emit("listen", "stt", stt=msg["kind"], text=t.text, task=t.id, covered=t.covered_until)
        self.h.send("status", text=t.text, volatile=msg["kind"] != "final" and not t.committed, mode=self.cfg.name)
        if n != t.norm:
            t.norm = n
            t.version += 1
            t.t_last_text = now_ms()
            if t.committed and t.open:
                self.tel.emit("listen", "correction", task=t.id, text=t.text)
            self.wake.set()
            if self.cfg.speculate and not t.committed:
                asyncio.get_running_loop().call_later(self.cfg.spec_stable_ms / 1000 + 0.005, self.wake.set)
        if msg["kind"] == "final" and self.cfg.endpoint == "final" and not t.committed:
            self._commit(t, "final")
        # Results arrive in bursts (a whole phrase within ~1 ms): absorb the burst before endpointing.
        asyncio.get_running_loop().call_later(0.012, self._check_endpoint)

    def _on_vad(self, msg: dict) -> None:
        t = self.task
        if msg["state"] == "speech":
            if t is None or not t.open:
                t = self._new_task()
            elif t.committed and t.t_commit and now_ms() - t.t_commit < self.cfg.reopen_ms:
                # Barge-in: the user kept talking after we endpointed ("click refresh … actually archive").
                # Re-open the utterance: drop queued-but-unexecuted actions and wait for the new endpoint.
                t.committed = False
                t.status = "listening"
                t.version += 1
                t.fast_tried = False
                t.turn = 0
                t.need_turn = False
                t.reopened += 1
                if self.inflight and not self.inflight.done():
                    self.inflight.cancel()
                    t.llm_cancelled += 1
                self.tel.emit("listen", "reopen", task=t.id, text=t.text, executed=t.ok_actions)
                self.tel.inc("reopened")
            t.speaking = True
            t.flushed = False
            t.finalize_requested = False
            if self._endpoint_timer:
                self._endpoint_timer.cancel()
            if self._finalize_timer:
                self._finalize_timer.cancel()
            self.tel.emit("listen", "vad_speech")
            return
        if t is None:
            return
        t.speaking = False
        t.t_speech_end = msg.get("speech_end", msg["t"])
        self.tel.emit("listen", "vad_silence", speech_end=t.t_speech_end)
        if self.cfg.endpoint == "vad":
            if self.cfg.force_finalize:
                # Pipeline the recognizer flush with the endpoint wait.
                fdelay = max(0.0, t.t_speech_end + self.cfg.finalize_ms - now_ms())
                self._finalize_timer = asyncio.get_running_loop().call_later(fdelay / 1000, self._maybe_finalize)
            delay = max(0.0, t.t_speech_end + self.cfg.endpoint_ms - now_ms())
            self._endpoint_timer = asyncio.get_running_loop().call_later(delay / 1000 + 0.002, self._check_endpoint)  # type: ignore[assignment]

    def _check_endpoint(self) -> None:
        t = self.task
        if not t or t.committed or not t.open or self.cfg.endpoint != "vad" or t.speaking or t.t_speech_end is None:
            return
        if now_ms() < t.t_speech_end + self.cfg.endpoint_ms or not t.text:
            return
        # Never act on a truncated sentence. With force_finalize the recognizer has been told to flush
        # everything up to now (that flush is the proof of completeness); otherwise rely on the
        # recognizer's own reported audio coverage.
        if self.cfg.force_finalize:
            if not t.flushed:
                self._maybe_finalize()
                return
        elif t.covered_until < t.t_speech_end - 120:
            return
        self._commit(t, "vad")

    def _maybe_finalize(self) -> None:
        t = self.task
        if t and t.open and not t.committed and not t.speaking and not t.finalize_requested:
            t.finalize_requested = True
            asyncio.ensure_future(self._force_finalize(t))

    async def _force_finalize(self, t: Task) -> None:
        t0 = now_ms()
        self._final_seen.clear()
        try:
            await self.h.call("listen_finalize", timeout=2)
        except Exception:
            pass
        # The reply can overtake the final result it produced: give the result a moment to land.
        try:
            await asyncio.wait_for(self._final_seen.wait(), 0.15)
            await asyncio.sleep(0.015)   # and any burst right behind it
        except asyncio.TimeoutError:
            pass
        self.tel.span("listen", "finalize", t0, task=t.id)
        if t.finalize_requested and not t.speaking:      # still the same silence
            t.flushed = True
        self._check_endpoint()

    def _commit(self, t: Task, why: str) -> None:
        t.committed = True
        t.status = "active"
        self.last_committed = t
        t.t_commit = now_ms()
        self.tel.emit("listen", "commit", task=t.id, text=t.text, why=why, speech_end=t.t_speech_end,
                      held=len(t.held))
        self.h.send("status", text=t.text, volatile=False, mode=self.cfg.name)
        held, t.held = t.held, []
        for a in held:
            if a["version"] == t.version:
                self.q.put_nowait(a)
        self.wake.set()

    # ------------------------------------------------------------------ INFER
    async def _infer_loop(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            t = self.task
            if t is None or not t.open:
                continue
            # Fast paths get first shot at every committed utterance, even if speculation already ran.
            if t.committed and t.turn == 0 and not t.fast_tried:
                t.fast_tried = True
                if self._fast_path(t):
                    if self.inflight and not self.inflight.done():
                        self.inflight.cancel()
                        t.llm_cancelled += 1
                    continue
            # A newer intent makes the in-flight generation worthless: cancel it immediately.
            if self.inflight and not self.inflight.done():
                if self.inflight_version == t.version:
                    continue
                self.inflight.cancel()
                t.llm_cancelled += 1
                self.tel.inc("llm_cancelled")
            if t.run_version == t.version and not t.need_turn:
                continue
            if not t.committed:
                if not self.cfg.speculate or len(t.norm.split()) < 2:
                    continue
                if now_ms() - t.t_last_text < self.cfg.spec_stable_ms:
                    continue
                thr = getattr(self.model, "throttle", None)
                if thr is not None and thr.delay(2000, slots=2) > 0:
                    continue    # free-tier quota: keep the last slot for the committed request
            if t.turn >= self.cfg.max_turns:
                self._finish(t, "failed")
                continue
            t.need_turn = False
            t.run_version = t.version
            self.inflight_version = t.version
            self.inflight = asyncio.create_task(self._run_turn(t, t.version, speculative=not t.committed))

    def _fast_path(self, t: Task) -> bool:
        snap = self.snap
        plan, via = None, ""
        if self.cfg.macros and snap:
            plan, via = self.macros.get(snap.app, t.text), "macro"
        if plan is None and self.cfg.reflex:
            plan, via = reflex(t.text, snap), "reflex"
        if not plan:
            self.tel.emit("infer", "fastpath_miss", task=t.id, text=t.text, app=snap.app if snap else None,
                          n=len(snap.elements) if snap else 0, age=snap.age_ms if snap else None)
            return False
        t.via = via
        t.held = []                     # speculative model output is superseded by the fast path
        t.version += 1                  # invalidate anything already queued from speculation
        t.run_version = t.version
        self.tel.emit("infer", "fastpath", task=t.id, via=via, n=len(plan))
        for c in plan:
            self._dispatch(t, c, t.version, snap.epoch if snap else 0, now_ms(), speculative=False)
        return True

    async def _run_turn(self, t: Task, version: int, speculative: bool) -> None:
        cfg = self.cfg
        t0 = now_ms()
        if cfg.fresh_perception and self.snap is not None:
            snap = self.snap
        else:
            snap = await self.refresh_snapshot(force=True)
        if snap is None:
            return
        t.app = snap.app
        screen_text = snap.render() if cfg.grounding == "ax" else None
        jpeg = snap.jpeg if (cfg.grounding == "vision" or cfg.send_image) else None
        content = build_user_content(screen_text, t.text, partial=speculative, history=t.history, jpeg_b64=jpeg)
        stats = StreamStats()
        t.llm_calls += 1
        self.tel.inc("llm_calls")
        self.tel.emit("infer", "start", task=t.id, version=version, spec=speculative, epoch=snap.epoch,
                      prep_ms=now_ms() - t0, turn=t.turn)
        emitted: list[dict] = []
        try:
            async for cmd, tc in self.model.stream(self.system, content, stats, speculative=speculative):
                if cfg.one_action_per_turn and emitted:
                    # One action per turn, but a "done" right after that action is still honoured;
                    # dropping it makes the next turn repeat the action.
                    if cmd.get("a") != "done":
                        break
                if not emitted:
                    self.tel.emit("infer", "first_cmd", task=t.id, ttft=stats.ttft)
                emitted.append(cmd)
                self.tel.emit("infer", "cmd", task=t.id, cmd=cmd, version=version)
                if cfg.stream_exec:
                    self._dispatch(t, cmd, version, snap.epoch, tc, speculative)
                if cfg.one_action_per_turn and cmd.get("a") in TERMINAL:
                    break
        except asyncio.CancelledError:
            stats.cancelled = True
            self.tel.span("infer", "stream", stats.t_start or t0, task=t.id, cancelled=True, ttft=stats.ttft)
            raise
        except Exception as e:
            if type(e).__name__ == "Throttled":
                # Free-tier quota: a speculative call is skipped rather than queued. Allow a retry later
                # (the committed request waits for its slot instead).
                t.llm_calls -= 1
                self.tel.inc("llm_calls", -1)
                self.tel.inc("throttled_skips")
                self.tel.emit("infer", "throttled", task=t.id, spec=speculative, reason=str(e))
                if t.run_version == version:
                    t.run_version = -1
                if speculative:
                    return
            stats.error = repr(e)
            self.tel.emit("infer", "error", task=t.id, error=repr(e))
        finally:
            t.cost += stats.cost()
            t.throttle_ms += stats.throttle_ms
            if stats.ttft is not None:
                t.ttfts.append(stats.ttft)
        self.tel.span("infer", "stream", stats.t_start or t0, task=t.id, ttft=stats.ttft, usage=stats.usage,
                      n_cmds=len(emitted), cost=stats.cost(), spec=speculative)
        if not cfg.stream_exec:
            for c in emitted:
                self._dispatch(t, c, version, snap.epoch, now_ms(), speculative)
        if stats.error and not emitted:
            self._dispatch(t, {"a": "wait"}, version, snap.epoch, now_ms(), speculative)
        elif not any(c.get("a") in TERMINAL for c in emitted):
            self._dispatch(t, {"a": "wait"}, version, snap.epoch, now_ms(), speculative)

    def _dispatch(self, t: Task, cmd: dict, version: int, epoch: int, t_emit: float, speculative: bool) -> None:
        a = {"cmd": cmd, "task": t, "version": version, "epoch": epoch, "t_emit": t_emit, "snap": self.snap}
        if t.committed:
            self.q.put_nowait(a)
        else:
            t.held.append(a)        # speculative result: ready, but not executed until the utterance commits
            self.tel.emit("infer", "held", task=t.id, cmd=cmd)
            if "id" in cmd and self.snap and cmd["id"] in self.snap.by_id:
                e = self.snap.by_id[cmd["id"]]
                x, y, w, h = e["frame"]
                self.h.send("mark", x=x + w / 2, y=y + h / 2, state="spec", label=cmd.get("l", ""))

    # ------------------------------------------------------------------ EXECUTE
    async def _execute_loop(self) -> None:
        while True:
            a = await self.q.get()
            t: Task = a["task"]
            cmd = a["cmd"]
            if not t.open or a["version"] != t.version:
                self.tel.emit("execute", "drop", task=t.id, cmd=cmd, reason="stale_intent")
                self.tel.inc("dropped_stale_intent")
                continue
            kind = cmd.get("a")
            if kind == "done":
                self._finish(t, "done")
            elif kind == "ask":
                self.h.send("status", text=cmd.get("q", "?"), badge="needs input")
                self._finish(t, "asked")
            elif kind == "wait":
                asyncio.create_task(self._next_turn(t, a["version"]))
            else:
                await self._act(t, a)

    async def _next_turn(self, t: Task, version: int) -> None:
        # Let the UI react to what we just did, then plan again from a fresh screen.
        self.ui_changed.clear()
        try:
            await asyncio.wait_for(self.ui_changed.wait(), 0.35)
        except asyncio.TimeoutError:
            pass
        if self.cfg.fresh_perception:
            await asyncio.sleep(0.03)
            await self.refresh_snapshot()
        if t.open and t.version == version:
            t.turn += 1
            t.need_turn = True
            self.wake.set()

    def _to_act(self, cmd: dict) -> dict | None:
        kind = cmd.get("a")
        req: dict[str, Any] = {"verify": self.cfg.validate}
        if kind in ("click", "double", "type"):
            req["op"] = kind
            if cmd.get("id") and self.cfg.grounding == "ax":
                req["eid"] = cmd["id"]
                if self.cfg.validate:
                    req["expect"] = cmd.get("l", "")
            elif "x" in cmd and "y" in cmd:
                x, y = float(cmd["x"]), float(cmd["y"])
                if self.cfg.grounding == "vision" and self.snap and self.coords == "norm1000":
                    x *= self.snap.display[0] / 1000
                    y *= self.snap.display[1] / 1000
                elif self.cfg.grounding == "vision" and self.snap and self.snap.img:
                    x *= self.snap.display[0] / self.snap.img[0]
                    y *= self.snap.display[1] / self.snap.img[1]
                req["x"], req["y"] = x, y
            else:
                return None
            if kind == "type":
                req.update(text=cmd.get("text", ""), replace=True, submit=bool(cmd.get("enter")))
        elif kind == "key":
            req.update(op="key", keys=cmd.get("k", ""))
        elif kind == "scroll":
            req.update(op="scroll", dy=-int(cmd.get("dy", 5)))
        elif kind == "open":
            req.update(op="open", app=cmd.get("app", ""))
        else:
            return None
        return req

    async def _act(self, t: Task, a: dict) -> None:
        cmd = a["cmd"]
        req = self._to_act(cmd)
        desc = f'{cmd.get("a")} "{cmd.get("l") or cmd.get("k") or cmd.get("app") or ""}"'
        if req is None:
            t.history.append(f"invalid {cmd}")
            return
        t0 = now_ms()
        if cmd.get("a") == "type" and "eid" not in req and "x" in req:
            # Screenshot-grounded typing: the model chose the point. Deliver the text the same way as every
            # other rung (focus the field under that point, verify, accessibility fallback), because raw
            # keystrokes alone are not reliable on every machine.
            eid = await self._field_at(req["x"], req["y"])
            if eid:
                req = {k: v for k, v in req.items() if k not in ("x", "y")} | {"eid": eid}
        try:
            r = await self.h.call("act", timeout=5, **req)
        except Exception as e:
            r = {"ok": False, "stale": f"error {e!r}"}
        # How far did the target move between the screen the model saw and the instant we clicked?
        moved = None
        seen = a.get("snap")
        if r.get("frame") and seen is not None and cmd.get("id") in seen.by_id:
            f0, f1 = seen.by_id[cmd["id"]]["frame"], r["frame"]
            moved = ((f0[0] + f0[2] / 2 - f1[0] - f1[2] / 2) ** 2 + (f0[1] + f0[3] / 2 - f1[1] - f1[3] / 2) ** 2) ** 0.5
        r["moved"] = moved
        self.tel.span("execute", "act", t0, task=t.id, cmd=cmd, ok=r.get("ok"), stale=r.get("stale"),
                      moved=moved, resolve_ms=r.get("resolve_ms"), t_emit=a["t_emit"], t_exec=r.get("t_exec"))
        if r.get("ok"):
            t.ok_actions += 1
            t.plan.append(cmd)
            if t.t_first_action is None:
                t.t_first_action = r.get("t_exec", now_ms())
            t.history.append(f"ok {desc}")
            if (r.get("moved") or 0) > 4:
                self.tel.inc("followed_moved_target")
            self.dirty.set()
        else:
            # The world changed under us. Invalidate everything queued for this plan and re-plan.
            t.stale_actions += 1
            self.tel.inc("dropped_stale_ui")
            t.history.append(f"dropped {desc}: {r.get('stale')} (screen changed; re-plan)")
            t.version += 1
            t.via = "model"
            t.turn += 1
            await self.refresh_snapshot(force=True)
            self.wake.set()

    async def _field_at(self, x: float, y: float) -> str | None:
        """Id of the smallest text input whose frame contains (x, y), from a fresh accessibility read."""
        try:
            r = await self.h.call("snapshot", ax=True, timeout=3)
        except Exception:  # noqa: BLE001
            return None
        best = None
        for e in r.get("elements", []):
            if e.get("role") not in ("AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"):
                continue
            fx, fy, fw, fh = e["frame"]
            if fx <= x <= fx + fw and fy <= y <= fy + fh and (best is None or fw * fh < best[0]):
                best = (fw * fh, e["id"])
        return best[1] if best else None

    def _finish(self, t: Task, status: str) -> None:
        if not t.open:
            return
        t.status = status
        t.t_done = now_ms()
        if self.inflight and not self.inflight.done():
            self.inflight.cancel()
        lat = None
        if t.t_first_action and t.t_speech_end:
            lat = t.t_first_action - t.t_speech_end
        badge = f"⚡ {lat:.0f} ms" if lat is not None else status
        self.h.send("status", text=t.text, volatile=False, badge=badge, mode=self.cfg.name)
        self.tel.emit("execute", "task_done", task=t.id, status=status, via=t.via, text=t.text,
                      speech_end=t.t_speech_end, t_commit=t.t_commit, t_first_action=t.t_first_action,
                      llm_calls=t.llm_calls, llm_cancelled=t.llm_cancelled, cost=t.cost, ttfts=t.ttfts,
                      ok=t.ok_actions, stale=t.stale_actions, first_action_latency=lat)
        if status == "done" and t.via == "model" and t.stale_actions == 0 and t.plan and self.cfg.macros:
            self.macros.put(t.app, t.text, t.plan + [{"a": "done"}])
        self.done_tasks.append(t)
        if self.task_done_cb:
            self.task_done_cb(t)

    # ------------------------------------------------------------------ text entry (no audio)
    def submit_text(self, text: str) -> Task:
        """Typed command: commits instantly (used by the HUD and for STT-free benchmarks)."""
        t = self._new_task()
        t.finals = text
        t.norm = norm(text)
        t.version = 1
        t.t_speech_end = now_ms()
        self._commit(t, "typed")
        return t
