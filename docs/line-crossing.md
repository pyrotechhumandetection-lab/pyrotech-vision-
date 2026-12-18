# Line-crossing modules

Two modules on the common backend (one per-camera session, one shared tracked COCO pass, one worker thread):

* **Two-Wheeler Helmet (Line)** `twhelmet` - motorcycles / scooters (bicycles optional) are tracked; riders (driver and pillion) are associated by geometry; each two-wheeler is judged on the frames of its approach and decided at the line (see *Helmet decision* below). Events: `twhelmet_compliant`, `twhelmet_missing`, `twhelmet_unverified`, `twhelmet_vehicle_only` (no alert for the last two by default). Snapshot and live picture: GREEN zone = helmet (compliant), RED zone = helmet missing (violation). Pedestrians, cars and unrelated people never trigger it.
* **Person Line Crossing & Counting** `pcross` - tracked people counted once per crossing, IN and OUT; riders of two-wheelers are excluded by default. Events `line_cross_in` / `line_cross_out`; live counts, last 1 / 5 / 60 minute windows, recent crossings.

## Line
Drawn on the live picture (Draw line, drag A to B; the arrow marks IN; Flip IN / OUT swaps sides). Stored per camera and module in normalised coordinates with the resolution it was drawn on (`line.refWidth/refHeight`); a stream of a different aspect ratio raises a warning.

## Crossing rules (`backend/detection/crossing/geometry.py`)
Reference point bottom-centre; a dead band (5 % of the box height) around the line; a crossing needs a firm observation on each side, a path that cuts the finite segment, at least `minTrackFrames` observations, no crossing by the same id within `recrossSec`, no same-direction crossing at the same spot within `dedupeSec`; a lost id replaced by a new one nearby within `handoverSec` inherits the old state. Occlusion: the crossing is reported on the first frame seen past the line (`gapSec` says how long the object was unseen).

## Frames, timestamps, performance
Newest frame wins (one slot): at most the camera's dynamic AI rate (see *Cameras and frame rate* below) is taken, a waiting frame is replaced by a newer one, a frame older than 1 s is dropped; all counted. Each event stores the frame id and capture time of the frame that showed the crossing; the snapshot is that frame (annotated), the clean frame is its original. The helmet judge runs on its own thread, so counting keeps its rate. The status shows measured inference fps, inference / latency (avg, p95), frames processed / dropped, and tracker statistics (tracks started / ended / too short, id hand-overs, duplicates suppressed).

## Limits
* `backend/models/twhelmet/rider_helmet.pt` (YOLOv8n fine-tuned on two public rider-photo sets, `in_v2`; classes bike, helmet, no-helmet, number-plate; earlier weights kept as `rider_helmet_v1.pt` and `rider_helmet_v0.pt`) is the helmet model of this module; it also reports whether a number plate is visible at the crossing. Measured on the gate camera only as far as *Helmet decision* below says. Without that file the module still counts two-wheelers but every crossing is "Helmet unverified" (the stock PPE detector, trained on construction helmets, is no longer used as a stand-in). Unsure = "Helmet unverified", no compliant / missing alert. Use `backend/tools/eval_twhelmet.py` on your own labelled photos.
* Crossing tests use scripted tracks and real photos moved across a canvas (simulated motion); no real traffic or crowd footage was available, so counting accuracy in the field is not claimed.
* Measured on a 2-CPU container with PyTorch (not the RK3588 NPU): about 7.6 analysed fps with both modules, ~5 % frames replaced. The dynamic rate was checked with two simulated RTSP cameras on that container (rate 30 -> 15 -> 30 as a camera joined and left; analysed fps stayed compute-bound at about 7-10); how much a second camera really costs on the RK3588 is not measured.


## Cameras and frame rate (all modules)

