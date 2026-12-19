"""Build the one-page findings site (docs/index.html) from the latest ladder run and endpoint sweep.

    python -m bench.page [bench/runs/<run>]
"""
from __future__ import annotations

import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def latest(pattern: str) -> str | None:
    xs = sorted(glob.glob(os.path.join(HERE, "runs", pattern)))
    return xs[-1] if xs else None


def main() -> None:
    run = sys.argv[1] if len(sys.argv) > 1 else sorted(
        d for d in glob.glob(os.path.join(HERE, "runs", "*")) if os.path.isdir(d))[-1]
    meta = json.load(open(os.path.join(run, "summary.json")))
    trials = [json.loads(l) for l in open(os.path.join(run, "trials.jsonl"))]
    sweep_path = latest("*-endpoint-sweep.json")
    sweep = json.load(open(sweep_path)) if sweep_path else []
    via: dict[str, dict[str, int]] = {}
    for t in trials:
        d = via.setdefault(t["rung"], {})
        d[t.get("via") or "none"] = d.get(t.get("via") or "none", 0) + 1
    data = {
        "model": meta["model"], "sim": meta.get("kind") == "sim", "reps": meta["reps"], "started": meta["started"],
        "rungs": meta["rungs"], "tasks": meta["tasks"], "idle": meta.get("idle") or {},
        "summary": {r: {k: v for k, v in s.items()} for r, s in meta["summary"].items()},
        "via": via,
        "sweep": [{k: r[k] for k in ("endpoint_ms", "pause_ms", "premature", "commit_ms")}
                  | {"recovered": r.get("recovered", False)} for r in sweep],
    }
    tpl = open(os.path.join(HERE, "page_template.html")).read()
    out = os.path.join(ROOT, "docs", "index.html")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    blob = json.dumps(data).replace("</", "<\\/")
    open(out, "w").write(tpl.replace("/*DATA*/null", blob))
    print(out)


if __name__ == "__main__":
    main()
