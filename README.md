# Blinker

**A voice-driven computer-use agent for macOS that acts within a second of you finishing a sentence.**
Perception, listening, inference and execution run as four concurrent loops that never wait on each other.
On top of that sits a benchmark that adds one technique at a time, starting from the traditional
screenshot → model → click loop.

```
 you speak ──► LISTEN ── on-device streaming STT, VAD, forced flush, barge-in
                 │  partial / committed intent (versioned)
 screen 30fps ─► OBSERVE ── dirty rects → learned noise mask → AX snapshot on real UI change
                 │  always-fresh screen model (element ids, not pixels)
                 ▼
               INFER ── speculate on stable partials · cancel on intent change · stream JSONL
                 │  each command executes the moment its closing brace arrives
                 ▼
               EXECUTE ── re-resolve element live → label check → occlusion hit-test → act
                          stale? → bump version, re-snapshot, re-plan (never click blind)
```

## Why it's fast

The traditional loop runs one step after another: wait for the final transcript, take a screenshot,
send it to a vision model, get one coordinate, click, take another screenshot, and repeat. Every stage
waits on the one before it. Blinker removes those waits one by one:

| Where the time goes in the traditional loop | What Blinker does instead |
|---|---|
| STT final arrives ~1.25 s after you stop speaking | Energy VAD plus a **forced recognizer flush** 150 ms into silence. The complete transcript is ready ~240 ms after speech ends. |
| Screenshot + image upload + vision grounding | The **accessibility tree** stays fresh in the background (4–5 ms per snapshot). The model gets compact text and picks element **ids**, not pixels. |
| Model thinks only after you finish | **Speculative inference** on stable partial transcripts. Its actions are held and released at commit, or cancelled if the words change. |
| Wait for the whole response, then act | **Streamed JSONL**: each command runs the moment it closes. |
| One action per model call | Multiple actions per call. The model is called again only after `wait`, or when the screen goes stale. |
| A model call for "click save" | **Reflexes** handle exact-label commands with zero model calls, and a **macro cache** replays what worked last time. Both refuse corrections and compound commands. |

## The four problems from the brief

**1. Back pressure: a 30 FPS screen against a model that manages ~2 FPS.** Frames are never queued.
Capture keeps a single latest-frame slot and only *announces* frames with dirty rects. A learned
**noise mask** throws away regions that change pixels without changing the UI (animations, clocks,
blinking cursors). A region is learned after 3 dirty frames whose AX snapshot came back identical, and
the mask resets on every real UI change. Only what survives triggers an AX snapshot, and the model
reads that snapshot when it needs to. The funnel narrows from 30 frames/s down to model calls only when
you speak.

**2. The UI changes while the model is generating coordinates.** The model never outputs coordinates.
It names an element id from the snapshot (`{"a":"click","id":"h4b","l":"Refresh"}`). The id is a
hash of window, role, label and ordinal, so it survives layout changes. When the action runs, the
helper:
1. re-resolves the id against the *live* AX tree (rescanning by fingerprint if the reference died);
2. checks that the label still matches;
3. checks that the element is enabled and on screen;
4. hit-tests the target point (`AXUIElementCopyElementAtPosition`) to confirm nothing covers it.

If the element moved, it follows it. If anything else fails, the action is **stale**: Blinker bumps the
intent version, takes a fresh snapshot and re-plans. A blind click never happens. The benchmark covers
both cases: buttons shuffled 150 ms after speech ends, and a modal popping over the target.

**3. The user changes the instruction mid-sentence.** Every transcript change bumps an **intent
version**. A generation that is still running for an older version is cancelled at once, and
speculative actions are held until commit and dropped if the words changed. Reflexes refuse to handle
corrections ("…actually…", "no wait…") or compound commands. If speech **resumes after a commit**
(a pause longer than the silence threshold), the utterance re-opens: queued actions are dropped and the
agent waits for the new endpoint. See the endpointing sweep below for the honest limits.

