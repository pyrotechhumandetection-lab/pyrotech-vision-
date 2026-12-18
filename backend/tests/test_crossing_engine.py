"""Line-crossing engine: queue / freshness, rider association, helmet verdict rules, event content.
SCRIPTED detections are used where a test is about plumbing or rules (clearly named `Scripted`); the final class runs the
REAL detector on a real photo moved across a canvas (simulated motion, real pixels). Nothing here measures accuracy.
Run: python3 -m unittest backend.tests.test_crossing_engine"""
import copy
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import backend  # noqa: E402,F401
from backend import config  # noqa: E402
from backend.detection.crossing import engine as ce  # noqa: E402
from backend.detection.crossing import judge as jd  # noqa: E402
from backend.detection.modules import DEFAULTS, validate  # noqa: E402

config.TWHELMET_COLLECT_MODE = False          # the suite tests helmet checking; collection mode has its own test below

W, H = 1280, 720
LINE = {"x1": 0.1, "y1": 0.5, "x2": 0.9, "y2": 0.5, "refWidth": W, "refHeight": H}


def cfg(mod, **kw):
    c = copy.deepcopy(DEFAULTS[mod])
    c["line"] = dict(LINE)
    c.update(kw)
    return c


class ScriptedEngine(ce.CrossingEngine):
    """Engine without a model: `script(frame_id)` returns the detections of that frame."""

    def __init__(self, on_event, script, delay=0.0, depth_max=1, delays=None):
        self._script, self._delay, self._delays = script, delay, delays
        ce.load_model, self._orig = (lambda: (object(), "pytorch", 640, Path("scripted.pt"))), ce.load_model
        try:
            super().__init__(on_event, camera_id="t", depth_max=depth_max)
        finally:
            ce.load_model = self._orig
        self.assoc_order = []

    def _infer(self, frame, mods, model=None):
        i = int(frame[0, 0, 0])                                # frame id is stored in pixel [0,0,0] by `frame(i)`
        d = self._delays(i) if self._delays else self._delay
        if d:
            time.sleep(d)
        return (i, self._script(i)), 1.0

    def _assoc(self, raw, frame):
        self.assoc_order.append(raw[0])
        return raw[1]


def frame(i):
    f = np.full((H, W, 3), 100, np.uint8)
    f[0, 0, 0] = i % 250
    return f


def person(tid, x, foot, h=300, w=110):
    return {"tid": tid, "cls": "person", "box": [x - w / 2, foot - h, x + w / 2, foot], "conf": 0.9}


def bike(tid, x, foot, h=220, w=240, cls="motorcycle"):
    return {"tid": tid, "cls": cls, "box": [x - w / 2, foot - h, x + w / 2, foot], "conf": 0.9}


def rider_on(bk, tid):
    x = (bk["box"][0] + bk["box"][2]) / 2
    return person(tid, x, bk["box"][3] - 70, h=330, w=120)          # person box reaching down over the vehicle


class Collect:
    def __init__(self):
        self.ev, self.lock = [], threading.Lock()

    def __call__(self, mod, ev, snap, fr):
        with self.lock:
            self.ev.append((mod, ev, snap, fr))

    def wait(self, n, t=5.0):
        end = time.time() + t
        while time.time() < end and len(self.ev) < n:
            time.sleep(0.02)
        return list(self.ev)


def run(eng, frames, t0=1000.0, dt=0.1, sleep=0.0):
    for i in range(frames):
        eng._last_submit = 0.0
        eng.process(frame(i), t0 + i * dt, i)
        if sleep:
            time.sleep(sleep)


def evid(verdict, conf=0.8, heads=None, reason="scripted", **kw):
    """Evidence of one judged frame as judge.judge_view returns it (scripted)."""
    if heads is None:
        heads = [head(verdict, conf)] if verdict in (jd.HELMET, jd.MISSING) else []
    out = {"verdict": verdict, "reason": reason, "heads": heads, "plate": None, "tiny": 0, "weak": 0, "ambiguous": 0, "foreign": 0,
           "seen": len(heads), "near": False, "bike": [0, 0, 100, 100], "zone": [0, 0, 100, 100], "quality": 1.0, "augmented": False}
    out.update(kw)
    return out


def head(verdict, conf, rel=(0.2, -0.3), px=60):
    return {"verdict": verdict, "conf": conf, "helmetConf": conf if verdict == jd.HELMET else 0.0,
            "noHelmetConf": conf if verdict == jd.MISSING else 0.0, "box": [0, 0, px, px], "px": px, "rel": rel}


class FakeJudge:
    """Stands in for judge.judge_view: `answer(view, augment)` -> evidence; every call is recorded."""

    def __init__(self, answer, delay=0.0):
        self.answer, self.delay, self.calls = answer, delay, []
        self.lock = threading.Lock()

    def __call__(self, view, augment=False, **kw):
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.calls.append((view.get("fid"), bool(augment)))
        return dict(self.answer(view, augment), fid=view.get("fid"), t=view.get("t"), bike=view["bike"], zone=view["zone"])


def patch_judge(test, fake):
    orig = jd.judge_view
    jd.judge_view = fake
    test.addCleanup(lambda: setattr(jd, "judge_view", orig))
    jd._STATE["tried"] = True                       # status() must not load the real model here
    return fake


class ConfigTests(unittest.TestCase):
    def test_defaults_valid_and_line_checked(self):
        for m in ("twhelmet", "pcross"):
            self.assertEqual(validate(m, copy.deepcopy(DEFAULTS[m]), []), [])
            self.assertEqual(validate(m, cfg(m), []), [])
        bad = cfg("pcross")
        bad["line"]["x2"] = 1.5
        self.assertTrue(validate("pcross", bad, []))
        bad = cfg("pcross", direction="sideways")
        self.assertTrue(validate("pcross", bad, []))
        bad = cfg("pcross")
        bad["line"].update(x1=0.5, x2=0.5, y1=0.5, y2=0.505)
        self.assertTrue(validate("pcross", bad, []))        # too short

    def test_line_is_per_camera_normalised(self):
        from backend.detection.crossing.geometry import Line
        ln = Line.from_cfg(cfg("pcross"))
        self.assertEqual(ln.px(1280, 720), (128.0, 360.0, 1152.0, 360.0))
        self.assertEqual(ln.px(640, 360), (64.0, 180.0, 576.0, 180.0))      # same line on a substream
        self.assertTrue(ln.aspect_mismatch(640, 480))


class AssociationTests(unittest.TestCase):
    def test_rider_pillion_and_pedestrian(self):
        b1 = bike(1, 400, 500)
        persons = [rider_on(b1, 10), person(11, 405, 330, h=120, w=60), person(12, 900, 500)]     # driver, pillion (higher), pedestrian far away
        r = ce.associate_riders(persons, [b1])
        self.assertEqual(sorted(r[0]), [0, 1])              # driver and pillion belong to the bike
        self.assertNotIn(2, r[0])                           # the pedestrian far away never does

    def test_person_next_to_parked_bike_is_not_a_rider(self):
        b1 = bike(1, 400, 500)
        self.assertEqual(ce.associate_riders([person(5, 700, 500)], [b1]), {})

    def test_person_belongs_to_one_bike(self):
        b1, b2 = bike(1, 400, 500), bike(2, 470, 520)
        r = ce.associate_riders([rider_on(b1, 10)], [b1, b2])
        self.assertEqual(sum(len(v) for v in r.values()), 1)


