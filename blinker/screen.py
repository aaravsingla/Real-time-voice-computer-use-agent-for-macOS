"""Screen state: what the agent believes is on screen, and its compact text rendering for the model."""
from __future__ import annotations

from dataclasses import dataclass, field

from .clock import now_ms

ROLE_SHORT = {
    "AXButton": "button", "AXTextField": "field", "AXTextArea": "textarea", "AXCheckBox": "checkbox",
    "AXRadioButton": "radio", "AXPopUpButton": "popup", "AXComboBox": "combo", "AXMenuButton": "menubutton",
    "AXLink": "link", "AXSlider": "slider", "AXMenuItem": "menuitem", "AXStaticText": "text",
    "AXHeading": "heading", "AXImage": "image", "AXSearchField": "search", "AXSecureTextField": "password",
    "AXCell": "cell", "AXRow": "row", "AXTab": "tab", "AXMenuBarItem": "menu", "AXSwitch": "switch",
    "AXDisclosureTriangle": "disclosure", "AXIncrementor": "stepper", "AXDockItem": "dock",
}


@dataclass
class Snapshot:
    epoch: int
    t: float
    app: str
    pid: int
    sig: str
    elements: list[dict]
    ax_ms: float = 0.0
    jpeg: str | None = None
    img: tuple[int, int] | None = None
    display: tuple[float, float] = (0, 0)
    by_id: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_id = {e["id"]: e for e in self.elements}

    @property
    def age_ms(self) -> float:
        return now_ms() - self.t

    def interactive(self) -> list[dict]:
        return [e for e in self.elements if e["role"] not in ("AXStaticText", "AXHeading", "AXImage")]

    def labels(self) -> list[str]:
        return sorted({e["label"] for e in self.elements if e.get("label") and len(e["label"]) < 40})

    def render(self, max_elems: int = 160) -> str:
        """~8-12 tokens per element. Geometry is coarse (centre, points) and only for spatial reasoning:
        the executor never trusts it, it re-resolves the id at click time."""
        lines = [f"APP {self.app}  (screen {int(self.display[0])}x{int(self.display[1])} pt)"]
        last_w = None
        for e in self.elements[:max_elems]:
            if e.get("w") != last_w:
                last_w = e.get("w")
                lines.append("WINDOW" if last_w == 0 else f"WINDOW {last_w} (background/other)")
            x, y, w, h = e["frame"]
            role = ROLE_SHORT.get(e["role"], e["role"].removeprefix("AX").lower())
            s = f'{e["id"]} {role} "{e["label"]}"'
            if "value" in e and e["value"] not in (None, ""):
                v = e["value"]
                if role in ("checkbox", "radio", "switch"):
                    s += " [on]" if str(v) in ("1", "True") else " [off]"
                else:
                    s += f' value="{v[:60]}"'
            if e.get("disabled"):
                s += " [disabled]"
            if e.get("focused"):
                s += " [focused]"
            s += f" @{int(x + w / 2)},{int(y + h / 2)}"
            lines.append(s)
        if len(self.elements) > max_elems:
            lines.append(f"... {len(self.elements) - max_elems} more elements omitted")
        return "\n".join(lines)


def from_reply(r: dict, epoch: int) -> Snapshot:
    d = r.get("display") or [0, 0]
    return Snapshot(epoch=epoch, t=r.get("t") or now_ms(), app=r.get("app", "?"), pid=r.get("pid", 0),
                    sig=r.get("sig", ""), elements=r.get("elements", []), ax_ms=r.get("ax_ms", 0.0),
                    jpeg=r.get("jpeg"), img=tuple(r["img"]) if r.get("img") else None, display=(d[0], d[1]))