**4. Staying continuously aware without burning credits.** Perception is local and nearly free:
ScreenCaptureKit dirty rects, the noise mask and the AX tree. The model is called only when there is
an intent. A 20 s idle run with a 60 FPS animation on screen captured 586 frames, took a handful of AX
snapshots and made **0 model calls**. When the model is used, it runs with thinking at its lowest setting and a warmed connection
(`gemini-3.5-flash-lite` in the reported run; `claude-haiku-5-5` with a cached system prompt is also supported).

## Results

Real model: **`gemini-3.5-flash-lite`** (free tier, minimal thinking), run `20261219-200628-gemini`.
7 tasks × 3 repetitions per rung. The model, spoken audio and test app are the same on every rung. Latency
is measured from the end of speech to the first correct action landing in the test app, timestamped by
that app's own click handler.

| rung | success | p50 ms | p95 ms | done < 1 s | commit p50 | model TTFT p50 | wrong clicks |
|---|---|---|---|---|---|---|---|
| L0 traditional (screenshot) | 76% | 3,701 | 8,002 | 0% | 986 | 1,842 | 0 |
| L1 + AX grounding | 95% | 2,049 | 3,118 | 5% | 1,082 | 678 | 1 |
| L2 + streaming, warm connection | 90% | 1,713 | 2,184 | 5% | 1,010 | 620 | 2 |
| L3 + concurrent perception | 95% | 1,924 | 2,338 | 0% | 1,120 | 554 | 0 |
| L4 + VAD endpoint + forced flush | 100% | 980 | 1,653 | 57% | 245 | 574 | 0 |
| L5 + speculation | 100% | 1,006 | 1,536 | 48% | 246 | 621 | 0 |
| **L6 full Blinker** | **100%** | **270** | **1,119** | **76%** | **247** | 641 | **0** |

- **13.7× faster at the median than the screenshot loop**, and 7.6× faster than the same sequential loop
  grounded in the accessibility tree (L1).
- **Where the time goes:**
  - Endpointing is the biggest single win: the commit moves from ~1 s after speech to ~245 ms (L3 → L4).
  - Screenshot grounding costs about 1.2 s of model time per call (TTFT 1,842 ms vs ~600 ms for the
    text listing) and misses targets: L0's failures are clicks that landed on no element.
  - In L6, 8 tasks were answered by reflexes (median 241 ms), 5 by the macro cache (259 ms, from the
    second repetition) and 8 by the model (1,004 ms).
- **Speculation did not help with this model.** L5 is no faster than L4 and made 39 calls for 21 tasks,
  12 of them cancelled. Real partials arrive in bursts about a second apart and the last word lands
  after speech ends, so a guess made on a partial is rarely the final plan for these short commands.
  The simulator, with clean partials, had suggested otherwise.
- **All 3 wrong clicks** were the sequential loop acting on the recognizer's own segment final at the
  comma of "click refresh, actually click archive" (L1, L2). From L4 on: 0 wrong clicks. Validation blocked
  and re-planned 12 stale actions in all, 3 per rung from L3 on.
- **Idle** for 20 s with a 60 FPS animation on screen: 586 frames, 573 discarded as learned noise, 13 AX
  snapshots, **0 model calls**.
- **Free-tier quota did not distort the numbers.** Trials were paced to the 15 requests/min limit
  between trials. Inside trials, requests waited 126 ms for quota in total across 147 trials, and there were no 429s.
  Cost is $0 on the free tier.

L0 was re-run after two harness fixes that affect only screenshot grounding:
- Gemini reports image points on a 0–1000 scale; they had been read as pixels.
- Screenshot-grounded typing now uses the same text delivery as the other rungs.

The invalid first L0 rows are kept in `L0-rerun/trials-original-run.jsonl`. The earlier simulated-model
run (`20261219-180355-sim`) checks the pipeline only and is not reported as results.

