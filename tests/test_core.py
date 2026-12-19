"""Unit tests for the parts of Blinker that do not need a screen, a microphone or a model."""
import asyncio

from blinker.agent import NoiseMask
from blinker.fastpath import clean, merge_final, norm, reflex
from blinker.model import CommandParser, SimModel, StreamStats, build_user_content
from blinker.screen import Snapshot


def snap(*elems):
    return Snapshot(1, 0, "arena", 1, "sig", [
        {"id": f"e{i}", "role": r, "label": l, "frame": [i * 100, 0, 80, 30], **({"value": v} if v is not None else {})}
        for i, (r, l, v) in enumerate(elems)])


def test_parser_emits_each_command_as_soon_as_it_closes():
    p = CommandParser()
    stream = '{"a":"type","text":"he said {hi} \\"x\\""}\n{"a":"click","id":"k2a","l":"Save"}\n{"a":"do'
    got = []
    for ch in stream:
        got += p.feed(ch)
    assert got == [{"a": "type", "text": 'he said {hi} "x"'}, {"a": "click", "id": "k2a", "l": "Save"}]
    assert p.feed('ne"}') == [{"a": "done"}]


def test_parser_ignores_prose_and_fences():
    p = CommandParser()
    assert p.feed('```json\nsure! {"a":"done"} ok```') == [{"a": "done"}]


def test_reflex_click_exact_label_only():
    s = snap(("AXButton", "Save", None), ("AXButton", "Save As", None), ("AXButton", "Archive", None))
    assert reflex("Click the save button.", s) == [{"a": "click", "id": "e0", "l": "Save"}, {"a": "done"}]
    assert reflex("archive this email", s) is None            # needs understanding -> model


def test_reflex_refuses_corrections_and_compounds():
    s = snap(("AXButton", "Refresh", None), ("AXButton", "Archive", None))
    assert reflex("click refresh, actually click archive", s) is None
    assert reflex("click refresh and then archive", s) is None


def test_reflex_checkbox_is_idempotent():
    s = snap(("AXCheckBox", "Notify me", "1"))
    assert reflex("turn on notify me", s) == [{"a": "done"}]  # already on: no click
    assert reflex("turn off notify me", s)[0]["a"] == "click"


def test_clean_strips_recognizer_artifacts():
    assert clean(".... archive this email.") == "archive this email."
    assert clean(",.......... in the box") == "in the box"
    assert norm("Click, refresh. No!") == "click refresh no"


def test_noise_mask_learns_animation_region():
    m = NoiseMask(hits_needed=3)
    anim = [[28, 320, 904, 150]]
    for _ in range(3):
        assert not m.covers(anim)
        m.learn(anim)
    assert m.covers(anim)
    assert not m.covers([[28, 74, 134, 36]])                  # a button outside the region still counts
    m.reset()
    assert not m.covers(anim)                                 # real UI change: needs fresh evidence


def test_prompt_contains_screen_and_partial_marker():
    s = snap(("AXButton", "Save", None))
    parts = build_user_content(s.render(), "click sa", partial=True, history=["ok click \"X\""])
    text = parts[-1]["text"]
    assert 'e0 button "Save"' in text and "(partial)" in text and "PREVIOUS ACTIONS" in text


def test_sim_model_streams_commands():
    async def run():
        st = StreamStats()
        out = [c async for c, _ in SimModel(ttft_ms=1, ms_per_token=0).stream(
            "", build_user_content(snap(("AXButton", "Save", None)).render(), "click save", False, []), st)]
        return out, st
    out, st = asyncio.run(run())
    assert out[0] == {"a": "click", "id": "e0", "l": "Save"} and st.ttft is not None


def test_merge_final_keeps_head_when_final_is_a_tail():
    p = "T Helloo World in the message box and send it."
    assert merge_final(p, "hello world in the message box and send it.").startswith("T hello world in the")
    assert merge_final("Click refresh. actually", "...") == "Click refresh. actually"
    assert merge_final("Click the", "Click the save button.") == "Click the save button."
    assert merge_final("Turn on notify me.", "notify me.") == "Turn on notify me."


def test_quota_throttle_window_and_429():
    import asyncio
    import time
    from blinker.gemini import QuotaThrottle, Throttled

    q = QuotaThrottle(rpm=2, tpm=1e9, rpd=100)

    async def go():
        assert await q.acquire(10, wait=False) < 5
        await q.acquire(10, wait=False)
        assert q.delay(10) > 50                   # third request has to wait for the minute window
        try:
            await q.acquire(10, wait=False)
            raise AssertionError("speculative request should be skipped")
        except Throttled:
            pass
    asyncio.run(go())
    assert q.skipped == 1
    back = q.on_429({"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "quotaValue": "1"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7s"}]}})
    assert back == 7 and q.rpm == 1 and q.blocked_until > time.monotonic() + 6


def test_gemini_parts_conversion():
    from blinker.gemini import _parts
    from blinker.model import build_user_content
    parts = _parts(build_user_content("k1 button \"OK\" @1,1", "click ok", False, [], jpeg_b64="AAAA"))
    assert parts[0] == {"inlineData": {"mimeType": "image/jpeg", "data": "AAAA"}}
    assert "click ok" in parts[1]["text"]
