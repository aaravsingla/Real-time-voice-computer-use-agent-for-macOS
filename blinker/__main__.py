"""Live mode: microphone in, real screen out, HUD at http://127.0.0.1:8765/

    python -m blinker                 # full Blinker
    python -m blinker --traditional   # the sequential baseline, for side-by-side feel
"""
from __future__ import annotations

import argparse
import asyncio
import os
import webbrowser

from .agent import Agent, AgentConfig
from .env import load_env
from .helper import Helper
from .hud import HUD
from .model import make_model
from .telemetry import Telemetry


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--traditional", action="store_true")
    ap.add_argument("--model", choices=["anthropic", "gemini", "sim"], default=None)
    ap.add_argument("--no-mic", action="store_true", help="typed commands only (HUD input box)")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    load_env()

    cfg = AgentConfig.traditional() if args.traditional else AgentConfig()
    tel = Telemetry()
    h = Helper()
    await h.start()
    perms = await h.call("perms", prompt=True)
    if not (perms["accessibility"] and perms["screen"]):
        print("Blinker needs Accessibility and Screen Recording: System Settings → Privacy & Security → "
              "enable 'Blinker' in both, then run again.", perms)
    await h.call("capture_start", fps=30, width=1440)
    await h.call("overlay", on=True)
    model = make_model(args.model)
    print(f"model: {model.name}")
    agent = Agent(h, model, cfg, tel)
    await agent.start()
    hud = HUD(tel, agent)
    url = await hud.start()
    print(f"HUD: {url}")
    if not args.no_browser:
        webbrowser.open(url)
    if not args.no_mic:
        r = await h.call("listen_prepare", locale="en-US", timeout=300)
        print("speech:", r)
        await h.call("listen_start", source="mic", timeout=30)
        print("listening… speak a command (Ctrl-C to quit)")
    try:
        await asyncio.Event().wait()
    finally:
        await agent.stop()
        await h.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