`python -m bench.report` writes the full report (per task, which path answered, idle funnel).
`python -m bench.page` builds the findings page at `docs/index.html`.

### Endpointing trade-off (real recognizer, no model involved)

Spoken: "click refresh … *pause* … actually click archive". The table shows the first commit for each
silence threshold:

| silence threshold | commit after a plain command | pause 250 ms | pause 350 ms | pause 500 ms | pause 700 ms |
|---|---|---|---|---|---|
| 150 ms | ~225 ms | early | early | early | early |
| 220 ms *(default)* | ~218 ms | early | early | early | early |
| 300 ms | ~283 ms | ok | early | early | early |
| 450 ms | ~433 ms | ok | ok | early | early |
| 600 ms | ~583 ms | ok | ok | ok | early |

Every millisecond of threshold is a millisecond of latency on *every* command. Any fixed threshold
commits early for people who pause longer than it. Blinker keeps the threshold short and relies on
**barge-in**: in every "early" case the utterance was re-opened and the final commit contained the
correction. What barge-in can't do is undo an action that already ran during the pause. A reflex
"click refresh" can fire in that gap. Fixing that properly needs semantic endpointing, deciding whether
a sentence *sounds* finished. That is the next step.

### Other measured findings
- **Apple SpeechAnalyzer** (macOS 26): partials arrive in bursts about a second apart, and the last
  word shows up 190–500 ms after speech ends. Left alone, the final arrives ~1.25 s after you stop.
  Calling `finalize(through:)` brings it to ~210–250 ms. The recognizer has a ~2 s cold start, so the
  helper feeds it a continuous real-time audio stream and it never goes cold.
- Forced finals sometimes return just a tail fragment ("…", ". cl."). Blinker keeps the partial unless
  the final adds new words.
- `contextualStrings` (screen-aware vocabulary) did **not** fix "snooze" → "news" in our tests.
- **Waiting for the "final" transcript doesn't make the traditional loop safe.** The recognizer
  finalizes segments at pauses on its own. In one baseline trial it finalized "Click refresh." at the
  comma in "click refresh, actually click archive", and the agent clicked Refresh 206 ms *before the user
  finished talking*. Blinker's endpoint asks for both VAD silence and a forced flush, and barge-in covers
  the rest.
- Forced finals sometimes return only the tail of the sentence. "Type hello world…" came back as
  "hello world…" with the verb gone. Blinker splices a tail-only final onto the partial's head instead of
  replacing the transcript.
- **Synthetic keystrokes go to the frontmost app, not to the field you clicked.** They can also still be
  queued when the next click lands. Blinker activates the target app and waits until it is frontmost,
  then reads the field back through accessibility. If the text didn't land, it sets the value directly,
  and if that fails too the action is reported as stale, never as OK.
- Checkboxes report an AX frame as wide as their label, and clicking its centre hits dead space. Toggles
  are aimed at the box instead.
- AX snapshot of the test app (27 elements): 4–5 ms. Reflex click: lands 5–28 ms after the command.

## Running it

Requirements: macOS 26 (SpeechAnalyzer), Xcode 26 toolchain, Python 3.12.

```bash
cd native && ./build.sh && cd ..
python3.12 -m venv .venv && .venv/bin/pip install anthropic aiohttp numpy pytest
```

The helper is packaged as `native/.build/Blinker.app`. It needs **Accessibility** and **Screen &
System Audio Recording** permissions, and Microphone for live mode. It's signed ad-hoc, so re-enable it
in Privacy & Security after every rebuild.

```bash
echo 'ANTHROPIC_API_KEY=...' > .env                      # Claude; or GEMINI_API_KEY=... for Gemini; neither = simulator
.venv/bin/python -m blinker                               # live: mic + HUD at http://127.0.0.1:8765
.venv/bin/python -m blinker --traditional                 # same, as the traditional loop
native/.build/release/arena                               # the test app used by the benchmark
.venv/bin/python bench/make_audio.py                      # render the spoken tasks once
.venv/bin/python -m bench.run                             # ladder L0→L6, 3 reps, idle experiment
.venv/bin/python -m bench.endpoint_sweep                  # endpointing trade-off
.venv/bin/python -m bench.report                          # markdown report of the latest run
.venv/bin/python -m pytest tests
```