class JudgeRuleTests(unittest.TestCase):
    """decide(): the frames of one two-wheeler weighed, each rider on its own (rework 2026-12-18)."""

    def test_one_clear_frame_decides_a_weak_one_does_not(self):
        self.assertEqual(jd.decide([evid(jd.HELMET, 0.72)])[0], jd.HELMET)
        self.assertEqual(jd.decide([evid(jd.MISSING, 0.64)])[0], jd.MISSING)
        v, why = jd.decide([evid(jd.HELMET, 0.44)])                       # below decideMinScore 0.5 on its own
        self.assertEqual(v, jd.UNCERTAIN)
        self.assertIn("too weak", why)
        self.assertEqual(jd.decide([evid(jd.HELMET, 0.44)], min_score=0.4)[0], jd.HELMET)

    def test_weak_frames_add_up(self):
        self.assertEqual(jd.decide([evid(jd.MISSING, 0.4), evid(jd.MISSING, 0.38)])[0], jd.MISSING)
        self.assertEqual(jd.decide([evid(jd.HELMET, 0.4), evid(jd.UNCERTAIN, reason="head not visible")])[0], jd.UNCERTAIN)

    def test_majority_with_agreement_or_conflict(self):
        self.assertEqual(jd.decide([evid(jd.HELMET, 0.7)] * 3 + [evid(jd.MISSING, 0.5)])[0], jd.HELMET)       # 2.1 of 2.6 = 81 %
        v, why = jd.decide([evid(jd.HELMET, 0.6), evid(jd.MISSING, 0.6)])
        self.assertEqual((v, why), (jd.UNCERTAIN, "views of the head disagree"))

    def test_pillion_without_helmet_is_found_beside_a_helmeted_rider(self):
        rider, pillion = (0.2, -0.3), (-0.3, -0.45)
        evs = [evid(jd.HELMET, heads=[head(jd.HELMET, 0.75, rider)]) for _ in range(4)]
        evs += [evid(jd.MISSING, heads=[head(jd.HELMET, 0.7, rider), head(jd.MISSING, 0.6, pillion)]) for _ in range(2)]
        self.assertEqual(jd.decide(evs)[0], jd.MISSING)
        rl = jd.riders_summary(evs)
        self.assertEqual(sorted(r["frames"] for r in rl), [2, 6])

    def test_head_seen_in_one_frame_of_several_does_not_decide(self):
        evs = [evid(jd.HELMET, heads=[head(jd.HELMET, 0.75, (0.2, -0.3))]) for _ in range(3)]
        evs.append(evid(jd.MISSING, heads=[head(jd.HELMET, 0.75, (0.2, -0.3)), head(jd.MISSING, 0.9, (1.4, -0.2))]))   # a passer-by
        self.assertEqual(jd.decide(evs)[0], jd.HELMET)

    def test_no_rider_needs_every_frame_to_agree(self):
        nr = lambda: evid(jd.NO_RIDER, reason="no rider found on the two-wheeler")
        self.assertEqual(jd.decide([nr()] * 3)[0], jd.NO_RIDER)
        self.assertEqual(jd.decide([nr()] * 2)[0], jd.UNCERTAIN)
        self.assertEqual(jd.decide([nr()] * 2, min_no_rider=2)[0], jd.NO_RIDER)
        v, why = jd.decide([nr()] * 5 + [evid(jd.UNCERTAIN, reason="head too small to judge")])
        self.assertEqual((v, why), (jd.UNCERTAIN, "head too small to judge"))     # one frame saw a head
        self.assertEqual(jd.decide([nr()] * 2 + [evid(jd.HELMET, 0.8)])[0], jd.HELMET)
        self.assertEqual(jd.decide([])[0], jd.UNCERTAIN)

    def test_stock_judge_is_declared_unvalidated(self):
        self.assertFalse(jd.status()["validated"])


