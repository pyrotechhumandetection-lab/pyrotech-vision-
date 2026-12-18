"""Line-crossing engine for one camera session: modules `twhelmet` (two-wheeler helmet check at a line) and
`pcross` (person line crossing and counting). One worker thread, one COCO model with its own ByteTrack instance
(the project's detector: RKNN NPU / OpenVINO / PyTorch as configured), one tracked pass per frame for both modules.

Frame flow (bounded, never accumulates):
    session loop --submit(frame, captured_at, frame_id)--> ONE slot holding the newest frame
    * at most one submit per 1/target fps (the camera's dynamic rate, see services/ai_rate.py); frames in between are counted as `skippedInterval`
    * a frame still waiting when a newer one arrives is replaced (`droppedReplaced`)
    * a frame older than `maxAgeSec` when the worker picks it up is not analysed (`droppedStale`)
Every crossing event carries the id and capture time of the frame that showed the object past the line, and its
snapshot is that very frame (annotated copy); the clean frame is kept as the original.
"""
import json
import logging
import math
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from backend import config
from backend.detection.crossing import judge as helmet_judge
from backend.detection.crossing.geometry import CrossingTracker, Line, IN
from backend.runtime import gated, name_thread

log = logging.getLogger("aivision.crossing")

COCO = {"person": 0, "bicycle": 1, "motorcycle": 3}
COLORS = {"twhelmet": (255, 170, 0), "pcross": (0, 200, 255)}          # BGR line colours (blue-ish / amber)
# zone marking of a judged two-wheeler: GREEN = helmet (compliant), RED = helmet missing (violation), amber = not verified,
# grey = vehicle only
VERDICT_BGR = {helmet_judge.HELMET: (0, 200, 0), helmet_judge.MISSING: (0, 0, 255), helmet_judge.UNCERTAIN: (0, 191, 255),
               helmet_judge.NO_RIDER: (200, 200, 200)}
# the three classes a crossing is sorted into when the evidence is sufficient (None = left unverified, no alert)
CATEGORY = {helmet_judge.HELMET: "Helmet Detected", helmet_judge.MISSING: "Helmet Not Detected", helmet_judge.NO_RIDER: "Only Vehicle Detected"}
FLASH_SEC = 1.5
MAX_AGE_SEC = 1.0
RECENT_KEEP = 60
FINAL_VIEWS = 2                 # views of the approach still waiting that are judged at the crossing when the approach did not decide
DUP_IOU, DUP_INSIDE = 0.45, 0.8  # two two-wheeler boxes this alike in ONE frame are one two-wheeler with two track ids


def now_iso(ts=None):
    return datetime.fromtimestamp(ts or time.time()).astimezone().isoformat(timespec="milliseconds")


ZONE_TAG = {helmet_judge.HELMET: "HELMET", helmet_judge.MISSING: "NO HELMET", helmet_judge.UNCERTAIN: "NOT VERIFIED",
            helmet_judge.NO_RIDER: "VEHICLE ONLY"}


def _zone_mark(img, box, color, tag=None, thick=3, alpha=0.25):
    """Zone of a judged two-wheeler (bike and riders): translucent fill + outline in the verdict colour, tag on top."""
    ih, iw = img.shape[:2]
    x1, y1, x2, y2 = max(0, int(box[0])), max(0, int(box[1])), min(iw, int(box[2])), min(ih, int(box[3]))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return
    roi = img[y1:y2, x1:x2]
    cv2.addWeighted(roi, 1.0 - alpha, np.full_like(roi, color), alpha, 0, dst=roi)
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thick, cv2.LINE_AA)
    if tag:
        scale = max(0.5, (x2 - x1) / 420)
        (tw, th), _b = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
        ty = y1 - 6 if y1 - th - 10 >= 0 else y1 + th + 6
        cv2.rectangle(img, (x1, ty - th - 4), (min(iw, x1 + tw + 8), ty + 4), color, -1)
        cv2.putText(img, tag, (x1 + 4, ty), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255) if color != (200, 200, 200) else (0, 0, 0), 2, cv2.LINE_AA)


def on_two_wheeler(pbox, vbox):
    from backend.detection.ppe.engine import on_two_wheeler as f
    return f(pbox, [vbox])


def _inside_frac(box, area):
    """Share of `box` that lies inside `area`."""
    ix = max(0.0, min(box[2], area[2]) - max(box[0], area[0]))
    iy = max(0.0, min(box[3], area[3]) - max(box[1], area[1]))
    return ix * iy / max(1.0, (box[2] - box[0]) * (box[3] - box[1]))


def overlap_score(pbox, vbox):
    ix = max(0.0, min(pbox[2], vbox[2]) - max(pbox[0], vbox[0]))
    iy = max(0.0, min(pbox[3], vbox[3]) - max(pbox[1], vbox[1]))
    return ix * iy / max(1.0, (pbox[2] - pbox[0]) * (pbox[3] - pbox[1]))


def associate_riders(persons, vehicles, max_riders=3):
    """{vehicle index: [person index, ...]}: each person belongs to the ONE two-wheeler it sits on best."""
    out = {}
    for pi, p in enumerate(persons):
        best, best_s = None, 0.0
        for vi, v in enumerate(vehicles):
            if on_two_wheeler(p["box"], v["box"]):
                s = overlap_score(p["box"], v["box"])
                if s > best_s:
                    best, best_s = vi, s
        if best is not None:
            out.setdefault(best, []).append((best_s, pi))
    return {vi: [pi for _s, pi in sorted(lst, reverse=True)[:max_riders]] for vi, lst in out.items()}


def same_vehicle(a, b):
    """Two two-wheeler boxes of ONE frame on the same two-wheeler: the detector sometimes boxes a bike twice (the bike alone and
    the bike with its rider, or its front half) and the tracker keeps both ids (snapshots 2026-12-17 20:08:52 and 20:32:30:
    IoU 0.61 and 0.66; the second id crossed 0.25 s after the first and was reported "vehicle only")."""
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    i = ix * iy
    aa, ab = (a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])
    if i <= 0 or aa <= 0 or ab <= 0:
        return False
    small, big = min(aa, ab), max(aa, ab)
    return i / (aa + ab - i) >= DUP_IOU or (i / small >= DUP_INSIDE and small >= 0.3 * big)   # a far bike behind is much smaller