**Model backends.** The backend is chosen by `--model anthropic|gemini|sim` or picked from whichever key
is in `.env`. Gemini (`blinker/gemini.py`) defaults to `gemini-3.5-flash-lite` with minimal thinking
(`BLINKER_GEMINI_MODEL`, `BLINKER_GEMINI_THINKING`). On the free tier, every request goes through a quota
throttle:
- **Committed requests** wait for a free slot, and the wait is recorded as `throttle_ms`.
- **Speculative requests** are skipped rather than queued.
- **A 429 response** makes the throttle adopt the limits the server reports and back off for the retry delay it gives.
- **The benchmark** waits between trials until a trial's worth of requests is free, so no measured trial
  is slowed by quota.
- **Limits:** `BLINKER_GEMINI_RPM`, `_TPM` and `_RPD` (default 15/min, 250k tokens/min, 1000/day). The
  daily count is kept in `.quota-<model>.json`.

The **HUD** shows all four loops on a shared timeline:
- speech, commit, speculation and cancellations;
- snapshots, model calls, executed and blocked actions;
- the latency waterfall and the perception funnel.

You can also type commands into it.

## How the benchmark is fair

- Every rung uses the **same model, the same spoken audio clips and the same test app**. Each rung is a
  set of config flags on one code path, not a separate implementation.
- "End of speech" is the exact sample where the clip goes silent, put on the same `CLOCK_UPTIME_RAW`
  timeline as everything else. "Action landed" is the Arena app's own timestamp inside its click
  handler, not the agent's claim.
- The adversaries (button shuffle and modal) are scheduled relative to the end of speech, so every
  rung faces the same moving target.
- Wrong clicks are counted separately from failures. A fast agent that clicks the wrong thing is
  worse than a slow one.

| rung | adds |
|---|---|
| L0 | traditional: final transcript → screenshot → vision model → 1 action → repeat |
| L1 | accessibility grounding, live re-resolution, validation |
| L2 | streamed multi-action execution, warm connection, prompt cache |
| L3 | concurrent perception (screen model always fresh), screen-aware STT |
| L4 | VAD endpointing + forced flush (don't wait for the recognizer's final) |
| L5 | speculative inference on partial transcripts |
| L6 | reflexes + macro cache (full Blinker) |

## Layout

```
native/Sources/blinkerd   Swift helper: ScreenCaptureKit, AX tree, CGEvent input, SpeechAnalyzer, overlay
native/Sources/arena      test app with buttons, fields, checkboxes, animation, shuffle and modal adversaries
blinker/agent.py          the four loops, intent versioning, endpointing, speculation, validation
blinker/model.py          prompts, streaming JSONL parser, Claude client, offline simulator
blinker/gemini.py         Gemini streaming client and free-tier quota throttle
blinker/fastpath.py       reflexes, macro cache
blinker/hud.py, hud/      live HUD
bench/                    tasks, audio, ladder runner, endpoint sweep, report
```

## Limitations

- **Synthetic keystrokes did not land in text fields on the test machine.** Every rung's text actually
  arrived through the accessibility fallback (`typed_via: "ax"`). Typing is still verified by reading
  the field back.
- **Small sample:** 3 repetitions × 7 tasks per rung, one free-tier model, one machine.
- macOS only, and only apps that expose accessibility. Canvas apps and games would need the vision
  path, which exists as the L0 baseline but isn't optimized.
- Reflexes match exact labels in English only.
- Speculation spends tokens on partials that get thrown away. That cost is shown per task in the
  report.
- The test app is synthetic by design, so the adversaries are reproducible. Real apps add AX quirks
  (like the checkbox frame) that need per-role handling.