* At most `AIV_MAX_AI_CAMERAS` (default **2**) cameras can have a module running at the same time. A Start on a third camera is refused with `CAMERA_LIMIT` (HTTP 409) and a message naming the cameras that are running; a second module on a running camera is always allowed. A camera that only has its live view open does not hold a slot; a paused module does.
* The analysed rate is dynamic: **one camera gets the maximum** (`AIV_AI_FPS_MAX`, default 30, or its own frame rate if lower); with `n` cameras each gets `AIV_AI_FPS_BUDGET / n` (default budget 60: 2 cameras -> 30 each, i.e. not limiting; a budget of 30 would give 15 each), never below `AIV_AI_FPS_MIN` (2).
* The change is gradual: a camera that is already running moves by at most `AIV_AI_FPS_RAMP` (6) fps per second; a camera that has just started begins at its share. Stopping a camera lifts the other one back up the same way.
* The rate is a ceiling on the frames the camera session accepts (it also drives the line-crossing interval gate), on top of any per-module capture cap (the lower value wins). A saved `targetFps` in a line-crossing module's settings no longer pins the rate.
* `AIV_AI_FPS_BUDGET` is a tuning value, not a measurement: set it from the analysed fps one camera really reaches on the box (`./aivision.sh npu status`).
* Live values: `metrics.aiFpsTarget` (current rate), `aiFpsGoal`, `aiCameras`; the crossing status `targetFps` follows the same rate. Tests: `python3 -m unittest backend.tests.test_ai_rate`.

## Frame pipeline (one camera on several NPU cores)

The line-crossing engine splits one camera's work so that frames are analysed in parallel:

* `depth` **detection workers**, each with its own model (on the RKNN engine each model is on a different NPU core), take the newest waiting frames and run the network at the same time (resize, NPU model, NMS).
* **One tracking thread** takes the finished detections strictly in frame order (ByteTrack needs the order) and runs the crossing rules, events and snapshots. A frame that fails never blocks the ones after it; a missing frame is skipped after 2 s (`pipeline.orderSkipped`).
* Depth follows the camera count: one camera uses `AIV_NPU_CORES` (3) workers, two cameras one worker each. `AIV_PIPELINE_DEPTH` = `auto` (3 on RKNN, 1 on every other engine) or a number (`1` = off).
* Checked: with the real detector the split network / tracker path gives the same track ids and boxes as `model.track` (24 frames), and 3 workers count the same as 1 (`RealModelPipelineTests`); ordering, overlap and a failing frame are tested with scripted detections (`PipelineTests`).
* Measured on a 2-CPU PyTorch container (forced depth 3, not the RK3588): one camera analysed 14.9 fps of a 15 fps stream where one worker gave about 7.5 fps; two cameras (depth 1 each) stay at about 7.5 fps each. The RK3588 gain is **not measured yet**: compare `inferenceFps` in the detection status with `AIV_PIPELINE_DEPTH=1`.
* Live values: `metrics.pipeline` (`depth`, `workers`, `inFlight`, `orderSkipped`) in the crossing status.


## Line ends (A / B)

The line is a finite segment. A person whose foot point passes right at A or B used to be missed when the path fell a few
pixels outside the segment. The segment now counts `endExtend` (default 0.5) x the person's box width beyond A and B
(setting "Line ends: count this far beyond A / B"; 0 = exact segment). A path clearly around an end is still not counted;
the Tracking row shows how many such passes happened ("passed beyond a line end"), so a line that is too short is visible.

## Started by the backend

Since 2026-11-04 the backend starts the two-wheeler helmet module on every enabled camera when it boots (`AIV_AUTOSTART_MODULES`, default `twhelmet`, `none` to turn off; see `backend/services/autostart.py`). Draw the line once; after that nobody has to click Start after a reboot or a service restart. Stop in the UI stops it until the next restart.

## Helmet decision (two-wheeler helmet module, rework 2026-12-18)

