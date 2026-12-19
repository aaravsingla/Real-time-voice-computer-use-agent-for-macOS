"""Model layer: prompt, incremental command parser, Anthropic streaming client, and an offline simulator.
(The Gemini backend lives in gemini.py.)

The model emits JSON Lines. Each line is an action, and the executor runs it the moment its closing
brace streams in, while the model is still generating the next one.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
from dataclasses import dataclass, field
from typing import AsyncIterator

from .clock import now_ms

MODEL_ID = os.environ.get("BLINKER_MODEL", "claude-haiku-5-5")

# $ per million tokens (Claude Haiku 5.5, first-party API, prompts < 100K tokens).
PRICES = {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125}

SYSTEM_AX = """You are Blinker, a real-time computer-use agent that operates a Mac for the user by voice.
Latency matters more than prose: you never explain, you only act.

OUTPUT FORMAT
Output ONLY JSON Lines: one JSON object per line, no markdown, no commentary. Each line is executed
the instant it is complete, while you are still writing the next line, so put the most urgent action first.

ACTIONS
{"a":"click","id":"<element id>","l":"<element label>"}           click an element
{"a":"double","id":"<element id>","l":"<element label>"}          double-click
{"a":"type","id":"<field id>","l":"<field label>","text":"...","enter":false}
                                                                    focus a field, replace its contents, type
{"a":"key","k":"cmd+s"}                                            key press / shortcut (return, escape, tab, cmd+w ...)
{"a":"scroll","dy":5}                                              scroll; positive dy scrolls down, negative up
{"a":"open","app":"Safari"}                                        launch / switch to an application
{"a":"wait"}                                                       stop here; you will be called again with a fresh screen
{"a":"done"}                                                       the user's request is fully satisfied
{"a":"ask","q":"..."}                                              the request is ambiguous or impossible; ask briefly

RULES
1. Elements come from the SCREEN listing: `<id> <role> "<label>" [state] @x,y`. Always copy both the id and
   the exact label. The label is checked at execution time; if it no longer matches, the action is dropped
   and you will be re-asked with a fresh screen. Never invent ids.
2. Coordinates in the listing are only for spatial reasoning ("the button on the right"). Do not output
   coordinates when an element id exists.
3. The user speaks naturally and may correct themselves mid-sentence ("click save... no, cancel").
   Always follow the LAST instruction; ignore the parts they retracted.
4. Emit every action you can already determine from the current screen, in order, then {"a":"done"} if the
   request will be complete after them. Only use {"a":"wait"} when the next step depends on something that
   is not yet on screen (a dialog that will open, a page that will load).
5. If a dialog, alert or sheet is blocking the window, deal with it first (usually dismiss/close/cancel it),
   then continue with the user's request.
6. For a text field, "type" replaces the current contents. Set "enter":true only if the user asked to submit
   with return. To send a message, type it and then click the Send button.
7. If PREVIOUS ACTIONS shows something already succeeded, do not repeat it. If it shows an action was dropped
   as stale, re-target using the fresh screen.
8. If USER SAID is marked (partial), the user may still be talking. Act on what is clearly intended so far.
9. Be literal with button names: "save" means the element labelled Save, not Export or Share.
10. If nothing needs doing, output {"a":"done"}.

EXAMPLES
USER SAID: "archive this"   SCREEN has  k2a button "Archive" @180,92
{"a":"click","id":"k2a","l":"Archive"}
{"a":"done"}

USER SAID: "write see you at five in the message and send it"
SCREEN has  m7q field "Message body" @370,256  and  s9d button "Send" @780,92
{"a":"type","id":"m7q","l":"Message body","text":"see you at five","enter":false}
{"a":"click","id":"s9d","l":"Send"}
{"a":"done"}

USER SAID: "hit refresh no wait snooze it"   SCREEN has  r3b button "Refresh" and  z4n button "Snooze"
{"a":"click","id":"z4n","l":"Snooze"}
{"a":"done"}

USER SAID: "turn on notify me"   SCREEN has  n8c checkbox "Notify me" [off]
{"a":"click","id":"n8c","l":"Notify me"}
{"a":"done"}

USER SAID: "open settings"   SCREEN has a dialog  d1x button "Dismiss"  covering the window, and  t5k button "Settings"
{"a":"click","id":"d1x","l":"Dismiss"}
{"a":"click","id":"t5k","l":"Settings"}
{"a":"done"}
"""

SYSTEM_VISION = """You are a computer-use agent that operates a Mac for the user.
You receive a screenshot and the user's request. Respond with JSON Lines only, one action per line.

ACTIONS
{"a":"click","x":<int>,"y":<int>,"l":"<what you are clicking>"}     x,y are pixel coordinates in the screenshot
{"a":"type","x":<int>,"y":<int>,"l":"<field>","text":"...","enter":false}  click a field, replace its text, type
{"a":"key","k":"cmd+s"}
{"a":"scroll","dy":5}
{"a":"wait"}      stop; you will get a new screenshot
{"a":"done"}      the request is complete