class EvidenceTests(unittest.TestCase):
    """judge.evidence(): which detections of the rider model count as the heads of THIS two-wheeler."""

    def setUp(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        self.bike = [800, 600, 1000, 900]
        self.rider = [820, 380, 980, 820]
        self.view = jd.make_view(frame, self.bike, [self.rider])
        self.ox, self.oy = self.view["origin"]

    def det(self, name, conf, x1, y1, x2, y2):
        """A detection given in FRAME pixels, returned in crop pixels as the model would."""
        return (name, conf, [x1 - self.ox, y1 - self.oy, x2 - self.ox, y2 - self.oy])

    def test_crop_is_the_rider_zone_with_side_margin(self):
        v = self.view
        self.assertEqual(v["zone"], [800.0, 380.0, 1000.0, 900.0])                  # bike joined with its rider
        self.assertEqual(v["origin"], (int(800 - 0.6 * 200), int(380 - 0.15 * 520)))
        self.assertEqual(v["crop"].shape[:2], (int(900 + 0.05 * 520) - v["origin"][1], int(1000 + 0.6 * 200) - v["origin"][0]))
        self.assertTrue(v["near"])                                                  # a rider is linked
        self.assertEqual(jd.rider_zone(self.bike, [], 1080, 1920), jd.bike_rider_box(self.bike, 1080, 1920))

    def test_rider_head_counts_and_duplicate_boxes_of_one_head_merge(self):
        e = jd.evidence([self.det("helmet", 0.8, 870, 390, 930, 450), self.det("no-helmet", 0.3, 872, 392, 931, 452)], self.view)
        self.assertEqual((e["verdict"], len(e["heads"]), e["heads"][0]["conf"], e["heads"][0]["noHelmetConf"]), (jd.HELMET, 1, 0.8, 0.3))

    def test_heads_of_others_and_outside_the_zone_do_not_count(self):
        far = self.det("no-helmet", 0.9, 1080, 400, 1140, 460)                     # beside the bike, outside the rider zone
        low = self.det("helmet", 0.9, 870, 820, 930, 880)                           # on the seat / lap, below the bike's middle
        e = jd.evidence([far, low], self.view)
        self.assertEqual((e["heads"], e["verdict"], e["seen"]), ([], jd.UNCERTAIN, 2))
        other = [760, 370, 815, 800]                                                # a pedestrian standing at the bike's edge
        view = dict(self.view, others=[other])
        e = jd.evidence([self.det("no-helmet", 0.9, 770, 375, 805, 410)], view)
        self.assertEqual(e["heads"], [])
        e = jd.evidence([self.det("no-helmet", 0.9, 870, 390, 930, 450)], view)    # the rider's own head still counts
        self.assertEqual(e["verdict"], jd.MISSING)

    def test_tiny_weak_ambiguous_and_too_wide_heads_are_not_evidence(self):
        tiny = jd.evidence([self.det("helmet", 0.9, 880, 400, 900, 421)], self.view)        # 20 px
        self.assertEqual((tiny["verdict"], tiny["reason"], tiny["tiny"]), (jd.UNCERTAIN, "head too small to judge", 1))
        self.assertEqual(jd.evidence([self.det("helmet", 0.78, 880, 400, 900, 421)], self.view, min_head_px=16)["verdict"], jd.HELMET)
        weak = jd.evidence([self.det("helmet", 0.3, 870, 390, 930, 450)], self.view)
        self.assertEqual((weak["verdict"], weak["weak"]), (jd.UNCERTAIN, 1))
        amb = jd.evidence([self.det("helmet", 0.45, 870, 390, 930, 450), self.det("no-helmet", 0.42, 870, 390, 930, 450)], self.view)
        self.assertEqual((amb["verdict"], amb["ambiguous"]), (jd.UNCERTAIN, 1))
        wide = jd.evidence([self.det("helmet", 0.9, 820, 400, 960, 470)], self.view)          # 140 px wide on a 200 px zone
        self.assertEqual((wide["verdict"], wide["foreign"]), (jd.UNCERTAIN, 1))
        self.assertEqual(DEFAULTS["twhelmet"]["minHeadPx"], 28)
        self.assertEqual(validate("twhelmet", dict(DEFAULTS["twhelmet"], minHeadPx=4), []), ["minHeadPx must be between 8 and 200"])

    def test_no_rider_only_without_any_head_or_person(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        alone = jd.make_view(frame, self.bike, [])
        self.assertEqual(jd.evidence([], alone)["verdict"], jd.NO_RIDER)
        self.assertEqual(jd.evidence([], jd.make_view(frame, self.bike, [], near=True))["reason"], "head not visible")
        self.assertEqual(jd.evidence([], self.view)["verdict"], jd.UNCERTAIN)                 # a rider is linked: head hidden
        ox, oy = alone["origin"]
        stray = ("no-helmet", 0.5, [1500 - ox, 450 - oy, 1540 - ox, 490 - oy])                # a head somewhere in the crop
        self.assertEqual(jd.evidence([stray], alone)["verdict"], jd.UNCERTAIN)

    def test_plate_from_the_same_pass(self):
        e = jd.evidence([self.det("number-plate", 0.6, 870, 800, 930, 830)], self.view)
        self.assertEqual(e["plate"], {"detected": True, "conf": 0.6, "box": [870.0, 800.0, 930.0, 830.0]})
        self.assertEqual(jd.evidence([], self.view)["plate"], {"detected": False, "conf": None, "box": None})
        self.assertIsNone(jd.evidence([], self.view, plate_class=False)["plate"])          # a model without plates: unknown, not "no plate"


class ZoneTests(unittest.TestCase):
    """Detect only around the line: the crop must be the right rectangle and the boxes must come back in full-picture pixels."""

    def _engine(self, **kw):
        eng = ScriptedEngine(Collect(), lambda i: [])
        eng.set_module("pcross", cfg("pcross", **kw))
        return eng

    def test_zone_rectangle(self):
        eng = self._engine()
        mods = list(eng.mods.values())
        try:
            self.assertIsNone(eng._zone(mods, W, H))                          # off by default
            mods[0].cfg.update(zoneAroundLine=True, zoneMargin=0.2)
            ln = mods[0].cfg["line"]
            x1, y1, x2, y2 = eng._zone(mods, W, H)
            self.assertLessEqual(x1, min(ln["x1"], ln["x2"]) * W)
            self.assertGreaterEqual(x2, max(ln["x1"], ln["x2"]) * W)
            self.assertTrue(0 <= x1 < x2 <= W and 0 <= y1 < y2 <= H)
            mods[0].cfg.update(zoneMargin=1.0)
            self.assertIsNone(eng._zone(mods, W, H))                          # (nearly) the whole picture anyway
            mods[0].cfg.update(zoneMargin=0.2, line=None)
            self.assertIsNone(eng._zone(mods, W, H))
        finally:
            eng.close()

    def test_boxes_come_back_in_full_picture_pixels(self):
        from ultralytics.engine.results import Boxes
        seen = {}

        class Res:
            def __init__(s, boxes): s.boxes = boxes

        class Model:
            names = {0: "person", 3: "motorcycle"}
            def predict(s, img, **kw):
                seen["shape"] = img.shape[:2]
                return [Res(Boxes(np.array([[10, 20, 50, 80, 0.9, 3]], np.float32), img.shape[:2]))]

        eng = self._engine(zoneAroundLine=True, zoneMargin=0.2)
        try:
            mods = list(eng.mods.values())
            zone = eng._zone(mods, W, H)
            raw, _ms = ce.CrossingEngine._infer(eng, np.zeros((H, W, 3), np.uint8), mods, model=Model())
            self.assertEqual(seen["shape"], (zone[3] - zone[1], zone[2] - zone[0]))     # the detector got the crop only
            self.assertEqual([round(float(v)) for v in raw.xyxy[0]], [10 + zone[0], 20 + zone[1], 50 + zone[0], 80 + zone[1]])
            self.assertEqual(int(raw.cls[0]), 3)
        finally:
            eng.close()


class BikeAreaFallbackTests(unittest.TestCase):
    def test_box_stretches_upward_and_stays_in_frame(self):
        b = jd.bike_rider_box((100, 50, 200, 150), 1080, 1920)
        self.assertEqual((b[0], b[2], b[3]), (100, 200, 150))
        self.assertEqual(b[1], 0.0)                                   # 50 - 0.7*100 clipped at the frame top
        self.assertEqual(jd.bike_rider_box((100, 400, 200, 500), 1080, 1920)[1], 330.0)


class DuplicateTrackTests(unittest.TestCase):
    """One two-wheeler boxed twice by the detector, two track ids (snapshots 2026-12-17 20:08:52 / 20:32:30)."""

    def test_same_vehicle(self):
        self.assertTrue(ce.same_vehicle([1181, 384, 1485, 857], [1156, 314, 1439, 797]))     # field case, IoU 0.61
        self.assertTrue(ce.same_vehicle([100, 100, 300, 400], [110, 200, 290, 390]))         # front half inside the whole bike
        self.assertFalse(ce.same_vehicle([100, 100, 300, 400], [320, 100, 520, 400]))        # side by side
        self.assertFalse(ce.same_vehicle([100, 100, 400, 500], [200, 150, 260, 230]))        # a far, small bike behind
        self.assertEqual(sorted(map(sorted, ce.group_two_wheelers([[0, 0, 10, 10], [500, 0, 600, 100], [1, 1, 10, 10]]))), [[0, 2], [1]])

    def test_two_track_ids_on_one_bike_are_one_crossing_judged_together(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.8) if v["riders"] else evid(jd.NO_RIDER, reason="no rider found")))

        def script(i):
            # the bike rides diagonally; its second box sits higher and to the side, so it crosses 2 frames later 120 px away -
            # too far for the tracker's same-spot dedupe (field case: 173 px)
            whole = bike(1, 600 + 30 * i, 300 + 18 * i, h=260, w=260)
            part = bike(2, 660 + 30 * i, 260 + 18 * i, h=230, w=200)
            x = 600 + 30 * i
            rider = person(10, x, whole["box"][3] - 60, h=400, w=120)
            return [whole, part, rider]
        eng = ScriptedEngine(got, script)
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20, sleep=0.01)
            time.sleep(0.5)
            ev = got.wait(1, 6)
            self.assertEqual(len(ev), 1, [e["tid"] for _m, e, *_ in ev])
            e = ev[0][1]
            self.assertEqual(e["label"], "Helmet compliant")
            self.assertEqual(eng.view("twhelmet")["decision"]["duplicateTracks"], 1)
            self.assertEqual(eng.view("twhelmet")["crossings"], 1)
        finally:
            eng.close()


