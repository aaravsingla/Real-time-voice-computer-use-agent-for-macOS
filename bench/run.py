"""Blinker benchmark: the same model, the same tasks, the same spoken audio, through an ablation ladder
from the traditional sequential computer-use loop to full Blinker.

    python -m bench.run                      # all rungs, all tasks, 3 reps
    python -m bench.run --reps 5 --rungs L0,L6
    python -m bench.run --model sim          # offline pipeline check (never reported as results)

Ground truth comes from outside the agent:
  * end of speech: the exact sample where the spoken clip goes silent, mapped onto CLOCK_UPTIME_RAW
  * action landed: the Arena app's own timestamp in its button handler
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bench.make_audio import main as make_audio, path_for  # noqa: E402
from bench.tasks import TASKS, BenchTask  # noqa: E402
from blinker.agent import Agent, AgentConfig  # noqa: E402
from blinker.clock import now_ms  # noqa: E402
from blinker.env import load_env  # noqa: E402
from blinker.fastpath import MacroCache  # noqa: E402
from blinker.helper import Arena, Helper  # noqa: E402
from blinker.model import make_model  # noqa: E402
from blinker.telemetry import Telemetry  # noqa: E402

RUNS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs")

_full = AgentConfig()
_trad = AgentConfig.traditional()
RUNGS: dict[str, tuple[str, AgentConfig]] = {
    "L0": ("Traditional: final transcript → screenshot → model → 1 action → repeat", _trad.with_(name="L0")),
    "L1": ("+ accessibility grounding (element ids, live re-resolution, validation)",
           _trad.with_(name="L1", grounding="ax", validate=True)),
    "L2": ("+ streamed multi-action execution, warm connection, prompt cache",
           _trad.with_(name="L2", grounding="ax", validate=True, stream_exec=True, one_action_per_turn=False,
                       warm=True, cache=True)),
    "L3": ("+ concurrent perception (screen model always fresh)",
           _trad.with_(name="L3", grounding="ax", validate=True, stream_exec=True, one_action_per_turn=False,
                       warm=True, cache=True, fresh_perception=True, screen_aware_stt=True)),
    "L4": ("+ VAD endpointing with transcript-coverage check (don't wait for the final)",
           _full.with_(name="L4", speculate=False, reflex=False, macros=False)),
    "L5": ("+ speculative inference on partial transcripts", _full.with_(name="L5", reflex=False, macros=False)),
    "L6": ("+ reflexes and macro cache (full Blinker)", _full.with_(name="L6")),
}


def score(task: BenchTask, clicks: list[dict], speech_end: float) -> dict:
    expected_labels = {e.label for e in task.expect}
    wrong = [c for c in clicks if c["label"] not in expected_labels]
    i, matched = 0, []
    for c in clicks:
        if i >= len(task.expect):
            break
        e = task.expect[i]
        if c["label"] != e.label:
            continue
        if e.message_contains and e.message_contains not in (c.get("message") or "").lower():
            continue
        if e.checked is not None and c.get("checked") != e.checked:
            continue
        matched.append(c)
        i += 1
    ok = i == len(task.expect) and not wrong
    return {
        "success": ok,
        "wrong_clicks": [c["label"] for c in wrong],
        "first_correct_ms": matched[0]["t"] - speech_end if matched else None,
        "complete_ms": matched[-1]["t"] - speech_end if ok else None,
        "first_any_click_ms": clicks[0]["t"] - speech_end if clicks else None,
    }


async def run_trial(h: Helper, arena: Arena, agent: Agent, task: BenchTask, timeout_s: float = 9.0) -> dict:
    arena.send("reset")
    agent.reset()
    await asyncio.sleep(0.9)
    clicks: list[dict] = []
    on_click = clicks.append
    arena.on("click", on_click)
    played: asyncio.Future = asyncio.get_running_loop().create_future()

    def on_play(m: dict) -> None:
        if m.get("path") == path_for(task.id) and not played.done():
            played.set_result(m)

    h.on("audio_play", on_play)
    n_tasks_before = len(agent.done_tasks)
    try:
        await h.call("listen_play", path=path_for(task.id))
        play = await asyncio.wait_for(played, 5)
        speech_end = play["speech_end"]
        if task.adversary:
            delay = (speech_end + task.adversary_ms - now_ms()) / 1000
            asyncio.get_running_loop().call_later(max(0, delay), lambda: arena.send(**task.adversary))
        deadline = speech_end + timeout_s * 1000
        while now_ms() < deadline:
            await asyncio.sleep(0.05)
            cur = agent.task
            finished = cur is not None and not cur.open and cur.committed
            if finished and now_ms() > speech_end + 600:
                break
        await asyncio.sleep(0.5)   # catch late clicks (wrong ones count)
        # A task still running at the deadline is ended here, so it cannot act during the next trial.
        if agent.task is not None and agent.task.open:
            agent._finish(agent.task, "timeout")
    finally:
        arena.off("click", on_click)
        h.off("audio_play", on_play)
    tasks = agent.done_tasks[n_tasks_before:]
    if agent.task is not None and agent.task not in tasks:
        tasks.append(agent.task)
    tasks = [t for t in tasks if t.t_speech_end is None or t.t_speech_end >= play["speech_start"] - 50]
    res = score(task, [c for c in clicks if c["t"] >= play["speech_start"]], speech_end)
    commits = [t.t_commit - speech_end for t in tasks if t.t_commit]
    ttfts = [x for t in tasks for x in t.ttfts]
    res.update(
        task=task.id, speech_start=play["speech_start"], speech_end=speech_end,
        commit_ms=commits[-1] if commits else None,
        via=tasks[-1].via if tasks else None,
        status=tasks[-1].status if tasks else "no-task",
        transcript=tasks[-1].text if tasks else "",
        llm_calls=sum(t.llm_calls for t in tasks), llm_cancelled=sum(t.llm_cancelled for t in tasks),
        cost=sum(t.cost for t in tasks), throttle_ms=sum(t.throttle_ms for t in tasks), ttft_first=ttfts[0] if ttfts else None, ttfts=ttfts,
        stale_prevented=sum(t.stale_actions for t in tasks), n_tasks=len(tasks),
        clicks=[(c["label"], round(c["t"] - speech_end)) for c in clicks],
    )
    return res


PACE_SLOTS = int(os.environ.get("BLINKER_PACE_SLOTS", "4"))


async def pace(model) -> None:
    """Free-tier backends: wait between trials until a trial's worth of requests is free, so the quota
    never stalls a request inside a timed trial. Time spent here is outside every measurement."""
    thr = getattr(model, "throttle", None)
    if thr is None:
        return
    d = thr.delay(3000, slots=min(PACE_SLOTS, int(thr.rpm)))
    if d == float("inf"):
        raise SystemExit(f"daily request quota used up: {thr.status()}")
    if d > 0.05:
        print(f"  (quota pacing: waiting {d:.1f}s for free slots)", flush=True)
        await asyncio.sleep(d + 0.05)


async def idle_experiment(h: Helper, arena: Arena, model, seconds: float) -> dict:
    """Continuous awareness without burning credits: animate the screen, say nothing, count model calls."""
    tel = Telemetry()
    agent = Agent(h, model, AgentConfig(name="idle", warm=False), tel)
    await agent.start()
    arena.send("reset")
    await asyncio.sleep(0.5)
    f0, s0, n0, e0 = agent.frames, agent.snapshots, agent.noise_skipped, agent.epoch
    stats0 = await h.call("capture_stats")
    await asyncio.sleep(seconds)
    stats1 = await h.call("capture_stats")
    out = {
        "seconds": seconds,
        "frames_delivered": stats1["delivered"] - stats0["delivered"],
        "frames_with_new_pixels": stats1["complete"] - stats0["complete"],
        "frames_announced": agent.frames - f0,
        "noise_skipped": agent.noise_skipped - n0,
        "ax_snapshots": agent.snapshots - s0,
        "ui_changes": agent.epoch - e0,
        "llm_calls": tel.counters.get("llm_calls", 0),
    }
    await agent.stop()
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--rungs", default=",".join(RUNGS))
    ap.add_argument("--tasks", default=",".join(t.id for t in TASKS))
    ap.add_argument("--model", choices=["anthropic", "gemini", "sim"], default=None)
    ap.add_argument("--idle", type=float, default=20.0)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    load_env()
    if not all(os.path.exists(path_for(t.id)) for t in TASKS):
        make_audio()
    rungs = [r.strip() for r in args.rungs.split(",")]
    tasks = [t for t in TASKS if t.id in args.tasks.split(",")]
    model = make_model(args.model)
    run_dir = args.out or os.path.join(RUNS, time.strftime("%Y%m%d-%H%M%S") + f"-{model.name}")
    os.makedirs(run_dir, exist_ok=True)
    print(f"model={model.name} ({getattr(model, 'model', '')})  run={run_dir}")
    thr = getattr(model, "throttle", None)
    if thr is not None:
        est = len(rungs) * len(tasks) * args.reps * 3
        st = thr.status()
        print(f"quota: {st['rpm']:.0f}/min, {st['today']}/{st['rpd']:.0f} used today; this run needs roughly {est} requests"
              f" and takes at least {est / st['rpm']:.0f} min because of the per-minute limit")
        if st["today"] + est > st["rpd"]:
            print("  ! may hit the daily cap: use --rungs/--reps to shorten the run")

    h = Helper()
    await h.start()
    perms = await h.call("perms")
    assert perms["accessibility"] and perms["screen"], f"grant Blinker permissions first: {perms}"
    arena = Arena()
    await arena.start()
    await asyncio.wait_for(arena.ready.wait(), 10)
    await h.call("capture_start", fps=30, width=1440)
    await h.call("overlay", on=True)
    print("speech:", await h.call("listen_prepare", timeout=600))
    await h.call("listen_start", source="pump")
    await asyncio.sleep(1.0)

    results = []
    arena_restarts = 0
    meta = {"model": getattr(model, "model", model.name), "kind": model.name, "reps": args.reps,
            "rungs": {r: RUNGS[r][0] for r in rungs}, "tasks": {t.id: t.say for t in tasks},
            "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(os.path.join(run_dir, "trials.jsonl"), "w") as fout:
        for r in rungs:
            desc, cfg = RUNGS[r]
            tel = Telemetry()
            agent = Agent(h, model, cfg, tel)
            agent.macros = MacroCache(path=os.path.join(run_dir, f"macros-{r}.json"), enabled=cfg.macros)
            agent.macros.clear()
            await agent.start()
            print(f"\n== {r}: {desc}")
            for rep in range(args.reps):
                for task in tasks:
                    for attempt in range(3):
                        if arena.proc is None or arena.proc.returncode is not None:
                            print("  ! test app died; restarting it and repeating the trial")
                            arena_restarts += 1
                            arena = Arena()
                            await arena.start()
                            await asyncio.wait_for(arena.ready.wait(), 10)
                            await asyncio.sleep(0.5)
                        await pace(model)
                        res = await run_trial(h, arena, agent, task)
                        if arena.proc.returncode is None:
                            break
                    res.update(rung=r, rep=rep)
                    results.append(res)
                    fout.write(json.dumps(res) + "\n")
                    fout.flush()
                    lat = res["first_correct_ms"]
                    print(f"  {task.id:10s} rep{rep} {'OK ' if res['success'] else 'FAIL'} "
                          f"first={'—' if lat is None else round(lat):>6} commit={res['commit_ms'] and round(res['commit_ms'])} "
                          f"via={res['via']} calls={res['llm_calls']} stale={res['stale_prevented']} clicks={res['clicks']}"
                          + (f" throttled={res['throttle_ms']:.0f}ms" if res.get("throttle_ms", 0) > 1 else ""))
            tel.dump(os.path.join(run_dir, f"telemetry-{r}.jsonl"))
            await agent.stop()
        idle = await idle_experiment(h, arena, model, args.idle) if args.idle > 0 else {}
    meta["idle"] = idle
    meta["summary"] = summarize(results)
    meta["arena_restarts"] = arena_restarts
    if getattr(model, "throttle", None) is not None:
        meta["quota"] = model.throttle.status()
        meta["throttle_ms_in_trials"] = sum(x.get("throttle_ms", 0) for x in results)
    json.dump(meta, open(os.path.join(run_dir, "summary.json"), "w"), indent=1, default=str)
    print("\nidle:", idle)
    print_summary(meta["summary"])
    await arena.close()
    await h.close()
    if hasattr(model, "close"):
        await model.close()


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summarize(results: list[dict]) -> dict:
    out: dict = {}
    for r in sorted({x["rung"] for x in results}):
        rs = [x for x in results if x["rung"] == r]
        lat = [x["first_correct_ms"] for x in rs if x["success"] and x["first_correct_ms"] is not None]
        comp = [x["complete_ms"] for x in rs if x["complete_ms"] is not None]
        out[r] = {
            "n": len(rs), "success_rate": sum(x["success"] for x in rs) / len(rs),
            "p50_first_ms": pct(lat, 0.5), "p95_first_ms": pct(lat, 0.95), "mean_first_ms": statistics.mean(lat) if lat else None,
            "p50_complete_ms": pct(comp, 0.5), "p50_commit_ms": pct([x["commit_ms"] for x in rs if x["commit_ms"] is not None], 0.5),
            "p50_ttft_ms": pct([x["ttft_first"] for x in rs if x["ttft_first"]], 0.5),
            "wrong_clicks": sum(len(x["wrong_clicks"]) for x in rs),
            "stale_prevented": sum(x["stale_prevented"] for x in rs),
            "llm_calls_per_task": statistics.mean(x["llm_calls"] for x in rs),
            "cancelled_calls": sum(x["llm_cancelled"] for x in rs),
            "cost_per_task": statistics.mean(x["cost"] for x in rs),
            "sub_1s_rate": sum(1 for x in rs if x["success"] and x["first_correct_ms"] is not None and x["first_correct_ms"] < 1000) / len(rs),
            "per_task": {t: {"success": sum(x["success"] for x in rs if x["task"] == t),
                             "n": sum(1 for x in rs if x["task"] == t),
                             "p50_first_ms": pct([x["first_correct_ms"] for x in rs if x["task"] == t and x["success"]], 0.5)}
                         for t in sorted({x["task"] for x in rs})},
        }
    return out


def print_summary(s: dict) -> None:
    print(f"\n{'rung':5s} {'success':>8s} {'p50 ms':>8s} {'p95 ms':>8s} {'<1s':>6s} {'commit':>7s} {'ttft':>6s} {'wrong':>6s} {'calls':>6s} {'$/task':>9s}")
    for r, v in s.items():
        f = lambda x: "—" if x is None else f"{x:.0f}"  # noqa: E731
        print(f"{r:5s} {v['success_rate']:8.0%} {f(v['p50_first_ms']):>8s} {f(v['p95_first_ms']):>8s} {v['sub_1s_rate']:6.0%} "
              f"{f(v['p50_commit_ms']):>7s} {f(v['p50_ttft_ms']):>6s} {v['wrong_clicks']:6d} {v['llm_calls_per_task']:6.2f} {v['cost_per_task']:9.6f}")


if __name__ == "__main__":
    asyncio.run(main())