RULES
- Coordinates must point at the centre of the target in the screenshot you were given.
- If the user corrects themselves mid-sentence, follow the last instruction.
- If a dialog is blocking, dismiss it first.
- Emit all actions you can determine now, then {"a":"done"} if the request will be complete.
- For a text field, "type" replaces its contents. To send a message, type it and then click the Send button.
- If PREVIOUS ACTIONS shows something already succeeded, do not repeat it; continue with the next step,
  or output {"a":"done"} if the request is complete.
- Be literal with button names: "save" means the element labelled Save.
- Output nothing except JSON Lines.

EXAMPLES
USER SAID: "click save"
{"a":"click","x":412,"y":188,"l":"Save button"}
{"a":"done"}

USER SAID: "write see you at five in the message and send it"
{"a":"type","x":370,"y":256,"l":"Message body","text":"see you at five","enter":false}
{"a":"click","x":780,"y":92,"l":"Send button"}
{"a":"done"}
"""


class CommandParser:
    """Incremental JSON-object extractor. Feed it text deltas; get complete objects as soon as they close."""

    def __init__(self) -> None:
        self.buf = ""
        self.depth = 0
        self.in_str = False
        self.esc = False
        self.start = -1
        self.pos = 0

    def feed(self, text: str) -> list[dict]:
        out = []
        self.buf += text
        while self.pos < len(self.buf):
            ch = self.buf[self.pos]
            if self.in_str:
                if self.esc:
                    self.esc = False
                elif ch == "\\":
                    self.esc = True
                elif ch == '"':
                    self.in_str = False
            elif ch == '"' and self.depth > 0:
                self.in_str = True
            elif ch == "{":
                if self.depth == 0:
                    self.start = self.pos
                self.depth += 1
            elif ch == "}" and self.depth > 0:
                self.depth -= 1
                if self.depth == 0:
                    try:
                        obj = json.loads(self.buf[self.start:self.pos + 1])
                        if isinstance(obj, dict):
                            out.append(obj)
                    except json.JSONDecodeError:
                        pass
                    self.buf = self.buf[self.pos + 1:]
                    self.pos = -1
            self.pos += 1
        return out


@dataclass
class StreamStats:
    t_start: float = 0.0
    t_first_token: float | None = None
    t_end: float | None = None
    usage: dict = field(default_factory=dict)
    text: str = ""
    cancelled: bool = False
    error: str | None = None
    throttle_ms: float = 0.0              # time spent waiting for a free-tier quota slot (Gemini)
    prices: dict | None = None            # $ per 1M tokens for this backend; None = PRICES

    @property
    def ttft(self) -> float | None:
        return None if self.t_first_token is None else self.t_first_token - self.t_start

    def cost(self) -> float:
        u, P = self.usage, self.prices or PRICES
        return (u.get("input_tokens", 0) * P["input"] + u.get("output_tokens", 0) * P["output"]
                + u.get("cache_read_input_tokens", 0) * P["cache_read"]
                + u.get("cache_creation_input_tokens", 0) * P["cache_write"]) / 1e6


def build_user_content(screen_text: str | None, utterance: str, partial: bool, history: list[str],
                       jpeg_b64: str | None = None) -> list[dict]:
    parts: list[dict] = []
    if jpeg_b64:
        parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": jpeg_b64}})
    txt = []
    if screen_text:
        txt.append("SCREEN\n" + screen_text)
    if history:
        txt.append("PREVIOUS ACTIONS (this request; lines starting with ok have ALREADY been performed, "
                   "do not repeat them. If they complete the request, output only {\"a\":\"done\"})\n"
                   + "\n".join(history[-12:]))
    txt.append(f'USER SAID{" (partial)" if partial else ""}: "{utterance}"')
    parts.append({"type": "text", "text": "\n\n".join(txt)})
    return parts


class AnthropicModel:
    name = "anthropic"

    def __init__(self, model: str = MODEL_ID, cache: bool = True) -> None:
        import anthropic  # local import so the simulator works without credentials
        key = os.environ.get("BLINKER_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
        base = os.environ.get("BLINKER_BASE_URL", "https://api.anthropic.com")
        self.client = anthropic.AsyncAnthropic(api_key=key, base_url=base, max_retries=1, timeout=30.0)
        self.model = model
        self.cache = cache

    def _system(self, system: str) -> list[dict]:
        block: dict = {"type": "text", "text": system}
        if self.cache:
            block["cache_control"] = {"type": "ephemeral"}
        return [block]

    async def warm(self, system: str) -> dict:
        """Open the TLS connection and write the system prompt into the prompt cache."""
        t0 = now_ms()
        try:
            r = await self.client.messages.create(
                model=self.model, max_tokens=1, system=self._system(system),
                messages=[{"role": "user", "content": "ping"}],
                thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}})
            return {"ms": now_ms() - t0, "usage": r.usage.model_dump() if r.usage else {}}
        except Exception as e:
            return {"ms": now_ms() - t0, "error": repr(e)}

    async def stream(self, system: str, content: list[dict], stats: StreamStats,
                     max_tokens: int = 400, speculative: bool = False) -> AsyncIterator[tuple[dict, float]]:
        parser = CommandParser()
        stats.t_start = now_ms()
        async with self.client.messages.stream(
            model=self.model, max_tokens=max_tokens, system=self._system(system),
            messages=[{"role": "user", "content": content}],
            thinking={"type": "disabled"}, extra_body={"output_config": {"effort": "low"}},
        ) as s:
            async for ev in s:
                if ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                    t = now_ms()
                    if stats.t_first_token is None:
                        stats.t_first_token = t
                    stats.text += ev.delta.text
                    for cmd in parser.feed(ev.delta.text):
                        yield cmd, now_ms()
            final = await s.get_final_message()
            stats.usage = final.usage.model_dump() if final.usage else {}
        stats.t_end = now_ms()


class SimModel:
    """OFFLINE STAND-IN, used only to exercise the pipeline without credentials. It is never used for
    reported numbers. Latency is sampled from a configurable distribution; 'reasoning' is keyword matching."""

    name = "sim"

    def __init__(self, ttft_ms: float = 420, ms_per_token: float = 6, image_ttft_ms: float = 900) -> None:
        self.ttft_ms, self.ms_per_token, self.image_ttft_ms = ttft_ms, ms_per_token, image_ttft_ms

    async def warm(self, system: str) -> dict:
        return {"ms": 0, "sim": True}

    async def stream(self, system: str, content: list[dict], stats: StreamStats,
                     max_tokens: int = 400, speculative: bool = False) -> AsyncIterator[tuple[dict, float]]:
        stats.t_start = now_ms()
        has_img = any(p["type"] == "image" for p in content)
        text = next(p["text"] for p in content if p["type"] == "text")
        utter = re.search(r'USER SAID[^:]*: "(.*)"', text)
        said = (utter.group(1) if utter else "").lower()
        elems = re.findall(r'^(\w+) (\w+) "([^"]*)".*@(\d+),(\d+)$', text, re.M)
        # follow the last instruction after a correction marker
        for marker in (" no wait ", " no actually ", " actually ", " no, ", " no "):
            if marker in f" {said} ":
                said = f" {said} ".split(marker)[-1]
        cmds: list[dict] = []
        dismiss = [e for e in elems if e[2] == "Dismiss"]
        prev = text.split("PREVIOUS ACTIONS")[-1] if "PREVIOUS ACTIONS" in text else ""
        succeeded = {l.lower() for l in re.findall(r'^ok \w+ "([^"]*)"', prev, re.M)}
        hl = prev.splitlines()
        occl = max((i for i, l in enumerate(hl) if "occluded" in l), default=-1)
        dism = max((i for i, l in enumerate(hl) if l.startswith('ok click "Dismiss"')), default=-1)
        if dismiss and (occl > dism or "dialog" in said):
            cmds = [{"a": "click", "id": dismiss[0][0], "l": "Dismiss"}, {"a": "wait"}]
        else:
            m = re.search(r"(?:type|enter|write|put) (.+?) in(?:to)? the (\w+)", said)
            if m:
                field = next((e for e in elems if m.group(2) in e[2].lower() and e[1] in ("field", "textarea")), None)
                if field and field[2].lower() not in succeeded:
                    cmds.append({"a": "type", "id": field[0], "l": field[2], "text": m.group(1), "enter": False})
            for eid, role, label, x, y in elems:
                if label and label.lower() in said and role in ("button", "checkbox") and label != "Dismiss":
                    if label.lower() not in succeeded:
                        cmds.append({"a": "click", "id": eid, "l": label})
                    break
            if " send" in f" {said}" and m and not any(c.get("l") == "Send" for c in cmds) and "send" not in succeeded:
                send = next((e for e in elems if e[2] == "Send"), None)
                if send:
                    cmds.append({"a": "click", "id": send[0], "l": "Send"})
            cmds.append({"a": "done"})
        await asyncio.sleep(random.lognormvariate(0, 0.18) * (self.image_ttft_ms if has_img else self.ttft_ms) / 1000)
        stats.t_first_token = now_ms()
        for c in cmds:
            s = json.dumps(c)
            await asyncio.sleep(len(s) / 3.5 * self.ms_per_token / 1000)
            stats.text += s + "\n"
            yield c, now_ms()
        stats.usage = {"input_tokens": len(text) // 4, "output_tokens": len(stats.text) // 4}
        stats.t_end = now_ms()


MODEL_KINDS = ["anthropic", "gemini", "sim"]


def make_model(kind: str | None = None):
    """Pick a backend: explicit kind, else BLINKER_MODEL_KIND, else whichever API key is present, else sim."""
    if not kind:
        kind = os.environ.get("BLINKER_MODEL_KIND")
    if not kind:
        if os.environ.get("BLINKER_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"):
            kind = "anthropic"
        elif os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            kind = "gemini"
        else:
            kind = "sim"
    if kind == "anthropic":
        return AnthropicModel()
    if kind == "gemini":
        from .gemini import GeminiModel
        return GeminiModel()
    return SimModel()