Replaces the per-person crop, the vote counts (`helmetMinConf`, `noHelmetMinConf`, `minMissingVotes`, `minHelmetVotes`) and the
wait after the line (`verdictGraceSec`); those settings are dropped from saved camera configs automatically.

* **One view per two-wheeler and frame** (`judge.make_view`): the *rider zone* = the two-wheeler's box joined with every person
  linked to it (nobody linked: the bike box stretched upward), widened by 60 % of its width on each side. One pass of the rider
  model sees every rider, each head and the number plate (the separate plate pass is gone). Of four crops measured on the
  17-12-2026 crossings this one decided the most riders and never the wrong class.
* **Which heads count** (`judge.evidence`): centre over the rider zone and above the middle of the bike; not inside the head area
  of a person who is on another bike (or, once the bike's own rider is known, a person standing by); at least `minHeadPx`;
  at least `headMinConf` (0.35); not *ambiguous* (helmet and no-helmet scores within 0.15).
* **Duplicate track ids**: the detector sometimes boxes one bike twice (bike alone / bike with rider) and the tracker keeps both
  ids. Boxes of one frame with IoU >= 0.45 (or one >= 80 % inside the other and at least 30 % of its size) are one
  two-wheeler: one shared evidence, and a crossing by the second id within `max(1 s, dedupeSec)` is not a second crossing
  (`decision.duplicateTracks`).
* **Before the line**: from where the two-wheeler is tall enough (3 x `minHeadPx`) and within 4 bike heights of the line, a view
  is cut every `judgeEvery` frame (at most `maxJudgePerFrame` per frame, nearest the line first). Each two-wheeler keeps its 4 best
  views (rider-zone height x sharpness); the judge thread judges the best one when free and the verdict is decided again after
  every judged frame - usually it is ready before the line. A two-wheeler whose last 4 judged frames agree clearly (>= 0.6)
  gets no more views (measured on a simulated approach: 6-8 inferences instead of 18-19, same verdicts).
* **Weighing** (`judge.decide`): heads are followed from frame to frame by their place on the bike, so rider and pillion are
  weighed separately. A rider is decided when the summed confidence of one answer reaches `decideMinScore` (0.5: one clear frame
  or two weaker ones) and holds 70 % of that rider's evidence; a head seen in only one of several frames (a passer-by) does not
  decide. MISSING when any rider is MISSING, HELMET when every deciding rider is HELMET and none contradicts itself.
* **At the line** nothing waits for frames after it. Decided already: reported at once, no inference. Not decided: the 2 best
  views still waiting are judged, then - only if still undecided - the crossing frame with the model's test-time augmentation
  (the crop also at 0.83 / 0.67 scale and mirrored, ~1.5x the time). The event carries `framesJudged`, `riders` (per rider:
  frames, summed and best helmet / no-helmet confidence, head size), `ridersLinked`, `zone`, `plate`.
* **Vehicle only** is the exception: every judged frame (at least `minNoRiderVotes`) found no head at all, no person was ever
  linked to it or close to it, it is at least 4 x `minHeadPx` tall and it moves slower than `vehicleOnlyMaxSpeed` (0.3 bike
  lengths / s over its last second). A two-wheeler that rides over the line has a rider, seen or not.
* **Status**: `decision.readyBeforeLine / judgedAtLine / duplicateTracks`.

Measured on the 17-12-2026 gate snapshots (34 events; one frame per crossing - the snapshots hold only the crossing frame, so
the replay sees no approach frames; same detector weights in PyTorch, not RKNN): the module as it ran decided 16 of 34 (15 of
15 checkable right), left 15 unverified (44 %) and called 3 two-wheelers with a rider "vehicle only". The new code on the same
crossing frames: 33 crossings (one duplicate id merged), 32 with a frame, 24 decided, all right; 8 unverified (25 %: black
full-face helmets and covered or rear-view heads the model does not detect, a rider behind plants, two blurred riders); no
"vehicle only". Live, the approach frames come on top of the crossing frame.