class ConfirmedCategoryTests(unittest.TestCase):
    """Three classes when the evidence is sufficient, unverified otherwise; "vehicle only" is the exception."""

    def test_event_carries_category_and_vehicle_only_count(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.NO_RIDER, reason="no rider found on the two-wheeler")))
        # a parked two-wheeler: its box jitters over the line once, it does not ride
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 345 if i < 12 else 378)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1, minNoRiderVotes=1))
            run(eng, 16)
            e = got.wait(1, 6)[0][1]
            self.assertEqual((e["label"], e["category"], e["confirmed"]), ("Vehicle only", "Only Vehicle Detected", True))
            self.assertLess(e["speed"], 0.3)
            self.assertEqual(eng.view("twhelmet")["counts"]["vehicleOnly"], 1)
        finally:
            eng.close()

    def test_vehicle_only_refused_for_a_two_wheeler_that_rides(self):
        """Snapshots 2026-12-17 20:32:30 / 20:32:44: blurred riders on moving bikes were reported "vehicle only"."""
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.NO_RIDER, reason="no rider found on the two-wheeler")))
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 20 + 40 * i, h=120, w=120)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1, minNoRiderVotes=1))
            run(eng, 24)
            e = got.wait(1, 6)[0][1]
            self.assertGreater(e["speed"], 0.3)
            self.assertEqual((e["label"], e["category"], e["why"]), ("Helmet unverified", None, "moving two-wheeler, rider not seen"))
        finally:
            eng.close()

    def test_vehicle_only_refused_for_a_far_small_two_wheeler(self):
        """Recording 2026-11-02, frame 4119: an 80 px two-wheeler at the picture edge was confirmed "vehicle only"."""
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.NO_RIDER, reason="no rider found on the two-wheeler")))
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 345 if i < 12 else 378, h=80, w=70)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1, minNoRiderVotes=1, minBoxFrac=0.01))
            run(eng, 16)
            e = got.wait(1, 6)[0][1]
            self.assertEqual((e["label"], e["category"], e["why"]), ("Helmet unverified", None, "two-wheeler too small to tell whether it has a rider"))
            self.assertNotIn("decidedAfterSec", e)
        finally:
            eng.close()

    def test_person_next_to_the_bike_blocks_vehicle_only(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.NO_RIDER, reason="no rider found on the two-wheeler")))
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 345 if i < 12 else 378), person(7, 560, 360, h=300, w=100)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1, minNoRiderVotes=1))
            run(eng, 16)
            e = got.wait(1, 6)[0][1]
            self.assertEqual((e["label"], e["why"]), ("Helmet unverified", "a person was on or next to the two-wheeler, head not found"))
        finally:
            eng.close()

    def test_best_views_wait_and_the_best_is_judged_first(self):
        ve = ce._Vehicle()
        fake = patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.6)))
        for q in (5, 50, 1, 40, 30, 20):
            ve.offer({"quality": q, "fid": q, "bike": [0, 0, 1, 1], "zone": [0, 0, 1, 1]})
        self.assertEqual([v["quality"] for v in ve.pending], [50, 40, 30, 20])       # only the best KEEP views wait
        self.assertEqual(ve.judge(1, {}, {}), 1)
        self.assertEqual(fake.calls, [(50, False)])
        self.assertEqual(ve.verdict[0], jd.HELMET)                                    # 0.6 decides on its own

    def test_slow_judge_thread_still_yields_a_confirmed_crossing(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.8), delay=0.15))      # ~ the rider model on the box CPU
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 330 + 18 * i), rider_on(bike(1, 640, 330 + 18 * i), 10)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20)
            e = got.wait(1, 10)[0][1]
            self.assertEqual((e["label"], e["category"]), ("Helmet compliant", "Helmet Detected"))
            self.assertGreaterEqual(e["framesJudged"], 1)
            self.assertEqual(e["ridersLinked"], 1)
        finally:
            eng.close()

    def test_unverified_event_is_not_confirmed(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.UNCERTAIN, reason="head too small to judge")))
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 330 + 18 * i), rider_on(bike(1, 640, 330 + 18 * i), 10)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20)
            e = got.wait(1, 6)[0][1]
            self.assertEqual((e["label"], e["category"], e["confirmed"]), ("Helmet unverified", None, False))
            self.assertIn("head too small to judge", e["why"])
        finally:
            eng.close()


_Vehicle_SATURATED = ce._Vehicle.SATURATED


class DecideAtTheLineTests(unittest.TestCase):
    """The verdict is settled from frames BEFORE the line; nothing waits for frames after it (verdictGraceSec is gone)."""

    def _script(self, i):
        b = bike(1, 640, 230 + 18 * i)                                   # crosses the y=360 line at frame 8
        return [b, rider_on(b, 10)]

    def test_verdict_ready_before_the_line_needs_no_inference_at_the_crossing(self):
        got = Collect()
        fake = patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.8)))
        eng = ScriptedEngine(got, self._script)
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 12, sleep=0.03)                                    # the judge thread keeps up
            e = got.wait(1, 6)[0][1]
            self.assertEqual((e["label"], e["category"]), ("Helmet compliant", "Helmet Detected"))
            self.assertTrue(all(fid < e["frameId"] for fid, _a in fake.calls), fake.calls)     # only frames before the line
            self.assertLessEqual(len(fake.calls), _Vehicle_SATURATED + 1, fake.calls)        # clear and agreeing: no more views
            self.assertEqual(eng.view("twhelmet")["decision"], {"readyBeforeLine": 1, "judgedAtLine": 0, "duplicateTracks": 0})
            self.assertNotIn("decidedAfterSec", e)
            self.assertNotIn("verdictGraceSec", DEFAULTS["twhelmet"])
        finally:
            eng.close()

    def test_undecided_approach_is_finished_at_the_line_with_the_augmented_crossing_frame(self):
        got = Collect()
        fake = patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.7) if aug else evid(jd.UNCERTAIN, reason="head not visible")))
        eng = ScriptedEngine(got, self._script)
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 12, sleep=0.03)
            e = got.wait(1, 6)[0][1]
            self.assertEqual(e["label"], "Helmet compliant")
            self.assertEqual([c for c in fake.calls if c[1]], [(e["frameId"], True)])          # one augmented pass: the crossing frame
            self.assertEqual(eng.view("twhelmet")["decision"]["judgedAtLine"], 1)
        finally:
            eng.close()

    def test_frames_after_the_line_are_not_used(self):
        got = Collect()
        fake = patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.9) if (v.get("fid") or 0) > 9 else evid(jd.UNCERTAIN, reason="head not visible")))
        eng = ScriptedEngine(got, self._script)
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20, sleep=0.02)
            e = got.wait(1, 6)
            self.assertEqual(len(e), 1)
            self.assertEqual(e[0][1]["label"], "Helmet unverified")
            self.assertTrue(all(fid <= e[0][1]["frameId"] for fid, _a in fake.calls), fake.calls)
        finally:
            eng.close()

    def test_crossing_is_reported_when_the_engine_closes(self):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(jd.UNCERTAIN, reason="head not visible"), delay=0.05))
        eng = ScriptedEngine(got, self._script)
        eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
        run(eng, 9)
        eng.close()                                                     # the camera stops right after the crossing
        e = got.wait(1, 3)
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0][1]["label"], "Helmet unverified")


