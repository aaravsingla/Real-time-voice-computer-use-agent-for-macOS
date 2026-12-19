"""Turn a benchmark run into a Markdown report.

    python -m bench.report                      # latest run
    python -m bench.report bench/runs/<run>     # a specific run

Writes <run>/report.md. Runs made with the offline SimModel are stamped as pipeline checks: their
model latencies are synthetic, so only the non-model parts (endpointing, perception, execution,
safety) carry meaning.
"""
from __future__ import annotations

import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def bar(v: float | None, scale: float, width: int = 28) -> str:
    if v is None:
        return ""
    n = max(1, round(min(v, scale) / scale * width))
    return "█" * n + (" ▸" if v > scale else "")


def ms(v: float | None) -> str:
    return "—" if v is None else f"{v:,.0f}"


def main() -> None:
    run = sys.argv[1] if len(sys.argv) > 1 else sorted(
        d for d in glob.glob(os.path.join(HERE, "runs", "*")) if os.path.isdir(d))[-1]
    meta = json.load(open(os.path.join(run, "summary.json")))
    trials = [json.loads(l) for l in open(os.path.join(run, "trials.jsonl"))]
    s = meta["summary"]
    sim = meta.get("kind") == "sim"
    L = []
    L.append(f"# Blinker benchmark · {meta['model']} · {meta['started']}\n")
    if sim:
        L.append("> **Pipeline check with the simulated model.** Model latency here is synthetic (lognormal, "
                 "~420 ms TTFT). Endpointing, perception, grounding, execution and safety numbers are real; "
                 "success on `compose` and `modal` is limited by the simulator, not the agent.\n")
    if meta.get("quota"):
        q = meta["quota"]
        L.append(f"> **Free-tier model.** Requests were paced to the quota ({q['rpm']:.0f}/min) between trials, outside "
                 f"every measurement. Time requests spent waiting for quota inside trials: "
                 f"{meta.get('throttle_ms_in_trials', 0):.0f} ms in total; speculative requests skipped for quota: "
                 f"{q['skipped']}; 429 responses: {q['rate_limited']}. Cost columns are $0 on the free tier.\n")
    L.append(f"{meta['reps']} repetitions × {len(meta['tasks'])} tasks per rung. Latency = end of speech "
             "(sample-accurate, from the audio pump) → the Arena app's own click handler.\n")

    L.append("## End of speech → first correct action (p50)\n")
    L.append("```")
    for r, v in s.items():
        L.append(f"{r}  {bar(v['p50_first_ms'], 2500)} {ms(v['p50_first_ms'])} ms")
    L.append("```\n")

    L.append("| rung | what it adds | success | p50 ms | p95 ms | < 1 s | commit p50 | TTFT p50 | wrong clicks "
             "| stale blocked | calls/task | $/task |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r, v in s.items():
        L.append(f"| {r} | {meta['rungs'][r]} | {v['success_rate']:.0%} | {ms(v['p50_first_ms'])} | "
                 f"{ms(v['p95_first_ms'])} | {v['sub_1s_rate']:.0%} | {ms(v['p50_commit_ms'])} | "
                 f"{ms(v['p50_ttft_ms'])} | {v['wrong_clicks']} | {v['stale_prevented']} | "
                 f"{v['llm_calls_per_task']:.2f} | {v['cost_per_task']:.6f} |")
    L.append("")

    tasks = list(meta["tasks"])
    L.append("## Per task (successes / trials, p50 ms)\n")
    L.append("| task | utterance | " + " | ".join(s) + " |")
    L.append("|---|---|" + "---|" * len(s))
    for t in tasks:
        cells = []
        for r, v in s.items():
            pt = v["per_task"].get(t, {})
            cells.append(f"{pt.get('success', 0)}/{pt.get('n', 0)} · {ms(pt.get('p50_first_ms'))}")
        L.append(f"| {t} | “{meta['tasks'][t]}” | " + " | ".join(cells) + " |")
    L.append("")

    via: dict[str, dict[str, int]] = {}
    for tr in trials:
        via.setdefault(tr["rung"], {}).setdefault(tr.get("via") or "none", 0)
        via[tr["rung"]][tr.get("via") or "none"] += 1
    L.append("## Which path answered\n")
    for r, d in via.items():
        L.append(f"- **{r}**: " + ", ".join(f"{k} {n}" for k, n in sorted(d.items(), key=lambda x: -x[1])))
    L.append("")

    if meta.get("idle"):
        i = meta["idle"]
        L.append("## Idle awareness\n")
        L.append(f"Arena on screen with a 60 FPS animation, nobody speaking, {i['seconds']:.0f} s:\n")
        L.append("```")
        top = max(i["frames_delivered"], 1)
        for k, label in [("frames_delivered", "frames captured"), ("frames_announced", "frames with changed pixels"),
                         (None, "not learned noise"), ("ax_snapshots", "AX snapshots"),
                         ("ui_changes", "UI changes"), ("llm_calls", "model calls")]:
            v = i["frames_announced"] - i["noise_skipped"] if k is None else i[k]
            L.append(f"{label:28s} {bar(v, top, 40) if v else '':41s} {v}")
        L.append("```\n")

    sweeps = sorted(glob.glob(os.path.join(HERE, "runs", "*-endpoint-sweep.json")))
    if sweeps:
        rows = json.load(open(sweeps[-1]))
        eps = sorted({r["endpoint_ms"] for r in rows})
        pauses = sorted({r["pause_ms"] for r in rows if r["pause_ms"] is not None})
        L.append("## Endpointing trade-off (real recognizer, model-independent)\n")
        L.append("“click refresh … *pause* … actually click archive”. *early* = first commit lacked the correction; "
                 "*fixed* = speech resumed after the commit, barge-in re-opened the utterance, dropped any queued actions and the final commit had the correction. An action that already ran in the gap is not undone.\n")
        L.append("| silence threshold | commit after plain command | " + " | ".join(f"pause {p} ms" for p in pauses) + " |")
        L.append("|---|---|" + "---|" * len(pauses))
        for ep in eps:
            ctl = [r["commit_ms"] for r in rows if r["endpoint_ms"] == ep and r["pause_ms"] is None and r["commit_ms"]]
            cells = []
            for p in pauses:
                rs = [r for r in rows if r["endpoint_ms"] == ep and r["pause_ms"] == p]
                e = sum(r["premature"] for r in rs)
                f = sum(r.get("recovered", False) for r in rs)
                cells.append("ok" if not e else f"{e}/{len(rs)} early, {f} fixed")
            L.append(f"| {ep} ms | {ms(sum(ctl) / len(ctl)) if ctl else '—'} ms | " + " | ".join(cells) + " |")
        L.append("")

    out = os.path.join(run, "report.md")
    open(out, "w").write("\n".join(L))
    print(out)


if __name__ == "__main__":
    main()