def group_two_wheelers(boxes):
    """Indices of one frame's two-wheeler boxes grouped by physical two-wheeler (same_vehicle, transitively)."""
    parent = list(range(len(boxes)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if same_vehicle(boxes[i], boxes[j]):
                parent[root(i)] = root(j)
    groups = {}
    for i in range(len(boxes)):
        groups.setdefault(root(i), []).append(i)
    return list(groups.values())


class _Vehicle:
    """Helmet evidence of ONE two-wheeler, shared by every track id the tracker gave it. Views of its approach wait in
    `pending` (only the best few by quality: bigger and sharper first); the judge thread judges the best one when it has
    time and `verdict` is decided again after every judged frame, so the answer is usually ready before the line. Nothing
    is collected after the crossing."""
    KEEP = 4                                    # views waiting to be judged
    MAX_FRAMES = 8                              # judged frames kept
    SATURATED = 4                               # this many clear, agreeing frames in a row: no more views needed

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = []
        self.frames = deque(maxlen=self.MAX_FRAMES)
        self.verdict = (helmet_judge.UNCERTAIN, "rider not judged")
        self.crossed_at = None                  # capture time of its crossing
        self.path = deque(maxlen=40)            # (t, x, y, size) of its bottom centre, for its speed
        self.near = False                       # a person was linked to it or close to it in some frame
        self.last_seen = 0.0

    def offer(self, view):
        with self.lock:
            self.pending.append(view)
            self.pending.sort(key=lambda v: -v["quality"])
            del self.pending[self.KEEP:]

    def undecided(self):
        return self.verdict[0] not in (helmet_judge.HELMET, helmet_judge.MISSING)

    def saturated(self):
        """Decided, and its last SATURATED judged frames all say so clearly (>= 0.6): more frames of this two-wheeler would not
        change the answer, so the judge's time goes to the others (simulated approach: 18 frames judged for a rider decided
        after the first)."""
        v = self.verdict[0]
        with self.lock:
            last = list(self.frames)[-self.SATURATED:]
        return v in (helmet_judge.HELMET, helmet_judge.MISSING) and len(last) == self.SATURATED and \
            all(e["verdict"] == v and min(hd["conf"] for hd in e["heads"]) >= 0.6 for e in last)

    def judge(self, n, params, decide_kw, extra=None):
        """Judge up to `n` waiting views, best first (plain pass). Then, only while still undecided, `extra` - the crossing
        frame - with the model's test-time augmentation (judge_view `augment`): the last resort at the line. When the crossing
        frame is the only frame of this two-wheeler ever judged, its plain pass comes first. Returns how many passes ran."""
        done = 0
        while done < n:
            with self.lock:
                view = self.pending.pop(0) if self.pending else None
            if view is None:
                break
            self.add(helmet_judge.judge_view(view, **params), decide_kw)
            done += 1
        if extra is not None and self.undecided():
            if not self.frames:
                self.add(helmet_judge.judge_view(extra, **params), decide_kw)
                done += 1
            if self.undecided():
                self.add(helmet_judge.judge_view(extra, augment=True, **params), decide_kw)
                done += 1
        return done

    def add(self, ev, decide_kw):
        with self.lock:
            self.frames.append(ev)
            self.verdict = helmet_judge.decide(list(self.frames), **decide_kw)

    def evidence(self):
        with self.lock:
            return list(self.frames)

    def speed(self, now):
        """Bike lengths per second over its last second of track; None = too little track to tell."""
        pts = [p for p in self.path if now - p[0] <= 1.0]
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < 0.15:
            return None
        (t0, x0, y0, s0), (t1, x1, y1, s1) = pts[0], pts[-1]
        return math.hypot(x1 - x0, y1 - y0) / max(1.0, (s0 + s1) / 2) / (t1 - t0)


def load_model():
    """The project's detector for this engine (own instance = own tracker). Same engine selection / fallback as the
    person+vehicle pipeline."""
    from ultralytics import YOLO
    from backend.detection import pipeline
    from backend.detection.tracker import install
    install()
    engine, path = config.resolve_engine()
    while True:
        try:
            imgsz = config.IMG_SIZE
            if engine == "rknn":
                imgsz, _p = pipeline.load_rknn_prereqs(path)
            model = YOLO(str(path), task="detect")
            if engine == "rknn":                      # load now so errors surface here and the engine can fall back
                model.predict(np.zeros((imgsz * 9 // 16, imgsz, 3), np.uint8), imgsz=imgsz, verbose=False)
            return model, engine, imgsz, path
        except Exception as exc:
            if engine == "pytorch":
                raise
            nxt, path = config.fallback_engine(engine)
            log.warning("%s could not be loaded (%s) - using %s", config.engine_label(engine), exc, config.engine_label(nxt))
            engine = nxt


class _JudgeWorker:
    """Runs the helmet judge on its own thread so the tracked 10 fps analysis never waits for it.
    Evidence jobs (frames while a two-wheeler approaches the line) are bounded and droppable; finalising a crossing is
    never dropped and runs first."""
    MAX_EVIDENCE = 6

    def __init__(self, name):
        self.cond = threading.Condition()
        self.evidence, self.final = deque(), deque()
        self.stats = {"judged": 0, "skippedBusy": 0, "finalised": 0, "ms": deque(maxlen=100), "errors": 0}
        self._stop = False
        self.thread = threading.Thread(target=self._run, name=(name or "cross") + "-judge", daemon=True)
        self.thread.start()

    def submit_evidence(self, fn):
        with self.cond:
            if len(self.evidence) >= self.MAX_EVIDENCE:
                self.stats["skippedBusy"] += 1
                return False
            self.evidence.append(fn)
            self.cond.notify()
        return True

    def submit_final(self, fn):
        with self.cond:
            self.final.append(fn)
            self.cond.notify()

    def close(self, wait=2.0):
        self.drain(wait)                               # crossings already on the line are finished, approach evidence is not
        with self.cond:
            self._stop = True
            self.evidence.clear()                      # nothing queued is worth finishing once the camera is gone
            self.cond.notify_all()
        if wait and self.thread is not threading.current_thread():
            self.thread.join(wait)                     # a job in flight must not touch shared state after we return

    def drain(self, wait=2.0):
        """Wait (bounded) until every queued final job has run."""
        end = time.time() + (wait or 0)
        while self.final and time.time() < end and self.thread.is_alive() and self.thread is not threading.current_thread():
            time.sleep(0.01)

    def pending(self):
        return len(self.evidence) + len(self.final)

    def _run(self):
        while True:
            with self.cond:
                while not self._stop and not self.final and not self.evidence:
                    self.cond.wait(0.5)
                if self._stop:
                    return
                fn, is_final = (self.final.popleft(), True) if self.final else (self.evidence.popleft(), False)
            t0 = time.perf_counter()
            try:
                fn()
                self.stats["finalised" if is_final else "judged"] += 1
            except Exception:
                self.stats["errors"] += 1
                log.exception("helmet judge job failed")
            self.stats["ms"].append((time.perf_counter() - t0) * 1000.0)


class _SaveWorker:
    """One thread that writes dataset-capture files; a bounded queue so the tracking thread never waits on the disk."""

    def __init__(self, name, maxsize=8):
        import queue
        self.q = queue.Queue(maxsize=maxsize)
        self.thread = threading.Thread(target=self._run, name=(name or "cross") + "-save", daemon=True)
        self.thread.start()

    def submit(self, fn):
        try:
            self.q.put_nowait(fn)
            return True
        except Exception:
            return False

    def close(self, wait=2.0):
        self.q.put(None)
        if self.thread is not threading.current_thread():
            self.thread.join(wait)

    def _run(self):
        while True:
            fn = self.q.get()
            if fn is None:
                return
            try:
                fn()
            except Exception:
                log.exception("dataset save job failed")


class _Module:
    """State of one active module (line, tracker, counters, history)."""

    def __init__(self, mid, cfg):
        self.mid, self.cfg, self.paused = mid, cfg, False
        self.tracker, self.tracker_key = None, None
        self.started = time.time()
        self.lock = threading.Lock()
        self.counts = {"in": 0, "out": 0} if mid == "pcross" else {"compliant": 0, "missing": 0, "unverified": 0, "vehicleOnly": 0}
        self.crossings = 0
        self.recent = deque(maxlen=RECENT_KEEP)
        self.minute = {}                            # epoch minute -> {"in": n, "out": n}
        self.flash = []                             # (t, tid, direction/verdict) for the live overlay
        self.ignored = 0
        self.last_event_at = None
        self.vehicles = {}                          # twhelmet: track id -> _Vehicle (several ids can share one two-wheeler)
        self.decision = {"readyBeforeLine": 0, "judgedAtLine": 0, "duplicateTracks": 0}
        self.captured = {}                          # twhelmet dataset capture: vehicle tid -> [saved count, last frame id]
        self.dataset = {"frames": 0, "tracks": 0, "errors": 0, "dir": None}
        self.last_boxes = []
        self.warnings = []

    def stats_windows(self, now):
        m = int(now // 60)
        out = {}
        for name, span in (("last1Min", 1), ("last5Min", 5), ("last60Min", 60)):
            agg = {"in": 0, "out": 0}
            for k, v in self.minute.items():
                if m - k < span:
                    agg["in"] += v["in"]
                    agg["out"] += v["out"]
            out[name] = agg
        return out


def _pinned(core):
    """Load the next model on this NPU core (RKNN only; ignored by every other engine)."""
    try:
        from backend.detection import rknn_runtime
        return rknn_runtime.pinned_core(core)
    except Exception:
        import contextlib
        return contextlib.nullcontext()


class CrossingEngine:
    """Frame pipeline: `depth` detection workers (each its own model = its own NPU core) take the newest frames and run the
    network in parallel; ONE tracking thread takes their results in frame order (ByteTrack needs the order) and runs the
    crossing rules. One camera therefore keeps all three RK3588 NPU cores busy instead of one."""

    def __init__(self, on_event, camera_id="", thread_name=None, target_fps=30.0, depth_max=None):
        self.on_event, self.camera_id, self.thread_name = on_event, camera_id, thread_name
        try:
            from backend.detection import rknn_runtime
            base = rknn_runtime.new_engine_base()
            core = lambda j: rknn_runtime.core_for(base, j)
        except Exception:
            core = lambda j: None
        with _pinned(core(0)):
            first = load_model()
        self.model, self.engine, self.imgsz, self.model_path = first
        self.models = [self.model]
        want = depth_max if depth_max is not None else config.pipeline_depth(self.engine)
        for j in range(1, max(1, int(want))):
            try:
                with _pinned(core(j)):
                    self.models.append(load_model()[0])
            except Exception as exc:                  # fewer workers, same results
                log.warning("camera %s: detection worker %d not started (%s)", camera_id, j + 1, exc)
                break
        self.depth = 1                                # workers allowed to run now (set_depth, follows the camera count)
        self._tracker = None
        self.names = {v: k for k, v in COCO.items()}
        self.mods = {}                              # module id -> _Module
        self.target_fps = float(target_fps)
        self._cfg_fps = float(config.AI_FPS_MAX)       # highest rate; the live rate comes from set_rate_cap()
        self._rate_cap = None
        self.every_frame = False
        self.lock = threading.Condition()
        self.job = None
        self._seq, self._next, self.inflight = 0, 0, 0   # frame order: numbers are given when a worker takes a frame
        self.ready, self._gap_since = {}, None            # finished detections waiting for their turn in the tracker
        self._stop = threading.Event()
        self._last_submit = 0.0
        self.frame_shape = None
        self.zone = None                            # pixel rectangle the detector looks at (None = whole picture), see _zone()
        self.result = None                          # drawing data of the last analysed frame
        self.m = {"submitted": 0, "processed": 0, "droppedReplaced": 0, "droppedStale": 0, "skippedInterval": 0, "errors": 0,
                  "lastError": None, "lastFrameId": None, "lastCapturedAt": None, "orderSkipped": 0}
        self.done_times = deque(maxlen=200)         # wall-clock end of each analysis (inference fps)
        self.infer_ms = deque(maxlen=200)           # model time per frame
        self.latency_ms = deque(maxlen=200)         # capture -> result (what the user waits)
        self.stage_ms = {}
        self.started = time.time()
        self.judger = _JudgeWorker(thread_name)
        self.saver = None                                   # dataset capture writer, created on first use
        self.workers = [threading.Thread(target=self._run, args=(j,), name=(thread_name or "cross") + f"-det{j}", daemon=True)
                        for j in range(len(self.models))]
        for w in self.workers:
            w.start()
        self.tracker_thread = threading.Thread(target=self._track_loop, name=(thread_name or "cross") + "-track", daemon=True)
        self.tracker_thread.start()

    def set_depth(self, n):
        """How many detection workers may run (1 .. models loaded). More workers = more frames in flight at once."""
        with self.lock:
            self.depth = max(1, min(len(self.models), int(n)))
            self.lock.notify_all()

    # ------------------------------------------------------------ config
    def set_module(self, mid, cfg, paused=False):
        with self.lock:
            mod = self.mods.get(mid)
            if mod is None:
                mod = self.mods[mid] = _Module(mid, cfg)
            mod.cfg, mod.paused = cfg, bool(paused)
            self._apply_fps()          # the rate is dynamic (services/ai_rate.py); a saved "targetFps" no longer pins it

    def set_rate_cap(self, fps):
        """Dynamic AI rate of this camera (backend/services/ai_rate.py): the interval gate follows it."""
        self._rate_cap = float(fps) if fps else None
        self._apply_fps()

    def _apply_fps(self):
        cap = self._rate_cap if self._rate_cap else self._cfg_fps
        # Two-wheeler helmet module "analyse every frame": the shared dynamic AI rate does not hold this camera back; every
        # frame the camera delivers is offered to the detector (it can still only go as fast as the model runs).
        self.every_frame = any(m.cfg.get("everyFrame") and not m.paused for m in self.mods.values() if m.mid == "twhelmet")
        self.target_fps = self._cfg_fps if self.every_frame else max(1.0, min(self._cfg_fps, cap))

    def remove_module(self, mid):
        with self.lock:
            self.mods.pop(mid, None)
            return len(self.mods)

    def reset(self, mid):
        with self.lock:
            old = self.mods.get(mid)
            if old:
                new = _Module(mid, old.cfg)
                new.paused = old.paused
                self.mods[mid] = new

    def close(self):
        self._stop.set()
        self.judger.close()
        if self.saver is not None:
            self.saver.close()
        with self.lock:
            self.lock.notify_all()

    # ------------------------------------------------------------ frames
    def submit(self, frame, captured_at, frame_id):
        """Newest frame wins. Returns True when the frame was taken for analysis."""
        now = time.monotonic()
        if not self.every_frame and now - self._last_submit < 1.0 / self.target_fps - 0.004:
            self.m["skippedInterval"] += 1
            return False
        with self.lock:
            if self.job is not None:
                self.m["droppedReplaced"] += 1      # the older waiting frame is gone; only the fresh one is analysed
            self.job = (frame, captured_at or time.time(), frame_id)
            self._last_submit = now
            self.m["submitted"] += 1
            self.lock.notify()
        return True

    def _run(self, idx=0):
        """Detection worker `idx`: newest frame in, raw detections out (parallel with the other workers)."""
        if self.thread_name:
            name_thread(self.thread_name)
        model = self.models[idx]
        while not self._stop.is_set():
            with self.lock:
                while not self._stop.is_set() and (self.job is None or idx >= self.depth):
                    self.lock.wait(0.5)
                if self._stop.is_set():
                    return
                (frame, captured_at, fid), self.job = self.job, None
                if time.time() - captured_at > MAX_AGE_SEC:
                    self.m["droppedStale"] += 1
                    continue
                seq, self._seq = self._seq, self._seq + 1
                self.inflight += 1
                mods = [m for m in self.mods.values() if not m.paused]
            item = None
            try:
                if mods:
                    raw, ms = self._infer(frame, mods, model)
                    item = (frame, captured_at, fid, raw, ms)
            except Exception as exc:
                self.m["errors"] += 1
                self.m["lastError"] = repr(exc)
                log.exception("line crossing detection failed")
            with self.lock:
                self.ready[seq] = item                   # None = nothing to track, but the number is used up
                self.inflight -= 1
                self.lock.notify_all()

    def _track_loop(self):
        """Tracking + rules, strictly in frame order."""
        if self.thread_name:
            name_thread(self.thread_name)
        while not self._stop.is_set():
            with self.lock:
                item = None
                while not self._stop.is_set():
                    if self._next in self.ready:
                        item = self.ready.pop(self._next)
                        self._next += 1
                        self._gap_since = None
                        break
                    if self.ready:                       # a later frame is done but this one is not: wait a little, then go on
                        now = time.time()
                        self._gap_since = self._gap_since or now
                        if now - self._gap_since > 2.0:
                            self._next = min(self.ready)
                            self.m["orderSkipped"] += 1
                            self._gap_since = None
                            continue
                    self.lock.wait(0.1)
            if item is None:
                continue
            frame, captured_at, fid, raw, ms = item
            try:
                self._finish(frame, captured_at, fid, self._assoc(raw, frame), ms, time.perf_counter() - ms / 1000.0)
            except Exception as exc:
                self.m["errors"] += 1
                self.m["lastError"] = repr(exc)
                log.exception("line crossing analysis failed")

    # ------------------------------------------------------------ analysis
    def _zone(self, mods, w, h):
        """Pixel rectangle (x1, y1, x2, y2) the detector looks at, or None = the whole frame. A module with `zoneAroundLine`
        asks for the bounding box of its line widened by `zoneMargin` (fraction of the picture); the union of all modules'
        zones is used, and any module without a zone makes it the whole frame. Why: the network input is fixed (640 px on the
        NPU), so a 1920 px wide picture is shrunk 3x and a rider 40 px tall shrinks to 13 px; looking only around the line
        keeps small, far riders large enough to be found."""
        rects = []
        for m in mods:
            c = m.cfg
            line = Line.from_cfg(c)
            if not c.get("zoneAroundLine") or line is None:
                return None
            mg = float(c.get("zoneMargin", 0.25))
            ax, ay, bx, by = line.px(w, h)
            rects.append((min(ax, bx) - mg * w, min(ay, by) - mg * h, max(ax, bx) + mg * w, max(ay, by) + mg * h))
        if not rects:
            return None
        x1 = max(0, int(min(r[0] for r in rects)))
        y1 = max(0, int(min(r[1] for r in rects)))
        x2 = min(w, int(max(r[2] for r in rects)))
        y2 = min(h, int(max(r[3] for r in rects)))
        if x2 - x1 < 160 or y2 - y1 < 160 or (x2 - x1) * (y2 - y1) > 0.85 * w * h:
            return None                                        # too small to be useful / nearly the whole picture anyway
        return x1, y1, x2, y2

    def _infer(self, frame, mods, model=None):
        """Network only (no tracking): returns (detections of this frame, model ms). Safe to run in parallel on different models."""
        classes, conf = set(), 1.0
        for m in mods:
            conf = min(conf, float(m.cfg.get("confidence", 0.35)))
            if m.mid == "pcross":
                classes.add(COCO["person"])
                if m.cfg.get("excludeRiders", True):
                    classes |= {COCO["motorcycle"], COCO["bicycle"]}
            else:
                classes |= {COCO["person"], COCO["motorcycle"]}
                if m.cfg.get("includeBicycles"):
                    classes.add(COCO["bicycle"])
        kw = dict(imgsz=self.imgsz, conf=conf, classes=sorted(classes), verbose=False)
        if config.NMS_IOU is not None:
            kw["iou"] = config.NMS_IOU
        fh, fw = frame.shape[:2]
        zone = self._zone(mods, fw, fh)
        self.zone = zone
        t0 = time.perf_counter()
        with gated():
            r = (model or self.model).predict(frame if zone is None else frame[zone[1]:zone[3], zone[0]:zone[2]], **kw)[0]
        ms = (time.perf_counter() - t0) * 1000.0
        boxes = r.boxes.cpu().numpy()
        if zone is not None and len(boxes):
            from ultralytics.engine.results import Boxes
            data = np.array(boxes.data, dtype=np.float32).copy()
            data[:, [0, 2]] += zone[0]
            data[:, [1, 3]] += zone[1]
            boxes = Boxes(data, (fh, fw))                       # back in full-picture pixels, same shape of object the tracker expects
        return boxes, ms

    def _assoc(self, raw, frame):
        """ByteTrack association of one frame's detections (call in frame order only) -> detections with track ids."""
        if self._tracker is None:
            from backend.detection.tracker import install
            from ultralytics.trackers import track as ul_track
            from ultralytics.utils import YAML, IterableSimpleNamespace
            from ultralytics.utils.checks import check_yaml
            install()
            cfg = IterableSimpleNamespace(**YAML.load(check_yaml(str(config.TRACKER_CONFIG))))
            cfg.device = "cpu"
            self._tracker = ul_track.TRACKER_MAP[cfg.tracker_type](args=cfg)
        tracks = self._tracker.update(raw, frame)
        dets = []
        for row in tracks:                                   # x1 y1 x2 y2 track_id score class index
            dets.append({"tid": int(row[4]), "cls": self.names.get(int(row[6]), "?"),
                         "box": [float(v) for v in row[:4]], "conf": float(row[5])})
        return dets

    def _detect(self, frame, mods):
        """Network + tracking in one call (used by process(); the pipeline runs the two halves on different threads)."""
        raw, ms = self._infer(frame, mods)
        return self._assoc(raw, frame), ms

    def _tracker_for(self, mod, w, h):
        c = mod.cfg
        line = Line.from_cfg(c)
        key = (w, h, None if line is None else (line.x1, line.y1, line.x2, line.y2), c.get("refPoint", "bottom"),
               c.get("minTrackFrames", 3), c.get("hysteresis", 0.05), c.get("recrossSec", 2.0), c.get("handoverSec", 1.0), c.get("dedupeSec", 1.0), c.get("endExtend", 0.5))
        if mod.tracker_key != key:
            keep = mod.tracker.stats if mod.tracker is not None and mod.tracker_key and mod.tracker_key[0:2] == key[0:2] else None
            mod.tracker = CrossingTracker(line, w, h, ref=c.get("refPoint", "bottom"), min_frames=c.get("minTrackFrames", 3),
                                          hysteresis=c.get("hysteresis", 0.05), recross_sec=c.get("recrossSec", 2.0),
                                          handover_sec=c.get("handoverSec", 1.0), dedupe_sec=c.get("dedupeSec", 1.0),
                                          end_extend=float(c.get("endExtend", 0.5))) if line else None
            if keep is not None and mod.tracker is not None:
                mod.tracker.stats.update(keep)       # a line edit keeps the reliability numbers of the session
            mod.tracker_key = key
            mod.warnings = []
            if line is not None and line.aspect_mismatch(w, h):
                mod.warnings.append(f"The line was drawn on {line.ref_w}x{line.ref_h}; this stream is {w}x{h} (different aspect): check the line")
        return mod.tracker

    def process(self, frame, captured_at, fid):
        t_start = time.perf_counter()
        h, w = frame.shape[:2]
        self.frame_shape = (h, w)
        with self.lock:
            mods = [m for m in self.mods.values() if not m.paused]
        if not mods:
            return
        dets, infer = self._detect(frame, mods)
        self._finish(frame, captured_at, fid, dets, infer, t_start)

    def _finish(self, frame, captured_at, fid, dets, infer, t_start):
        h, w = frame.shape[:2]
        self.frame_shape = (h, w)
        with self.lock:
            mods = [m for m in self.mods.values() if not m.paused]
        if not mods:
            return
        persons = [d for d in dets if d["cls"] == "person"]
        bikes = [d for d in dets if d["cls"] in ("motorcycle", "bicycle")]
        riders = associate_riders(persons, bikes)
        rider_idx = {pi for lst in riders.values() for pi in lst}
        draw = {}
        for mod in mods:
            tr = self._tracker_for(mod, w, h)
            if tr is None:
                mod.warnings = ["No line drawn: draw it on the live picture"]
                draw[mod.mid] = {"boxes": []}
                if mod.mid == "twhelmet" and (mod.cfg.get("captureDataset") or config.TWHELMET_COLLECT_MODE):
                    use_idx = self._two_wheelers(mod, bikes, h)                 # dataset capture needs no line
                    self._capture_dataset(mod, frame, bikes, use_idx, persons, riders, captured_at, fid, w, h)
                    draw[mod.mid] = {"boxes": [(bikes[i]["box"], f"{bikes[i]['cls']} {bikes[i]['tid']}", (255, 170, 0), bikes[i]["tid"]) for i in use_idx]}
                    mod.last_boxes = draw[mod.mid]["boxes"]
                continue
            if mod.mid == "pcross":
                draw[mod.mid] = self._pcross(mod, tr, frame, persons, rider_idx, captured_at, fid, w, h)
            else:
                draw[mod.mid] = self._twhelmet(mod, tr, frame, persons, bikes, riders, captured_at, fid, w, h)
        done = time.time()
        self.result = {"shape": (h, w), "t": done, "mods": draw}
        total = (time.perf_counter() - t_start) * 1000.0
        self.m.update(processed=self.m["processed"] + 1, lastFrameId=fid, lastCapturedAt=captured_at, lastDoneWall=done)
        self.done_times.append(done)
        self.infer_ms.append(infer)
        self.latency_ms.append((done - captured_at) * 1000.0)
        self.stage_ms = {"inference": round(infer, 1), "rules": round(total - infer, 1)}

    # ---- person line crossing & counting
    def _pcross(self, mod, tr, frame, persons, rider_idx, captured_at, fid, w, h):
        c = mod.cfg
        min_h = float(c.get("minBoxFrac", 0.04)) * h
        conf = float(c.get("confidence", 0.35))
        use = []
        for i, p in enumerate(persons):
            if p["conf"] < conf or p["box"][3] - p["box"][1] < min_h:
                continue
            if c.get("excludeRiders", True) and i in rider_idx:
                continue
            use.append(p)
        events = tr.update(use, captured_at, fid)
        boxes = [(p["box"], f"P{p['tid']}" if p["tid"] is not None else "P?", (0, 200, 255), p["tid"]) for p in use]
        mod.last_boxes = boxes
        direction = c.get("direction", "both")
        for ev in events:
            if direction != "both" and ev["direction"] != direction:
                mod.ignored += 1
                continue
            mod.counts[ev["direction"]] += 1
            mod.crossings += 1
            self._record(mod, ev, captured_at)
            ev.update(module="pcross", label="Person IN" if ev["direction"] == IN else "Person OUT",
                      counts=dict(mod.counts), capturedAt=captured_at, frameShape=(h, w))
            snap = self._snapshot(frame, mod, boxes, ev, (h, w), f"Person {ev['direction'].upper()}  P{ev['tid']}")
            self._emit(mod, ev, snap, frame)
        return {"boxes": boxes, "tracker": tr}

    def _record(self, mod, ev, captured_at, flash=True):
        mod.last_event_at = captured_at
        if flash:
            mod.flash.append((captured_at, ev["tid"], ev["direction"]))
            mod.flash = mod.flash[-8:]
        if mod.mid == "pcross":
            b = mod.minute.setdefault(int(captured_at // 60), {"in": 0, "out": 0})
            b[ev["direction"]] += 1
            for k in [k for k in mod.minute if int(captured_at // 60) - k > 70]:
                mod.minute.pop(k, None)
        mod.recent.appendleft({"at": now_iso(captured_at), "trackId": ev["tid"], "direction": ev["direction"], "frameId": ev["frameId"],
                               "verdict": ev.get("verdict"), "label": ev.get("label")})

    def _emit(self, mod, ev, snap, frame):
        try:
            self.on_event(mod.mid, ev, snap, frame)
        except Exception:
            log.exception("crossing event handler failed")

    # ---- two-wheeler helmet at the line
    @staticmethod
    def _two_wheelers(mod, bikes, h):
        """Indices of the detections this module acts on: motorcycles (bicycles if asked), above its confidence and size."""
        c = mod.cfg
        conf = float(c.get("confidence", 0.35))
        return [i for i, b in enumerate(bikes) if b["conf"] >= conf and (b["cls"] == "motorcycle" or c.get("includeBicycles"))
                and b["box"][3] - b["box"][1] >= float(c.get("minBoxFrac", 0.05)) * h]

    @staticmethod
    def _judge_params(c):
        """(judge_view keywords, decide keywords) from the module settings."""
        return (dict(min_head_px=int(c.get("minHeadPx", helmet_judge.MIN_HEAD_PX)), min_conf=float(c.get("headMinConf", helmet_judge.HEAD_MIN_CONF)),
                     plate_conf=float(c.get("plateMinConf", 0.35))),
                dict(min_score=float(c.get("decideMinScore", helmet_judge.DECIDE_MIN_SCORE)), min_no_rider=int(c.get("minNoRiderVotes", 3))))

    @staticmethod
    def rider_scene(members, bikes, persons, riders, linked, h, w):
        """One physical two-wheeler (`members` = its boxes, indices into `bikes`) in one frame -> (its box: the member boxes
        joined, boxes of the persons linked to it, boxes of persons whose heads must not count for it - riders of other bikes
        and, once its own rider is known, persons standing by -, whether a person not linked to any bike is close to it)."""
        box = [min(bikes[i]["box"][0] for i in members), min(bikes[i]["box"][1] for i in members),
               max(bikes[i]["box"][2] for i in members), max(bikes[i]["box"][3] for i in members)]
        on = [pi for i in members for pi in riders.get(i, [])]
        rboxes = [persons[pi]["box"] for pi in on]
        area = helmet_judge.bike_rider_box(box, h, w)
        near = any(_inside_frac(persons[pi]["box"], area) >= 0.3 for pi in range(len(persons)) if pi not in linked)
        others = [persons[pi]["box"] for pi in range(len(persons)) if pi not in on and (pi in linked or rboxes)]
        return box, rboxes, others, near

    @staticmethod
    def _vehicle_for(mod, tids):
        """The evidence of the two-wheeler that carries these track ids (one physical bike, see same_vehicle). A new id joins the
        two-wheeler it was grouped with; two two-wheelers that already had evidence of their own are never merged (two bikes
        that overlap in the picture for a moment) - None then, and that frame is not judged."""
        known = {id(mod.vehicles[t]): mod.vehicles[t] for t in tids if t in mod.vehicles}
        if len(known) > 1:
            return None
        ve = next(iter(known.values())) if known else _Vehicle()
        for t in tids:
            mod.vehicles.setdefault(t, ve)
        return ve

    def _twhelmet(self, mod, tr, frame, persons, bikes, riders, captured_at, fid, w, h):
        c = mod.cfg
        use_idx = self._two_wheelers(mod, bikes, h)
        use = [bikes[i] for i in use_idx]
        line = Line.from_cfg(c)
        params, decide_kw = self._judge_params(c)
        every = max(1, int(c.get("judgeEvery", 1)))
        budget = int(c.get("maxJudgePerFrame", 2))
        linked = {pi for lst in riders.values() for pi in lst}
        # 1. one entry per physical two-wheeler (duplicate track ids joined) with the persons on it
        seen, approach = {}, []
        for g in group_two_wheelers([bikes[i]["box"] for i in use_idx]):
            members = [use_idx[k] for k in g]
            tids = [bikes[i]["tid"] for i in members if bikes[i]["tid"] is not None]
            ve = self._vehicle_for(mod, tids) if tids else None
            if ve is None:
                continue
            box, rboxes, others, near = self.rider_scene(members, bikes, persons, riders, linked, h, w)
            ve.last_seen = captured_at
            ve.path.append((captured_at, (box[0] + box[2]) / 2, box[3], max(box[2] - box[0], box[3] - box[1])))
            ve.near = ve.near or bool(rboxes) or near
            for t in tids:
                seen[t] = (ve, box, rboxes, others, near)
            # 2. evidence before the line: from where the two-wheeler is big enough to show a judgeable head until the line
            if config.TWHELMET_COLLECT_MODE or ve.crossed_at is not None or line is None or ve.saturated():
                continue
            dist = abs(line.signed(((box[0] + box[2]) / 2, box[3]), w, h))
            if box[3] - box[1] >= 3 * params["min_head_px"] and dist <= max(4.0 * (box[3] - box[1]), 0.4 * h):
                approach.append((dist / max(1.0, box[3] - box[1]), ve, box, rboxes, others, near))
        if (fid or 0) % every == 0:
            for _d, ve, box, rboxes, others, near in sorted(approach, key=lambda a: a[0]):     # nearest to the line first
                if budget <= 0:
                    break
                view = helmet_judge.make_view(frame, box, rboxes, others, near, fid=fid, t=captured_at)
                if view is None:
                    continue
                ve.offer(view)                  # kept if among its best few: judged by the judge thread when free, or at the line
                budget -= 1
                self.judger.submit_evidence(lambda ve=ve: ve.crossed_at is None and ve.judge(1, params, decide_kw))
        events = tr.update(use, captured_at, fid)
        boxes, zones = [], []
        for vi in use_idx:
            v = bikes[vi]
            ent = seen.get(v["tid"])
            verdict = ent[0].verdict[0] if ent else helmet_judge.UNCERTAIN
            judged = verdict in (helmet_judge.HELMET, helmet_judge.MISSING)
            boxes.append((v["box"], f"{v['cls']} {v['tid']}" + (" " + verdict if judged else "") if v["tid"] is not None else v["cls"],
                          VERDICT_BGR[verdict] if judged else (255, 170, 0), v["tid"]))
            if judged and not any(z[2] is ent[0] for z in zones):
                zones.append((helmet_judge.rider_zone(ent[1], ent[2], h, w), verdict, ent[0]))
            for pi in riders.get(vi, []):
                boxes.append((persons[pi]["box"], "rider", (200, 120, 40), None))
        mod.last_boxes = boxes
        if c.get("captureDataset") or config.TWHELMET_COLLECT_MODE:
            self._capture_dataset(mod, frame, bikes, use_idx, persons, riders, captured_at, fid, w, h)
        direction = c.get("direction", "both")
        window = max(1.0, float(c.get("dedupeSec", 1.0)))
        for ev in events:
            if direction != "both" and ev["direction"] != direction:
                mod.ignored += 1
                continue
            ve, box, rboxes, others, near = seen.get(ev["tid"]) or (self._vehicle_for(mod, [ev["tid"]]) or _Vehicle(), ev["box"], [], [], False)
            if ve.crossed_at is not None and captured_at - ve.crossed_at <= window:
                mod.decision["duplicateTracks"] += 1         # a second track id of a two-wheeler that has just crossed: one crossing
                continue
            ve.crossed_at = captured_at
            view = helmet_judge.make_view(frame, box, rboxes, others, near, fid=fid, t=captured_at)   # judged only if the approach did not decide
            mod.flash.append((captured_at, ev["tid"], ev["direction"]))
            mod.flash = mod.flash[-8:]
            ev.update(module="twhelmet", capturedAt=captured_at, frameShape=(h, w), ridersLinked=len(rboxes),
                      zone=[round(v, 1) for v in helmet_judge.rider_zone(box, rboxes, h, w)])
            self.judger.submit_final(lambda ev=ev, ve=ve, view=view, boxes=list(boxes), frame=frame, mod=mod:
                                     self._finalise_twhelmet(mod, ev, ve, view, boxes, frame, (h, w)))
        for t in [t for t, ve in mod.vehicles.items() if tr.tracks.get(t) is None and captured_at - ve.last_seen > 3.0]:
            mod.vehicles.pop(t, None)               # forget two-wheelers the tracker has dropped
        return {"boxes": boxes, "zones": zones, "tracker": tr}

    def _capture_dataset(self, mod, frame, bikes, use_idx, persons, riders, captured_at, fid, w, h):
        """Dataset capture (setting captureDataset): save clean frames of every tracked two-wheeler, anywhere in the
        picture, for labelling and training - no overlays, no judging involved. Per track up to `capturePerTrack` frames,
        at least `captureEveryFrames` frames apart (so the same bike is kept at several sizes as it approaches), only
        while its box is at least `captureMinHeight` px tall and only after it has moved `captureMinTravel` of its own size
        from where its track began (0 = parked bikes too; field 2026-11-02: 4 of 5 frames were the parked row). Next to each JPEG a YOLO label file pre-fills the `bike`
        boxes (class 0 of the rider model) and a .json lists the riders the person detector linked - to be corrected by
        a person, never used as truth. Saving runs on its own thread (bounded queue) so tracking never waits on the disk."""
        c = mod.cfg
        per_track = int(c.get("capturePerTrack", 4)); every = int(c.get("captureEveryFrames", 5))
        min_h = float(c.get("captureMinHeight", 60))
        min_travel = float(c.get("captureMinTravel", 0.5))     # in units of the bike's own size; 0 = parked bikes too
        root = Path(config.SNAPSHOT_DIR) / "twhelmet_dataset" / f"{datetime.fromtimestamp(captured_at):%Y-%m-%d}"
        mod.dataset["dir"] = str(root)
        todo = []
        for vi in use_idx:
            v = bikes[vi]
            if v["tid"] is None or v["box"][3] - v["box"][1] < min_h:
                continue
            cx, cy = (v["box"][0] + v["box"][2]) / 2, (v["box"][1] + v["box"][3]) / 2
            st = mod.captured.setdefault(v["tid"], [0, -10 ** 9, (cx, cy)])     # [saved, last frame, where the track started]
            if st[0] >= per_track or (fid or 0) - st[1] < every:
                continue
            size = max(v["box"][2] - v["box"][0], v["box"][3] - v["box"][1], 1.0)
            if min_travel > 0 and math.hypot(cx - st[2][0], cy - st[2][1]) < min_travel * size:
                continue                                         # parked (or not yet moved): a row of parked bikes is one picture, not 300
            st[0] += 1
            st[1] = fid or 0
            if st[0] == 1:
                mod.dataset["tracks"] += 1
            todo.append((v, [persons[pi] for pi in riders.get(vi, [])]))
        if not todo:
            return
        if len(mod.captured) > 500:                      # forget old tracks
            for k in list(mod.captured)[:-200]:
                mod.captured.pop(k, None)
        bike_lines = [f"0 {(b['box'][0] + b['box'][2]) / 2 / w:.6f} {(b['box'][1] + b['box'][3]) / 2 / h:.6f} "
                      f"{(b['box'][2] - b['box'][0]) / w:.6f} {(b['box'][3] - b['box'][1]) / h:.6f}"
                      for b in (bikes[i] for i in use_idx) if b["tid"] is not None]
        img = frame.copy()
        meta = {"camera": self.camera_id, "capturedAt": now_iso(captured_at), "frameId": fid, "frameSize": [w, h],
                "twoWheelers": [{"tid": v["tid"], "box": [round(x, 1) for x in v["box"]], "conf": round(float(v["conf"]), 3),
                                 "riders": [{"tid": p["tid"], "box": [round(x, 1) for x in p["box"]]} for p in ps]} for v, ps in todo]}
        cam = re.sub(r"[^A-Za-z0-9]+", "-", str(self.camera_id or "cam")).strip("-") or "cam"
        name = f"{cam}_{datetime.fromtimestamp(captured_at):%Y%m%d_%H%M%S}_{int((captured_at % 1) * 1000):03d}_f{fid or 0}_t{todo[0][0]['tid']}"

        def save(img=img, meta=meta, lines=bike_lines, name=name, root=root, mod=mod):
            try:
                root.mkdir(parents=True, exist_ok=True)
                ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if not ok:
                    raise OSError("JPEG encode failed")
                (root / f"{name}.jpg").write_bytes(buf.tobytes())
                (root / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
                (root / f"{name}.json").write_text(json.dumps(meta))
                mod.dataset["frames"] += 1
            except OSError as exc:
                mod.dataset["errors"] += 1
                log.warning("dataset capture failed: %s", exc)
        if self.saver is None:
            self.saver = _SaveWorker(self.thread_name)
        if not self.saver.submit(save):
            mod.dataset["errors"] += 1

    def _vehicle_only(self, mod, ev, ve):
        """"Vehicle only" is the exception, never the fallback: every judged frame found nobody on the two-wheeler AND no person
        was ever linked to it or close to it AND it is big enough that a rider's head would have been found AND it barely
        moves (a parked bike nudged over the line by box jitter). A two-wheeler that rides across the line has a rider, seen
        or not (snapshots 2026-12-17 20:32:30 / 20:32:44: blurred riders on moving bikes were reported "vehicle only")."""
        c = mod.cfg
        bh = float(ev["box"][3] - ev["box"][1]) if ev.get("box") else 0.0
        speed = ve.speed(ev["capturedAt"])
        ev["speed"] = None if speed is None else round(speed, 2)
        if ve.near:
            return helmet_judge.UNCERTAIN, "a person was on or next to the two-wheeler, head not found"
        if bh < 4 * int(c.get("minHeadPx", helmet_judge.MIN_HEAD_PX)):
            return helmet_judge.UNCERTAIN, "two-wheeler too small to tell whether it has a rider"
        if speed is None or speed > float(c.get("vehicleOnlyMaxSpeed", 0.3)):
            return helmet_judge.UNCERTAIN, "moving two-wheeler, rider not seen"
        return helmet_judge.NO_RIDER, "two-wheeler without a rider (nobody on or near it, not moving)"

    @staticmethod
    def _plate(evs, box):
        """Best number plate seen on the two-wheeler in its judged frames, placed on its box at the crossing (the plate keeps its
        place on the bike). None when the rider model cannot see plates or the plate check is off."""
        plates = [(e["plate"], e["bike"]) for e in evs if e.get("plate") is not None]
        if not plates:
            return None
        hit = [(p, b) for p, b in plates if p["detected"]]
        if not hit:
            return {"detected": False, "conf": None, "box": None}
        p, b = max(hit, key=lambda pb: pb[0]["conf"])
        sx, sy = (box[2] - box[0]) / max(1.0, b[2] - b[0]), (box[3] - box[1]) / max(1.0, b[3] - b[1])
        x1, y1, x2, y2 = p["box"]
        return {"detected": True, "conf": p["conf"], "box": [round(box[0] + (x1 - b[0]) * sx, 1), round(box[1] + (y1 - b[1]) * sy, 1),
                                                           round(box[0] + (x2 - b[0]) * sx, 1), round(box[1] + (y2 - b[1]) * sy, 1)]}

    def _finalise_twhelmet(self, mod, ev, ve, view, boxes, frame, shape):
        """Judge thread: the verdict of one crossing from the evidence collected BEFORE the line - nothing waits for frames
        after it. When the approach already decided, nothing is judged here (no inference at the crossing); otherwise the best
        views still waiting (FINAL_VIEWS) and the crossing frame itself are judged now and the evidence decided again.
        Outcome (ev["category"]): "Helmet Detected" when every rider shows helmet evidence, "Helmet Not Detected" when any
        rider shows no-helmet evidence, "Only Vehicle Detected" when nobody was ever on or near a parked two-wheeler (see
        _vehicle_only), else unverified (category None): no usable view of a head, too weak or contradicting evidence."""
        c = mod.cfg
        params, decide_kw = self._judge_params(c)
        if config.TWHELMET_COLLECT_MODE:
            verdict, why = helmet_judge.UNCERTAIN, "helmet check paused: data-collection mode (AIV_TWHELMET_COLLECT=0 to resume)"
        else:
            verdict, why = ve.verdict
            if verdict in (helmet_judge.HELMET, helmet_judge.MISSING):
                mod.decision["readyBeforeLine"] += 1
            else:
                ve.judge(FINAL_VIEWS, params, decide_kw, extra=view)
                verdict, why = ve.verdict
                mod.decision["judgedAtLine"] += 1
            if verdict == helmet_judge.NO_RIDER:
                verdict, why = self._vehicle_only(mod, ev, ve)
        evs = [] if config.TWHELMET_COLLECT_MODE else ve.evidence()
        rl = helmet_judge.riders_summary(evs)
        plate = self._plate(evs, ev["box"]) if c.get("detectPlate", True) else None
        if plate and plate["detected"]:
            boxes = list(boxes) + [(plate["box"], f"plate {plate['conf']:.2f}", (0, 255, 255), None)]
        key = {helmet_judge.HELMET: "compliant", helmet_judge.MISSING: "missing", helmet_judge.NO_RIDER: "vehicleOnly"}.get(verdict, "unverified")
        label = {"compliant": "Helmet compliant", "missing": "Helmet missing", "unverified": "Helmet unverified", "vehicleOnly": "Vehicle only"}[key]
        with mod.lock:
            mod.counts[key] += 1
            mod.crossings += 1
            ev.update(label=label, verdict=verdict, category=CATEGORY.get(verdict), confirmed=verdict in CATEGORY, why=why, riders=rl,
                      framesJudged=len(evs), plate=plate, counts=dict(mod.counts), judge=helmet_judge.status())
            self._record(mod, ev, ev["capturedAt"], flash=False)
        snap = self._snapshot(frame, mod, boxes, ev, shape, f"{label.upper()}  {ev['cls']} {ev['tid']}  {ev['direction'].upper()}",
                              color=VERDICT_BGR[verdict], zone=ev.get("zone"))
        self._emit(mod, ev, snap, frame)

    # ------------------------------------------------------------ drawing
    def _draw_line(self, img, mod, w, h, thick=3):
        line = Line.from_cfg(mod.cfg)
        if line is None:
            return
        col = COLORS[mod.mid]
        ax, ay, bx, by = (int(v) for v in line.px(w, h))
        cv2.line(img, (ax, ay), (bx, by), col, thick, cv2.LINE_AA)
        mx, my = (ax + bx) // 2, (ay + by) // 2
        nx, ny = line.arrow_normal(w, h)
        L = max(18, int(0.05 * min(w, h)))
        d = mod.cfg.get("direction", "both")
        for sign, name in ((1, "IN"), (-1, "OUT")):
            if d not in ("both", name.lower()):
                continue
            tip = (int(mx + sign * nx * L * 1.6), int(my + sign * ny * L * 1.6))
            cv2.arrowedLine(img, (mx, my), tip, col, max(2, thick - 1), cv2.LINE_AA, tipLength=0.35)
            cv2.putText(img, name, (tip[0] + 4, tip[1] + 4), cv2.FONT_HERSHEY_SIMPLEX, 0.5 * max(1.0, w / 1280), col, 1, cv2.LINE_AA)
        cv2.circle(img, (ax, ay), 5, col, -1, cv2.LINE_AA)
        cv2.circle(img, (bx, by), 5, col, -1, cv2.LINE_AA)
        cv2.putText(img, "A", (ax + 6, ay - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv2.LINE_AA)
        cv2.putText(img, "B", (bx + 6, by - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv2.LINE_AA)

    def _snapshot(self, frame, mod, boxes, ev, shape, title, color=None, zone=None):
        img = frame.copy()
        h, w = shape
        self._draw_line(img, mod, w, h)
        if zone is not None and color is not None:
            _zone_mark(img, zone, color, ZONE_TAG.get(ev.get("verdict")), thick=4)
        for box, label, col, tid in boxes:
            hit = tid is not None and tid == ev["tid"]
            x1, y1, x2, y2 = (int(v) for v in box)
            cv2.rectangle(img, (x1, y1), (x2, y2), color if (hit and color) else col, (2 if zone is not None else 4) if hit else 1)
            cv2.putText(img, label, (x1, max(12, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv2.LINE_AA)
        px, py = (int(v) for v in ev["point"])
        cv2.circle(img, (px, py), 7, (0, 0, 255), -1, cv2.LINE_AA)
        stamp = datetime.fromtimestamp(ev["capturedAt"]).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        text = f"{title}   frame {ev['frameId']}   {stamp}"
        scale = max(0.5, w / 1700)
        (tw, th), _b = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
        cv2.rectangle(img, (0, 0), (min(w, tw + 20), th + 18), (0, 0, 0), -1)
        cv2.putText(img, text, (10, th + 8), cv2.FONT_HERSHEY_SIMPLEX, scale, color or COLORS[mod.mid], 2, cv2.LINE_AA)
        return img

    def draw(self, annotated):
        res = self.result
        if res is None or time.time() - res["t"] > 3.0:
            res = None
        ah, aw = annotated.shape[:2]
        for mid, mod in list(self.mods.items()):
            self._draw_line(annotated, mod, aw, ah, thick=2)
        zn = self.zone
        if zn is not None and res is not None:
            sx_, sy_ = aw / res["shape"][1], ah / res["shape"][0]
            x1, y1, x2, y2 = int(zn[0] * sx_), int(zn[1] * sy_), int(zn[2] * sx_), int(zn[3] * sy_)
            for k in range(x1, x2, 16):                          # dashed outline: where the detector is looking
                cv2.line(annotated, (k, y1), (min(k + 8, x2), y1), (160, 160, 160), 1)
                cv2.line(annotated, (k, y2 - 1), (min(k + 8, x2), y2 - 1), (160, 160, 160), 1)
            for k in range(y1, y2, 16):
                cv2.line(annotated, (x1, k), (x1, min(k + 8, y2)), (160, 160, 160), 1)
                cv2.line(annotated, (x2 - 1, k), (x2 - 1, min(k + 8, y2)), (160, 160, 160), 1)
        if res is None:
            return annotated
        h, w = res["shape"]
        sx, sy = aw / w, ah / h
        now = time.time()
        for mid, d in res["mods"].items():
            mod = self.mods.get(mid)
            if mod is None:
                continue
            for zbox, verdict, _ve in d.get("zones", []):           # two-wheeler helmet: GREEN zone = helmet, RED zone = no helmet
                _zone_mark(annotated, [zbox[0] * sx, zbox[1] * sy, zbox[2] * sx, zbox[3] * sy], VERDICT_BGR[verdict], ZONE_TAG[verdict], thick=2)
            flashing = {tid for t, tid, _d in mod.flash if now - t <= FLASH_SEC}
            for box, label, col, tid in d.get("boxes", []):
                x1, y1, x2, y2 = int(box[0] * sx), int(box[1] * sy), int(box[2] * sx), int(box[3] * sy)
                hot = tid is not None and tid in flashing
                # a crossing flashes: red for a person crossing; a two-wheeler keeps its verdict colour (white while it is still judged)
                hot_col = (0, 0, 255) if mid == "pcross" else (col if col != COLORS["twhelmet"] else (255, 255, 255))
                cv2.rectangle(annotated, (x1, y1), (x2, y2), hot_col if hot else col, 3 if hot else 1)
                cv2.putText(annotated, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, col, 1, cv2.LINE_AA)
        return annotated

    # ------------------------------------------------------------ status
    def metrics(self):
        now = time.time()
        ts = [t for t in self.done_times if now - t <= 5.0]
        fps = (len(ts) - 1) / (ts[-1] - ts[0]) if len(ts) >= 2 and ts[-1] > ts[0] else (0.0 if not ts else None)
        inf = sorted(self.infer_ms)
        lat = sorted(self.latency_ms)
        pick = lambda a, q: round(a[min(len(a) - 1, int(q * len(a)))], 1) if a else None
        m = self.m
        seen = m["processed"] + m["droppedReplaced"] + m["droppedStale"]
        return {"targetFps": round(self.target_fps, 1), "inferenceFps": None if fps is None else round(fps, 2),
                "inferenceMsAvg": round(sum(inf) / len(inf), 1) if inf else None, "inferenceMsP95": pick(inf, 0.95),
                "latencyMsAvg": round(sum(lat) / len(lat), 1) if lat else None, "latencyMsP95": pick(lat, 0.95),
                "stageMs": dict(self.stage_ms), "queueSize": 1, "queueDepthNow": 0 if self.job is None else 1,
                "framesSubmitted": m["submitted"], "framesProcessed": m["processed"], "framesDropped": m["droppedReplaced"] + m["droppedStale"],
                "droppedReplaced": m["droppedReplaced"], "droppedStale": m["droppedStale"], "skippedInterval": m["skippedInterval"],
                "droppedPct": round(100.0 * (m["droppedReplaced"] + m["droppedStale"]) / seen, 1) if seen else 0.0,
                "errors": m["errors"], "lastError": m["lastError"], "lastFrameId": m["lastFrameId"],
                "judge": {"queued": self.judger.pending(), "evidenceJudged": self.judger.stats["judged"],
                          "evidenceSkippedBusy": self.judger.stats["skippedBusy"], "crossingsFinalised": self.judger.stats["finalised"],
                          "msAvg": round(sum(self.judger.stats["ms"]) / len(self.judger.stats["ms"]), 1) if self.judger.stats["ms"] else None,
                          "errors": self.judger.stats["errors"]},
                "zone": None if self.zone is None else list(self.zone),
                "pipeline": {"depth": self.depth, "workers": len(self.models), "inFlight": self.inflight, "orderSkipped": m["orderSkipped"]},
                "model": self.model_path.name if hasattr(self.model_path, "name") else str(self.model_path), "engine": self.engine,
                "uptimeSec": round(now - self.started, 1)}

    def view(self, mid):
        mod = self.mods.get(mid)
        if mod is None:
            return None
        now = time.time()
        tr = mod.tracker
        out = {"module": mid, "since": now_iso(mod.started), "counts": dict(mod.counts), "crossings": mod.crossings, "ignoredDirection": mod.ignored,
               "recent": list(mod.recent)[:30], "lastEventAt": now_iso(mod.last_event_at) if mod.last_event_at else None,
               "line": mod.cfg.get("line"), "direction": mod.cfg.get("direction", "both"), "warnings": list(mod.warnings),
               "frame": {"width": self.frame_shape[1], "height": self.frame_shape[0]} if self.frame_shape else None,
               "metrics": self.metrics(), "tracking": tr.reliability() if tr else None,
               "tracksNow": [b[3] for b in mod.last_boxes if b[3] is not None]}
        if tr:
            out["tracking"]["suppressed"] = {"duplicate": tr.stats["duplicatesSuppressed"], "cooldown": tr.stats["cooldownSuppressed"],
                                              "shortTrack": tr.stats["shortSuppressed"], "pathAroundLineEnd": tr.stats["aroundEnd"]}
        if mid == "pcross":
            out["windows"] = mod.stats_windows(now)
            out["net"] = mod.counts["in"] - mod.counts["out"]
        else:
            out["judge"] = helmet_judge.status()
            with mod.lock:
                out["decision"] = dict(mod.decision)      # verdict ready before the line / judged at the line / duplicate track ids
            out["dataset"] = dict(mod.dataset, enabled=bool(mod.cfg.get("captureDataset")) or config.TWHELMET_COLLECT_MODE,
                                  collectMode=config.TWHELMET_COLLECT_MODE)
            if config.TWHELMET_COLLECT_MODE:
                out["judge"] = dict(out["judge"], paused="data-collection mode: helmet check off, frames of every two-wheeler saved")
        return out