class ZoneMarkingTests(unittest.TestCase):
    """Helmet present -> GREEN zone (compliant), helmet missing -> RED zone (violation), on the snapshot and the live picture."""

    def _run(self, verdict):
        got = Collect()
        patch_judge(self, FakeJudge(lambda v, aug: evid(verdict, 0.8)))
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 230 + 18 * i), rider_on(bike(1, 640, 230 + 18 * i), 10)])
        self.addCleanup(eng.close)
        eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
        run(eng, 12, sleep=0.03)
        return eng, got.wait(1, 6)[0]

    @staticmethod
    def _tint(snap, fr, zone):
        x1, y1, x2, y2 = (int(v) for v in zone)
        d = snap[y1 + 10:y2 - 10, x1 + 10:x2 - 10].astype(int) - fr[y1 + 10:y2 - 10, x1 + 10:x2 - 10].astype(int)
        return d.reshape(-1, 3).mean(axis=0)                            # mean change per channel (B, G, R)

    def test_green_zone_for_helmet(self):
        _eng, (_m, e, snap, fr) = self._run(jd.HELMET)
        b, g, r = self._tint(snap, fr, e["zone"])
        self.assertGreater(g, 10)
        self.assertLess(r, 0)

    def test_red_zone_for_missing_on_snapshot_and_live_picture(self):
        eng, (_m, e, snap, fr) = self._run(jd.MISSING)
        b, g, r = self._tint(snap, fr, e["zone"])
        self.assertGreater(r, 10)
        self.assertLess(g, 0)
        eng.result["mods"]["twhelmet"]["zones"] = [(e["zone"], jd.MISSING, None)]
        eng.result["t"] = time.time()
        live = eng.draw(frame(0).copy())
        b, g, r = self._tint(live, frame(0), e["zone"])
        self.assertGreater(r, 10)


