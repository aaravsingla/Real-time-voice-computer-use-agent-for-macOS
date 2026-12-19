"""Endpointing trade-off: how long should silence last before we act?

A short threshold cuts latency but commits mid-sentence when the user pauses before correcting
themselves ("click refresh … actually click archive"). This sweep is model-independent: it measures
what text was committed and when, through the real on-device recognizer.

    python -m bench.endpoint_sweep
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blinker.agent import Agent, AgentConfig  # noqa: E402
from blinker.clock import now_ms  # noqa: E402
from blinker.helper import Helper  # noqa: E402
from blinker.model import SimModel  # noqa: E402
from blinker.telemetry import Telemetry  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PAUSES = [150, 250, 350, 500, 700]
ENDPOINTS = [150, 220, 300, 450, 600]
CONTROL = "click the archive button"   # no pause: measures the pure latency cost of each threshold


def clip(pause: int | None) -> str:
    os.makedirs(os.path.join(HERE, "audio"), exist_ok=True)
    name = f"sweep_{pause if pause is not None else 'control'}.aiff"
    path = os.path.join(HERE, "audio", name)
    if not os.path.exists(path):
        text = CONTROL if pause is None else f"click refresh [[slnc {pause}]] actually click archive"
        subprocess.run(["say", "-v", os.environ.get("BLINKER_VOICE", "Samantha"), "-r", "185", "-o", path, text], check=True)
    return path


async def trial(h: Helper, agent: Agent, path: str) -> dict:
    agent.reset()
    await asyncio.sleep(0.4)
    played: asyncio.Future = asyncio.get_running_loop().create_future()
    commits: list[dict] = []

    def on_play(m: dict) -> None:
        if m.get("path") == path and not played.done():
            played.set_result(m)

    q = agent.tel.subscribe()
    h.on("audio_play", on_play)
    await h.call("listen_play", path=path)
    play = await asyncio.wait_for(played, 5)
    end = play["speech_end"] + 2500
    while now_ms() < end:
        try:
            e = await asyncio.wait_for(q.get(), 0.1)
        except asyncio.TimeoutError:
            continue
        if e["kind"] == "commit":
            commits.append({"t": e["t"] - play["speech_end"], "text": e["text"]})
    h.off("audio_play", on_play)
    agent.tel.unsubscribe(q)
    first = commits[0] if commits else None
    last = commits[-1] if commits else None
    return {"commits": commits,
            "premature": bool(first and "archive" not in first["text"].lower()),
            "recovered": bool(first and "archive" not in first["text"].lower() and last and "archive" in last["text"].lower()),
            "reopen_gap_ms": None,
            "commit_ms": first["t"] if first else None,
            "final_commit_ms": last["t"] if last else None}


async def main() -> None:
    reps = int(os.environ.get("REPS", "2"))
    h = Helper()
    await h.start()
    await h.call("listen_prepare", timeout=600)
    await h.call("listen_start", source="pump")
    await asyncio.sleep(1)
    rows = []
    for ep in ENDPOINTS:
        tel = Telemetry()
        # reflex/macros off and a no-op model: we only care about what gets committed, and when.
        agent = Agent(h, SimModel(ttft_ms=10_000), AgentConfig(endpoint_ms=ep, finalize_ms=min(150, ep - 30),
                                                               reflex=False, macros=False, speculate=False,
                                                               fresh_perception=False, warm=False), tel)
        await agent.start()
        for pause in [None, *PAUSES]:
            for rep in range(reps):
                r = await trial(h, agent, clip(pause))
                r.update(endpoint_ms=ep, pause_ms=pause, rep=rep)
                rows.append(r)
                print(f"endpoint={ep:4d} pause={str(pause):>7s} premature={r['premature']!s:5s} "
                      f"commit={r['commit_ms'] and round(r['commit_ms'])} {r['commits'][:1]}")
        await agent.stop()
    out = os.path.join(HERE, "runs", time.strftime("%Y%m%d-%H%M%S") + "-endpoint-sweep.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(rows, open(out, "w"), indent=1)
    print("\nwrote", out)
    print(f"\n{'endpoint':>9s} {'control commit':>15s}  " + "  ".join(f"pause {p}ms" for p in PAUSES))
    for ep in ENDPOINTS:
        ctl = [r["commit_ms"] for r in rows if r["endpoint_ms"] == ep and r["pause_ms"] is None and r["commit_ms"]]
        cells = []
        for p in PAUSES:
            rs = [r for r in rows if r["endpoint_ms"] == ep and r["pause_ms"] == p]
            cells.append(f"{sum(r['premature'] for r in rs)}/{len(rs)} early,{sum(r['recovered'] for r in rs)} fixed".rjust(len(f"pause {p}ms")))
        print(f"{ep:9d} {(sum(ctl) / len(ctl) if ctl else float('nan')):13.0f}ms  " + "  ".join(cells))
    await h.close()


if __name__ == "__main__":
    asyncio.run(main())
