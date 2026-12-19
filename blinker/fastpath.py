"""Zero-inference fast paths: reflexes (deterministic commands) and a macro cache (learned plans).

Both produce ordinary actions that go through the same executor validation as model output, so a
wrong guess is dropped as stale and falls back to the model instead of clicking the wrong thing.
"""
from __future__ import annotations

import json
import os
import re

CORRECTION = re.compile(r"\b(no|wait|actually|instead|scratch that|i mean|never ?mind|not)\b")
FILLER = re.compile(r"\b(please|the|a|an|button|now|for me|can you|could you|just|um|uh|okay|ok)\b")


def clean(text: str) -> str:
    """Strip recognizer artifacts (leading '...', stray commas) but keep the words and casing."""
    t = re.sub(r"^[\s.,;:!?…-]+", "", text or "")
    t = re.sub(r"\s+([.,;:!?])", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def norm(text: str) -> str:
    t = text.lower()
    t = re.sub(r"[^\w\s']", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _strip(text: str) -> str:
    return re.sub(r"\s+", " ", FILLER.sub(" ", text)).strip()


def _find(snap, phrase: str, roles: tuple[str, ...]) -> dict | None:
    phrase = phrase.strip()
    if not phrase:
        return None
    cands = [e for e in snap.elements if e["role"] in roles and not e.get("disabled")]
    exact = [e for e in cands if norm(e["label"]) == phrase]
    if len(exact) == 1:
        return exact[0]
    return None


def reflex(text: str, snap) -> list[dict] | None:
    """Return a full plan (ending in done) for unambiguous commands, else None."""
    t = norm(text)
    if not t or CORRECTION.search(t) or " and " in f" {t} " or " then " in f" {t} ":
        return None  # corrections and compound requests go to the model
    s = _strip(t)
    m = re.fullmatch(r"(?:scroll|go) (up|down)(?: a bit| a lot)?", s)
    if m:
        dy = 5 if m.group(1) == "down" else -5
        return [{"a": "scroll", "dy": dy}, {"a": "done"}]
    keymap = {"go back": "cmd+[", "go forward": "cmd+]", "close tab": "cmd+w", "new tab": "cmd+t",
              "close window": "cmd+w", "undo": "cmd+z", "redo": "cmd+shift+z", "copy": "cmd+c",
              "paste": "cmd+v", "select all": "cmd+a", "press escape": "escape", "press enter": "return",
              "press return": "return", "escape": "escape", "save file": "cmd+s"}
    if s in keymap:
        return [{"a": "key", "k": keymap[s]}, {"a": "done"}]
    m = re.fullmatch(r"(?:open|launch|start|switch to) ([\w ]+?)(?: app)?", s)
    if m and snap is not None and not _find(snap, m.group(1), ("AXButton",)):
        return [{"a": "open", "app": m.group(1).strip()}, {"a": "done"}]
    if snap is None:
        return None
    m = re.fullmatch(r"(?:click|press|hit|tap|select|choose)(?: on)? (.+)", s)
    if m:
        e = _find(snap, m.group(1), ("AXButton", "AXLink", "AXMenuItem", "AXRadioButton", "AXTab", "AXCheckBox",
                                     "AXPopUpButton", "AXMenuButton", "AXCell"))
        if e:
            return [{"a": "click", "id": e["id"], "l": e["label"]}, {"a": "done"}]
    m = re.fullmatch(r"(check|uncheck|tick|untick|turn on|turn off|enable|disable) (.+)", s)
    if m:
        e = _find(snap, m.group(2), ("AXCheckBox", "AXSwitch"))
        if e:
            want = m.group(1) in ("check", "tick", "turn on", "enable")
            on = str(e.get("value")) in ("1", "True")
            return ([{"a": "click", "id": e["id"], "l": e["label"]}] if want != on else []) + [{"a": "done"}]
    return None


class MacroCache:
    """(app, normalized utterance) -> the plan that worked last time. Replayed through validation."""

    def __init__(self, path: str | None = None, enabled: bool = True) -> None:
        self.path = path or os.path.expanduser("~/.blinker/macros.json")
        self.enabled = enabled
        self.data: dict[str, list[dict]] = {}
        if enabled and os.path.exists(self.path):
            try:
                self.data = json.load(open(self.path))
            except Exception:
                self.data = {}

    @staticmethod
    def key(app: str, text: str) -> str:
        return f"{app}::{norm(text)}"

    def get(self, app: str, text: str) -> list[dict] | None:
        return self.data.get(self.key(app, text)) if self.enabled else None

    def put(self, app: str, text: str, plan: list[dict]) -> None:
        if not self.enabled or not plan:
            return
        self.data[self.key(app, text)] = plan
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(self.data, f, indent=1)

    def clear(self) -> None:
        self.data = {}
        if os.path.exists(self.path):
            os.remove(self.path)


def merge_final(partial: str, final: str) -> str:
    """Combine the live partial transcript with a (possibly forced) final for the same audio.

    Forced finals can come back as just the tail of the sentence (", .. in the message box and send it")
    or as junk. Keep the partial when the final adds nothing; when the final looks like a tail, splice it
    onto the partial's head instead of throwing the head away."""
    pw, fw = norm(partial).split(), norm(final).split()
    if not fw:
        return partial
    if not pw:
        return final
    if " ".join(fw) in " ".join(pw):
        return partial
    if len(fw) >= len(pw):
        return final
    # Tail-only final: align its first words that also occur in the partial, keep the partial's head.
    for i, w in enumerate(fw[:3]):
        for k in range(len(pw) - 1, -1, -1):
            if pw[k] == w and k - i > 0:
                head = partial.split()[: k - i]
                return " ".join(head + [final.strip(" ,.")]).strip()
    return final