class DatasetCaptureTests(unittest.TestCase):
    def test_clean_frames_with_prelabels_are_saved_per_track(self):
        import json as _json
        import tempfile
        tmp = tempfile.mkdtemp()
        saved = config.SNAPSHOT_DIR
        config.SNAPSHOT_DIR = tmp
        self.addCleanup(lambda: setattr(config, "SNAPSHOT_DIR", saved))
        got = Collect()
        eng = ScriptedEngine(got, lambda i: [bike(1, 300, 330 + 2 * i), rider_on(bike(1, 300, 330 + 2 * i), 10), bike(2, 1000, 200, h=40, w=40)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", captureDataset=True, capturePerTrack=3, captureEveryFrames=4, captureMinHeight=60, captureMinTravel=0))
            run(eng, 30)
            time.sleep(0.5)
            v = eng.view("twhelmet")["dataset"]
            files = sorted(Path(tmp).rglob("*.jpg"))
            self.assertEqual((v["enabled"], v["tracks"], v["frames"], len(files)), (True, 1, 3, 3))      # bike 2 is 40 px: skipped
            self.assertIn("twhelmet_dataset", str(files[0]))
            lab = files[0].with_suffix(".txt").read_text().split("\n")
            self.assertEqual(lab[0].split()[0], "0")                                                     # YOLO class 0 = bike
            meta = _json.loads(files[0].with_suffix(".json").read_text())
            self.assertEqual((meta["twoWheelers"][0]["tid"], meta["twoWheelers"][0]["riders"][0]["tid"]), (1, 10))
            import cv2 as _cv2
            img = _cv2.imread(str(files[0]))
            self.assertEqual(img.shape[:2], frame(0).shape[:2])                                          # full, clean frame
        finally:
            eng.close()

    def test_capture_works_without_a_line(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        saved = config.SNAPSHOT_DIR
        config.SNAPSHOT_DIR = tmp
        self.addCleanup(lambda: setattr(config, "SNAPSHOT_DIR", saved))
        eng = ScriptedEngine(Collect(), lambda i: [bike(1, 300, 330 + 2 * i)])
        try:
            c = cfg("twhelmet", captureDataset=True, capturePerTrack=2, captureEveryFrames=3, captureMinTravel=0)
            c["line"] = None                                                                         # no line drawn
            eng.set_module("twhelmet", c)
            run(eng, 12)
            time.sleep(0.5)
            v = eng.view("twhelmet")
            self.assertEqual((v["dataset"]["tracks"], v["dataset"]["frames"], len(v["tracksNow"])), (1, 2, 1))
            self.assertEqual(len(list(Path(tmp).rglob("*.jpg"))), 2)
        finally:
            eng.close()

    def test_parked_bikes_are_not_captured_until_they_move(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        saved = config.SNAPSHOT_DIR
        config.SNAPSHOT_DIR = tmp
        self.addCleanup(lambda: setattr(config, "SNAPSHOT_DIR", saved))
        # bike 1 parked (jitter of 2 px), bike 2 rides 30 px a frame
        eng = ScriptedEngine(Collect(), lambda i: [bike(1, 300, 400 + (i % 2) * 2), bike(2, 900, 100 + 30 * i)])
        try:
            c = cfg("twhelmet", captureDataset=True, capturePerTrack=2, captureEveryFrames=2)   # default captureMinTravel 0.5
            c["line"] = None
            eng.set_module("twhelmet", c)
            run(eng, 20)
            time.sleep(0.5)
            v = eng.view("twhelmet")["dataset"]
            metas = [json.loads(p.read_text()) for p in Path(tmp).rglob("*.json")]
            self.assertEqual((v["tracks"], v["frames"]), (1, 2))
            self.assertTrue(all(t["tid"] == 2 for m in metas for t in m["twoWheelers"]))
        finally:
            eng.close()

    def test_capture_on_by_default_and_validated(self):
        self.assertTrue(DEFAULTS["twhelmet"]["captureDataset"])          # since in_v3 (2026-11-04): frames for the next training round
        self.assertEqual(validate("twhelmet", dict(DEFAULTS["twhelmet"], capturePerTrack=0), []), ["capturePerTrack must be between 1 and 20"])


class CollectModeTests(unittest.TestCase):
    """AIV_TWHELMET_COLLECT=1 (the default 2026-11-02..04, off since in_v3): judge paused, frames of every two-wheeler saved, crossings still counted."""

    def test_collect_mode_pauses_the_judge_and_captures(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        saved = (config.SNAPSHOT_DIR, config.TWHELMET_COLLECT_MODE)
        config.SNAPSHOT_DIR, config.TWHELMET_COLLECT_MODE = tmp, True
        self.addCleanup(lambda: (setattr(config, "SNAPSHOT_DIR", saved[0]), setattr(config, "TWHELMET_COLLECT_MODE", saved[1])))
        fake = patch_judge(self, FakeJudge(lambda v, aug: evid(jd.HELMET, 0.9)))
        got = Collect()
        eng = ScriptedEngine(got, lambda i: [bike(1, 640, 330 + 18 * i), rider_on(bike(1, 640, 330 + 18 * i), 10)])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))            # captureDataset NOT set: forced by the mode
            run(eng, 20)
            e = got.wait(1, 20)[0][1]                                                 # first call loads the judge model's status
            time.sleep(0.5)
            self.assertEqual(fake.calls, [])                                          # nothing judged
            self.assertEqual((e["label"], e["category"], e["riders"]), ("Helmet unverified", None, []))
            self.assertIn("paused", e["why"])
            v = eng.view("twhelmet")
            self.assertEqual((v["counts"]["unverified"], v["crossings"]), (1, 1))     # still counted
            self.assertTrue(v["dataset"]["enabled"] and v["dataset"]["collectMode"] and v["dataset"]["frames"] >= 1)
            self.assertIn("paused", v["judge"])
            self.assertTrue(list(Path(tmp).rglob("*.jpg")))
        finally:
            eng.close()


class EveryFrameTests(unittest.TestCase):
    def test_every_frame_lifts_the_shared_rate_cap_for_the_helmet_module_only(self):
        eng = ScriptedEngine(lambda *a: None, lambda i: [])
        try:
            cfg_h = copy.deepcopy(DEFAULTS["twhelmet"])
            cfg_p = copy.deepcopy(DEFAULTS["pcross"])
            self.assertTrue(cfg_h["everyFrame"])
            self.assertNotIn("everyFrame", cfg_p)
            eng.set_module("pcross", cfg_p)
            eng.set_rate_cap(5)
            self.assertFalse(eng.every_frame)
            self.assertEqual(eng.target_fps, 5.0)
            eng.set_module("twhelmet", cfg_h)
            self.assertTrue(eng.every_frame)
            self.assertEqual(eng.target_fps, float(config.AI_FPS_MAX))
            cfg_h["everyFrame"] = False
            eng.set_module("twhelmet", cfg_h)
            self.assertFalse(eng.every_frame)
            self.assertEqual(eng.target_fps, 5.0)
        finally:
            eng.close()


class QueueTests(unittest.TestCase):
    def test_newest_frame_wins_and_stale_dropped(self):
        got = Collect()
        eng = ScriptedEngine(got, lambda i: [], delay=0.15)
        try:
            eng.set_module("pcross", cfg("pcross", targetFps=30))
            now = time.time()
            for i in range(10):
                eng._last_submit = 0.0
                eng.submit(frame(i), time.time(), i)
            time.sleep(1.0)
            m = eng.metrics()
            self.assertEqual(m["queueSize"], 1)
            self.assertEqual(m["lastFrameId"], 9)                                  # the freshest frame was analysed
            self.assertLessEqual(m["framesProcessed"], 3)
            self.assertGreaterEqual(m["droppedReplaced"], 7)
            eng._last_submit = 0.0
            eng.submit(frame(50), time.time() - 5.0, 50)                           # captured 5 s ago
            time.sleep(0.6)
            self.assertEqual(eng.metrics()["droppedStale"], 1)
            self.assertNotEqual(eng.metrics()["lastFrameId"], 50)
        finally:
            eng.close()

    def test_target_fps_interval(self):
        eng = ScriptedEngine(Collect(), lambda i: [])
        try:
            eng.set_module("pcross", cfg("pcross", targetFps=3))     # a saved value must NOT pin the dynamic rate
            eng.set_rate_cap(10)                                      # what the session hands over with 10 fps for this camera
            self.assertEqual(eng.target_fps, 10)
            taken = 0
            t_end = time.time() + 1.0
            i = 0
            while time.time() < t_end:
                taken += bool(eng.submit(frame(i), time.time(), i))
                i += 1
                time.sleep(0.01)                                                   # a 100 fps camera
            self.assertTrue(8 <= taken <= 11, taken)
            self.assertGreater(eng.metrics()["skippedInterval"], 50)
        finally:
            eng.close()


    def test_dynamic_rate_follows_the_session(self):
        eng = ScriptedEngine(Collect(), lambda i: [])
        try:
            eng.set_module("pcross", cfg("pcross"))
            eng.set_rate_cap(15)
            self.assertEqual(eng.target_fps, 15)                                   # two cameras share the budget
            eng.set_rate_cap(config.AI_FPS_MAX)
            self.assertEqual(eng.target_fps, config.AI_FPS_MAX)                    # one camera: the maximum
        finally:
            eng.close()


class ScriptedEventTests(unittest.TestCase):
    def _walk_person(self, i):
        return [person(1, 640, 330 + 18 * i)]                                      # foot 330 -> crosses y=360 at frame 2, then goes on

    def test_person_event_has_frame_id_time_and_exact_snapshot(self):
        got = Collect()
        eng = ScriptedEngine(got, self._walk_person)
        try:
            eng.set_module("pcross", cfg("pcross", minTrackFrames=1))
            run(eng, 20, t0=5000.0)
            ev = got.wait(1)
            self.assertEqual(len(ev), 1)
            mod, e, snap, fr = ev[0]
            self.assertEqual(e["direction"], "in")
            self.assertEqual(int(fr[0, 0, 0]), e["frameId"] % 250)               # the saved clean frame IS the crossing frame
            self.assertAlmostEqual(e["capturedAt"], 5000.0 + e["frameId"] * 0.1, places=6)
            self.assertEqual(snap.shape, fr.shape)
            self.assertFalse(np.array_equal(snap, fr))                              # annotated copy
            self.assertEqual(eng.view("pcross")["counts"], {"in": 1, "out": 0})
        finally:
            eng.close()

    def test_direction_filter_and_both_ways(self):
        got = Collect()
        eng = ScriptedEngine(got, lambda i: [person(1, 640, 330 + 18 * i if i < 12 else 330 + 18 * (24 - i))])
        try:
            eng.set_module("pcross", cfg("pcross", minTrackFrames=1, recrossSec=0.0))
            run(eng, 25)
            self.assertEqual(eng.view("pcross")["counts"], {"in": 1, "out": 1})
            eng.reset("pcross")
            eng.set_module("pcross", cfg("pcross", minTrackFrames=1, recrossSec=0.0, direction="out"))
            run(eng, 25, t0=2000.0)
            self.assertEqual(eng.view("pcross")["counts"], {"in": 0, "out": 1})
            self.assertEqual(eng.view("pcross")["ignoredDirection"], 1)
        finally:
            eng.close()

    def test_riders_are_not_counted_as_pedestrians_and_pedestrians_not_helmet_checked(self):
        got = Collect()

        def script(i):
            b = bike(1, 300, 330 + 18 * i)
            return [b, rider_on(b, 10), person(2, 900, 330 + 18 * i)]               # a rider on a bike and a pedestrian, both crossing
        eng = ScriptedEngine(got, script)
        try:
            eng.set_module("pcross", cfg("pcross", minTrackFrames=1))
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20)
            ev = got.wait(2, 6)
            pc = [e for m, e, *_ in ev if m == "pcross"]
            tw = [e for m, e, *_ in ev if m == "twhelmet"]
            self.assertEqual([e["tid"] for e in pc], [2])                           # only the pedestrian
            self.assertEqual([e["tid"] for e in tw], [1])                           # only the motorcycle
        finally:
            eng.close()

    def test_car_and_pedestrian_do_not_trigger_helmet_rule(self):
        got = Collect()
        eng = ScriptedEngine(got, lambda i: [person(2, 640, 330 + 18 * i), dict(bike(3, 300, 330 + 18 * i), cls="car")])
        try:
            eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
            run(eng, 20)
            time.sleep(0.5)
            self.assertEqual(got.ev, [])
        finally:
            eng.close()

    def test_helmet_verdicts_compliant_missing_unverified(self):
        rider, pillion = (0.2, -0.3), (-0.3, -0.45)
        for heads, label, key in (([head(jd.HELMET, 0.9, rider)], "Helmet compliant", "compliant"),
                                  ([head(jd.MISSING, 0.9, rider)], "Helmet missing", "missing"),
                                  ([], "Helmet unverified", "unverified"),
                                  ([head(jd.HELMET, 0.9, rider), head(jd.MISSING, 0.8, pillion)], "Helmet missing", "missing")):   # pillion without helmet
            got = Collect()
            verdict = jd.MISSING if any(hd["verdict"] == jd.MISSING for hd in heads) else (jd.HELMET if heads else jd.UNCERTAIN)
            fake = FakeJudge(lambda v, aug, heads=heads, verdict=verdict: evid(verdict, heads=list(heads), reason="scripted"))
            orig = jd.judge_view
            jd.judge_view = fake
            eng = ScriptedEngine(got, lambda i: [bike(1, 640, 330 + 18 * i), rider_on(bike(1, 640, 330 + 18 * i), 10)])
            try:
                eng.set_module("twhelmet", cfg("twhelmet", minTrackFrames=1))
                run(eng, 20)
                ev = got.wait(1, 6)
                self.assertEqual(len(ev), 1, label)
                self.assertEqual(ev[0][1]["label"], label, heads)
                self.assertEqual(eng.view("twhelmet")["counts"][key], 1)
            finally:
                eng.close()
                jd.judge_view = orig

    def test_crossing_event_not_repeated_by_jitter_or_second_track_id(self):
        got = Collect()

        def script(i):
            y = 330 + 18 * i
            jitter = (-3, 4, -2, 5)[i % 4]
            return [person(1, 640, y + jitter), person(9, 644, y)]                   # second id on the same person
        eng = ScriptedEngine(got, script)
        try:
            eng.set_module("pcross", cfg("pcross", minTrackFrames=1))
            run(eng, 20)
            time.sleep(0.3)
            self.assertEqual(len(got.ev), 1)
            self.assertEqual(eng.view("pcross")["tracking"]["suppressed"]["duplicate"], 1)
        finally:
            eng.close()


class AlertWiringTests(unittest.TestCase):
    """The session turns events into alerts: separate compliant / missing alerts, none for unverified, cooldown by track id."""

    def test_event_to_alert_mapping(self):
        from backend.services.sessions import CameraSession
        calls = []

        class Ev:
            def on_module_alert(self, *a, **k):
                calls.append((a, k))

        class Reg:
            def get(self, cid):
                return {"id": cid, "name": "c"}
        s = CameraSession.__new__(CameraSession)
        s.camera_id, s.mgr = "C1", type("M", (), {"registry": Reg(), "events": Ev()})()
        s.modules = {"twhelmet": {"paused": False}}
        s.last_detection_at, s.cross_cfg = {}, {"twhelmet": cfg("twhelmet")}
        base = {"tid": 4, "frameId": 77, "direction": "in", "point": [1, 2], "box": [0, 0, 1, 1], "capturedAt": 1000.0, "cls": "motorcycle",
                "frameShape": (H, W), "counts": {}, "riders": [{"helmetConf": 0.8, "noHelmetConf": 0.0}], "why": "x"}
        snap = np.zeros((10, 10, 3), np.uint8)
        for label, etype, alert in (("Helmet compliant", "twhelmet_compliant", True), ("Helmet missing", "twhelmet_missing", True),
                                    ("Helmet unverified", "twhelmet_unverified", False)):
            calls.clear()
            s._cross_event("twhelmet", dict(base, label=label, verdict="X"), snap, snap)
            (a, k), = calls
            self.assertEqual(a[2], etype)
            self.assertEqual(k["alert"], alert)
            self.assertEqual(k["extra"]["frameId"], 77)
            self.assertIn(etype, str(k["cooldown_key"]))
        self.assertEqual(calls[0][1]["severity"], "low")


class PipelineTests(unittest.TestCase):
    """Frame pipeline plumbing with SCRIPTED detections and a sleep standing in for the network (no model, no speed claim):
    workers analyse different frames at the same time, the tracker still sees them in frame order."""

    def _feed(self, eng, n):
        for i in range(n):
            while True:                                         # never drop: wait until a worker has taken the waiting frame
                eng._last_submit = 0.0
                if eng.job is None and eng.submit(frame(i), time.time(), i):
                    break
                time.sleep(0.002)
        end = time.time() + 10
        while time.time() < end and eng.metrics()["framesProcessed"] < n:
            time.sleep(0.02)

    def test_results_reach_the_tracker_in_frame_order_even_when_later_frames_finish_first(self):
        eng = ScriptedEngine(Collect(), lambda i: [], depth_max=3, delays=lambda i: 0.16 if i % 3 == 0 else 0.02)
        try:
            eng.set_module("pcross", cfg("pcross"))
            eng.set_depth(3)
            self._feed(eng, 30)
            self.assertEqual(eng.assoc_order, sorted(eng.assoc_order))
            self.assertEqual(eng.assoc_order, list(range(30)))
        finally:
            eng.close()

    def test_three_workers_overlap_frames(self):
        out = {}
        for depth in (1, 3):
            eng = ScriptedEngine(Collect(), lambda i: [], depth_max=3, delay=0.05)
            try:
                eng.set_module("pcross", cfg("pcross"))
                eng.set_depth(depth)
                t0 = time.time()
                self._feed(eng, 30)
                out[depth] = time.time() - t0
                self.assertEqual(eng.metrics()["pipeline"]["depth"], depth)
            finally:
                eng.close()
        self.assertLess(out[3], out[1] * 0.6, out)                                # simulated 50 ms "network": 30 frames, 1 vs 3 workers

    def test_depth_one_uses_only_the_first_worker(self):
        eng = ScriptedEngine(Collect(), lambda i: [], depth_max=3, delay=0.02)
        try:
            eng.set_module("pcross", cfg("pcross"))
            seen = set()
            orig = eng._infer

            def spy(frame_, mods, model=None):
                seen.add(threading.current_thread().name)
                return orig(frame_, mods, model)
            eng._infer = spy
            self._feed(eng, 10)
            self.assertEqual(len(seen), 1)
        finally:
            eng.close()

    def test_a_failed_frame_does_not_stall_the_frames_after_it(self):
        eng = ScriptedEngine(Collect(), lambda i: [], depth_max=3, delay=0.01)
        try:
            eng.set_module("pcross", cfg("pcross"))
            eng.set_depth(3)

            def script(i):
                if i == 4:
                    raise RuntimeError("scripted network failure")
                return []
            eng._script = script
            self._feed(eng, 12)
            time.sleep(0.3)
            m = eng.metrics()
            self.assertEqual((m["framesProcessed"], m["errors"]), (11, 1))
            self.assertEqual(eng.assoc_order, [i for i in range(12) if i != 4])
        finally:
            eng.close()


SRC = Path(os.environ.get("AIV_PPE_TEST_IMAGE_DIR", "/mnt/user-data/uploads/ppe detection/Realtime-Edge-PPE-Detection"))


@unittest.skipUnless((SRC / "road.jpg").is_file() and (SRC / "cons1.jpg").is_file() and Path(ce.config.MODEL_PATH).is_file(), "staged photos / model not available")
class RealModelSimulatedMotionTests(unittest.TestCase):
    """REAL detector + tracker on real photo pixels; only the MOTION is simulated (the photo is slid down the canvas)."""

    def _slide(self, name, mod, n=40, extra=None):
        import cv2
        img = cv2.imread(str(SRC / name))
        sprite = cv2.resize(img, None, fx=420 / img.shape[0], fy=420 / img.shape[0])
        sh, sw = sprite.shape[:2]
        got = Collect()
        eng = ce.CrossingEngine(got, camera_id="sim")
        try:
            c = cfg(mod, confidence=0.3, **(extra or {}))
            c["line"]["y1"] = c["line"]["y2"] = 0.8
            eng.set_module(mod, c)
            for i in range(n):
                canvas = np.full((H, W, 3), 110, np.uint8)
                y0 = int(20 + i * (H - sh - 40) / (n - 1))
                canvas[y0:y0 + sh, (W - sw) // 2:(W - sw) // 2 + sw] = sprite
                eng.process(canvas, 100.0 + i * 0.1, i)
            while eng.judger.pending():
                time.sleep(0.1)
            time.sleep(1.0)
            return got.ev, eng.view(mod)
        finally:
            eng.close()

    def test_two_people_counted_once_each_in(self):
        ev, v = self._slide("cons1.jpg", "pcross")
        self.assertEqual(v["counts"], {"in": 2, "out": 0})
        self.assertEqual(len({e["tid"] for _m, e, *_ in ev}), 2)

    def test_scooter_rider_checked_and_not_counted_as_pedestrian(self):
        ev, v = self._slide("road.jpg", "twhelmet")
        self.assertEqual(v["crossings"], 1)
        e = ev[0][1]
        self.assertEqual(e["ridersLinked"], 1)                                      # the rider was associated with the scooter
        # the stock judge is not validated on motorcycle helmets: it must not claim MISSING for a rider who wears one
        self.assertNotEqual(e["verdict"], jd.MISSING)
        ev, v = self._slide("road.jpg", "pcross")
        self.assertEqual(v["counts"], {"in": 0, "out": 0})



@unittest.skipUnless((SRC / "cons1.jpg").is_file() and Path(ce.config.MODEL_PATH).is_file(), "staged photos / model not available")
class RealModelPipelineTests(unittest.TestCase):
    """REAL detector + tracker. The split network / tracker path must give what model.track gave, and 3 workers the same counts."""

    def _frames(self, n=30):
        import cv2
        img = cv2.imread(str(SRC / "cons1.jpg"))
        sprite = cv2.resize(img, None, fx=420 / img.shape[0], fy=420 / img.shape[0])
        sh, sw = sprite.shape[:2]
        out = []
        for i in range(n):
            canvas = np.full((H, W, 3), 110, np.uint8)
            y0 = int(20 + i * (H - sh - 40) / (n - 1))
            canvas[y0:y0 + sh, (W - sw) // 2:(W - sw) // 2 + sw] = sprite
            out.append(canvas)
        return out

    def test_split_path_matches_model_track(self):
        eng = ce.CrossingEngine(Collect(), camera_id="eq", depth_max=1)
        try:
            eng.set_module("pcross", cfg("pcross", confidence=0.3))
            mods = list(eng.mods.values())
            ref_model = ce.load_model()[0]                                      # a second, untouched model: model.track as before
            for f in self._frames(24):
                dets, _ms = eng._detect(f, mods)
                r = ref_model.track(f, persist=True, tracker=str(ce.config.TRACKER_CONFIG), imgsz=eng.imgsz, conf=0.3,
                                    classes=[0, 1, 3], verbose=False)[0]
                ref = [(int(b.id), [round(float(v), 1) for v in b.xyxy[0].tolist()]) for b in r.boxes if b.id is not None]
                got = [(d["tid"], [round(v, 1) for v in d["box"]]) for d in dets]
                self.assertEqual(sorted(got), sorted(ref))
        finally:
            eng.close()

    def test_three_workers_count_like_one(self):
        res = {}
        for depth in (1, 3):
            got = Collect()
            eng = ce.CrossingEngine(got, camera_id="pl", depth_max=3)
            try:
                c = cfg("pcross", confidence=0.3)
                c["line"]["y1"] = c["line"]["y2"] = 0.8
                eng.set_module("pcross", c)
                eng.set_depth(depth)
                for i, f in enumerate(self._frames(40)):
                    while True:
                        eng._last_submit = 0.0
                        if eng.job is None and eng.submit(f, time.time(), i):
                            break
                        time.sleep(0.002)
                end = time.time() + 60
                while time.time() < end and eng.metrics()["framesProcessed"] < 40:
                    time.sleep(0.05)
                time.sleep(0.5)
                res[depth] = (eng.view("pcross")["counts"], eng.metrics()["framesProcessed"], eng.metrics()["pipeline"]["orderSkipped"])
            finally:
                eng.close()
        self.assertEqual(res[1][0], res[3][0], res)
        self.assertEqual((res[1][1], res[3][1], res[3][2]), (40, 40, 0), res)


if __name__ == "__main__":
    unittest.main()
