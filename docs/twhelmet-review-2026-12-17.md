# Two-Wheeler Helmet (Line) - review of the 17-12-2026 gate snapshots

Module: `twhelmet` (backend/detection/crossing). Change described in docs/line-crossing.md, "Helmet decision".

## Data

* `twhelmet_snapshots_2026-12-17_2026-12-18_packed_20261218-131753.zip` is **cut off** at 67,633,152 bytes (no end record), the same
  in the chat upload and in the laptop's Downloads: the copy from the box was incomplete. 67 complete pictures were recovered
  (CRC checked) = **34 crossings, all 17-12-2026 19:31-20:56** (box clock), 2560x1440. Missing: everything of 18-12-2026 and
  `events.csv` / `events.json` (stored at the end of the zip). `SN-20261217205612-6c7fb3` has only its annotated copy.
* Truth: every crossing looked at by eye on its clean frame (whole two-wheeler + zoomed heads). 19 helmet on every rider (H),
  12 at least one rider without (N), 2 rider present but helmet not visible (R: blurred), 1 unknown (night, no clean frame).
  Two are medium certainty: `326a32` (helmet over a face mask), `791ea9` (hair seen from behind).

## Failures of the module as it ran (18 of 34 events, 52.9 %)

A failure = an event whose recorded answer is not the right one: "unverified" although the frame shows the answer, "vehicle
only" with a rider on the bike, or a second event for the same bike. No compliant / missing answer was wrong (15 of 15 checkable).

| Cause (one per event) | Events | % of 34 | % of 18 | Examples |
|---|---|---|---|---|
| Decision rules too strict: the right class was seen, but under the 0.6 bar or short of 2 (helmet) / 3 (no-helmet) votes per person | 5 | 14.7 | 27.8 | `SN-20261217200936-128da5` (no-helmet 0.73 on the crossing frame, still unverified), `SN-20261217200542-c1ffdf` (helmet 0.595) |
| Wrong rider-to-vehicle association / duplicate track ids | 4 | 11.8 | 22.2 | `SN-20261217200234-b0b543` (3 person boxes on one rider split the votes), `SN-20261217200852-a51a80` + `-ac2eeb` (one bike, two track ids: two events, the first "vehicle only") |
| Head not detected by the rider model (black full-face helmet, covered face, rear view) | 4 | 11.8 | 22.2 | `SN-20261217200528-dc5bab` (black full-face helmet), `SN-20261217200606-fb2de5` (scarf over head and face) |
| Crop too tight (person box + 50 %): conflicting or wrong class | 2 | 5.9 | 11.1 | `SN-20261217205052-391d75` (person crop: no-helmet 0.38; rider-zone crop: helmet 0.79) |
| Motion blur: rider not detected, a moving bike accepted as "vehicle only" | 2 | 5.9 | 11.1 | `SN-20261217203230-8ff439`, `SN-20261217203244-c9859a` |
| Occlusion | 1 | 2.9 | 5.6 | `SN-20261217200530-f1a3cf` (rider behind plants) |

Looked for and not found: head too small (heads were 54-103 px at the crossing, minHeadPx 28 never applied), glare on a head
(the headlight glare in `c9859a` is at bike level; the cause there is blur). Night: only `6c7fb3`, not judgeable.

| Snapshot | Recorded | Truth | Cause | Old judge on the crossing frame | New code on the crossing frame |
|---|---|---|---|---|---|
| SN-20261217193103-95ee13 | unverified | N | rules | no-helmet 0.47 | MISSING (augmented 0.66) |
| SN-20261217200128-aa2356 | unverified | H | crop | helmet 0.44 / no-helmet 0.44 | HELMET (augmented 0.85) |
| SN-20261217200234-b0b543 | unverified | N | association | 3 linked boxes: 0.725 / 0.774 / no head | MISSING 0.81 |
| SN-20261217200404-62a1e8 | unverified | N | association | rider not linked, bike area 0.43 | MISSING 0.52 |
| SN-20261217200528-dc5bab | unverified | H | model | head not visible | unverified (augmented 0.41) |
| SN-20261217200530-f1a3cf | unverified | H | occlusion | head not visible | unverified |
| SN-20261217200542-c1ffdf | unverified | H | rules | helmet 0.595 | HELMET 0.71 |
| SN-20261217200606-fb2de5 | unverified | N | model | head not visible | unverified |
| SN-20261217200800-326a32 | unverified | H? | model | no-helmet 0.30 | unverified |
| SN-20261217200852-ac2eeb | unverified | H | association | helmet 0.79 (2nd track id 4514) | not a second crossing (merged) |
| SN-20261217200936-128da5 | unverified | N | rules | no-helmet 0.73 | MISSING 0.68 |
| SN-20261217202453-e12412 | unverified | N | rules | pillion no-helmet 0.57 | MISSING 0.52 |
| SN-20261217202557-0e4e44 | unverified | H | rules | helmet 0.64 / no-helmet 0.47 | HELMET 0.78 |
| SN-20261217203014-791ea9 | unverified | N? | model | head not visible | unverified (augmented 0.35) |
| SN-20261217205052-391d75 | unverified | H | crop | no-helmet 0.38 | HELMET 0.79 |
| SN-20261217200852-a51a80 | vehicle only | H | association | no head in the bike area (track 4496) | unverified |
| SN-20261217203230-8ff439 | vehicle only | R | blur | no head in the bike area | unverified |
| SN-20261217203244-c9859a | vehicle only | R | blur | head not visible | unverified |

## Before / after

| | Crossings | Decided | Right of decided (checkable) | Unverified | "Vehicle only" with a rider |
|---|---|---|---|---|---|
| Before: module as it ran (recorded verdicts, several frames) | 34 | 16 | 15 of 15, 100 % | 15, 44.1 % | 3, 8.8 % |
| Before: old code replayed on the crossing frame | 33 | 9 | 9 of 9, 100 % | 22, 66.7 % | 2, 6.1 % |
| After: new code replayed on the crossing frame | 32 | 24 | 24 of 24, 100 % | 8, 25.0 % | 0, 0 % |

Replays: `6c7fb3` has no clean frame; after the change `ac2eeb` is the second track id of `a51a80`'s bike, not a crossing.
Of the 8 left unverified, 2 are the blurred riders (truth R: unverified is the right answer); on the 30 crossings whose frame
shows the answer, 6 stay unverified (20 %). Only the crossing frame exists in a snapshot, so the replay is the module with no
approach frames at all; live it also judges the frames before the line. Same detector weights (PyTorch here, RKNN int8 on the
box), same rider model.

Simulated approach (real riders of `ff5153`, `0184ef`, `fb8c29`, `62a1e8` slid over a line, real detector + tracker + rider
model, same input for both versions):

| | Answers (truth H, N, H, N) | Rider-model inferences | Event after the crossing frame |
|---|---|---|---|
| Before | compliant, unverified, unverified, missing | 125 | 0.37-3.17 s |
| After | compliant, missing, compliant, missing | 37 | 0.09-0.45 s |

## Still open

* Heads the rider model does not detect on this camera: black full-face helmets (`dc5bab`, `a51a80`), covered or rear-view heads
  (`fb2de5`, `326a32`, `791ea9`). The fix is training data of exactly these from this camera (dataset capture is on:
  twhelmet_dataset on the box) for the next model round.
* Not changed, outside the module: the camera draws its own green detection boxes into the stream (switch its on-screen
  detection overlay off - green now means "helmet" on the snapshots); the box clock is about 3 h ahead of the camera's (no time
  server without internet), so event times are off by that much.
