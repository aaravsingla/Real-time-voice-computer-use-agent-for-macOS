"""Benchmark tasks for the Blinker Arena. Each task is spoken (macOS TTS, fed through the real
on-device recognizer in real time) and scored from the arena's own click log."""
from dataclasses import dataclass, field


@dataclass
class Expect:
    label: str
    message_contains: str | None = None   # for Send
    checked: bool | None = None           # for checkboxes


@dataclass
class BenchTask:
    id: str
    say: str
    expect: list[Expect]
    adversary: dict | None = None          # arena command fired at speech_end + adversary_ms
    adversary_ms: float = 0
    note: str = ""
    tags: list[str] = field(default_factory=list)


TASKS = [
    BenchTask("click", "click the save button", [Expect("Save")], tags=["simple"]),
    BenchTask("semantic", "archive this email", [Expect("Archive")], tags=["simple"],
              note="needs language understanding: no 'click' verb"),
    BenchTask("checkbox", "turn on notify me", [Expect("Notify me", checked=True)], tags=["simple"]),
    BenchTask("compose", "enter hello world in the message box and send it",
              [Expect("Send", message_contains="hello world")], tags=["multi-step"]),
    BenchTask("correction", "click refresh, actually click archive", [Expect("Archive")], tags=["intent-change"],
              note="user changes instruction mid-sentence; clicking Refresh is a failure"),
    BenchTask("moving", "click the export button", [Expect("Export")], adversary={"cmd": "shuffle"},
              adversary_ms=150, tags=["ui-change"],
              note="all buttons are shuffled 150 ms after the user stops talking, i.e. while the model is generating"),
    BenchTask("modal", "click reply", [Expect("Dismiss"), Expect("Reply")], adversary={"cmd": "modal",
              "text": "Your session is about to expire"}, adversary_ms=150, tags=["ui-change"],
              note="a dialog covers the window 150 ms after speech ends; the click must not land on it"),
]
