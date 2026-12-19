# Blinker benchmark · gemini-3.5-flash-lite · 2026-12-19 20:06:30

> **Free-tier model.** Requests were paced to the quota (15/min) between trials, outside every measurement. Time requests spent waiting for quota inside trials: 126 ms in total; speculative requests skipped for quota: 0; 429 responses: 0. Cost columns are $0 on the free tier.

3 repetitions × 7 tasks per rung. Latency = end of speech (sample-accurate, from the audio pump) → the Arena app's own click handler.

## End of speech → first correct action (p50)

```
L0  ████████████████████████████ ▸ 3,701 ms
L1  ███████████████████████ 2,049 ms
L2  ███████████████████ 1,713 ms
L3  ██████████████████████ 1,924 ms
L4  ███████████ 980 ms
L5  ███████████ 1,006 ms
L6  ███ 270 ms
```

| rung | what it adds | success | p50 ms | p95 ms | < 1 s | commit p50 | TTFT p50 | wrong clicks | stale blocked | calls/task | $/task |
|---|---|---|---|---|---|---|---|---|---|---|---|
| L0 | Traditional: final transcript → screenshot → model → 1 action → repeat | 76% | 3,701 | 8,002 | 0% | 986 | 1,842 | 0 | 0 | 1.86 | 0.000000 |
| L1 | + accessibility grounding (element ids, live re-resolution, validation) | 95% | 2,049 | 3,118 | 5% | 1,082 | 678 | 1 | 0 | 1.29 | 0.000000 |
| L2 | + streamed multi-action execution, warm connection, prompt cache | 90% | 1,713 | 2,184 | 5% | 1,010 | 620 | 2 | 0 | 1.00 | 0.000000 |
| L3 | + concurrent perception (screen model always fresh) | 95% | 1,924 | 2,338 | 0% | 1,120 | 554 | 0 | 3 | 1.24 | 0.000000 |
| L4 | + VAD endpointing with transcript-coverage check (don't wait for the final) | 100% | 980 | 1,653 | 57% | 245 | 574 | 0 | 3 | 1.14 | 0.000000 |
| L5 | + speculative inference on partial transcripts | 100% | 1,006 | 1,536 | 48% | 246 | 621 | 0 | 3 | 1.86 | 0.000000 |
| L6 | + reflexes and macro cache (full Blinker) | 100% | 270 | 1,119 | 76% | 247 | 641 | 0 | 3 | 1.24 | 0.000000 |

## Per task (successes / trials, p50 ms)

| task | utterance | L0 | L1 | L2 | L3 | L4 | L5 | L6 |
|---|---|---|---|---|---|---|---|---|
| click | “click the save button” | 2/3 · 3,701 | 3/3 · 2,127 | 3/3 · 1,226 | 3/3 · 1,866 | 3/3 · 846 | 3/3 · 989 | 3/3 · 269 |
| semantic | “archive this email” | 3/3 · 3,295 | 3/3 · 2,056 | 3/3 · 1,693 | 3/3 · 2,003 | 3/3 · 856 | 3/3 · 909 | 3/3 · 255 |
| checkbox | “turn on notify me” | 2/3 · 4,100 | 3/3 · 2,067 | 3/3 · 1,680 | 3/3 · 1,983 | 3/3 · 823 | 3/3 · 1,006 | 3/3 · 235 |
| compose | “enter hello world in the message box and send it” | 3/3 · 7,572 | 3/3 · 3,115 | 3/3 · 2,171 | 3/3 · 2,053 | 3/3 · 1,352 | 3/3 · 1,139 | 3/3 · 1,119 |
| correction | “click refresh, actually click archive” | 3/3 · 4,725 | 2/3 · 1,481 | 1/3 · 867 | 2/3 · 1,747 | 3/3 · 869 | 3/3 · 920 | 3/3 · 270 |
| moving | “click the export button” | 2/3 · 3,876 | 3/3 · 2,000 | 3/3 · 1,973 | 3/3 · 1,703 | 3/3 · 972 | 3/3 · 843 | 3/3 · 243 |
| modal | “click reply” | 1/3 · 2,954 | 3/3 · 1,646 | 3/3 · 1,713 | 3/3 · 1,859 | 3/3 · 1,653 | 3/3 · 1,536 | 3/3 · 1,006 |

## Which path answered

- **L0**: model 21
- **L1**: model 21
- **L2**: model 21
- **L3**: model 21
- **L4**: model 21
- **L5**: model 21
- **L6**: reflex 8, model 8, macro 5

## Idle awareness

Arena on screen with a 60 FPS animation, nobody speaking, 20 s:

```
frames captured              ████████████████████████████████████████  586
frames with changed pixels   ████████████████████████████████████████  586
not learned noise            █                                         13
AX snapshots                 █                                         13
UI changes                                                             0
model calls                                                            0
```

## Endpointing trade-off (real recognizer, model-independent)

“click refresh … *pause* … actually click archive”. *early* = first commit lacked the correction; *fixed* = speech resumed after the commit, barge-in re-opened the utterance, dropped any queued actions and the final commit had the correction. An action that already ran in the gap is not undone.

| silence threshold | commit after plain command | pause 150 ms | pause 250 ms | pause 350 ms | pause 500 ms | pause 700 ms |
|---|---|---|---|---|---|---|
| 150 ms | 225 ms | ok | 2/2 early, 2 fixed | 2/2 early, 2 fixed | 2/2 early, 2 fixed | 2/2 early, 2 fixed |
| 220 ms | 218 ms | ok | 2/2 early, 2 fixed | 2/2 early, 2 fixed | 2/2 early, 2 fixed | 2/2 early, 2 fixed |
| 300 ms | 283 ms | ok | ok | 2/2 early, 2 fixed | 2/2 early, 2 fixed | 2/2 early, 2 fixed |
| 450 ms | 433 ms | ok | ok | ok | 2/2 early, 2 fixed | 2/2 early, 2 fixed |
| 600 ms | 583 ms | ok | ok | ok | ok | 2/2 early, 2 fixed |
