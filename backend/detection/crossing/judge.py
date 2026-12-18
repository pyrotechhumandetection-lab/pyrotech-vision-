"""Helmet judge for riders of two-wheelers (module twhelmet).

One judgement per two-wheeler and frame (rework 2026-12-18, measured on the 17-12-2026 gate snapshots, see
docs/line-crossing.md "Helmet decision"):
  * The crop is the RIDER ZONE - the two-wheeler's box joined with every person linked to it (nobody linked: the bike
    box stretched upward over where a rider sits) - widened by 60 % of its width on each side. That is the scale the
    rider model (rider_helmet.pt: bike / helmet / no-helmet / number-plate) was trained at, and ONE inference sees every
    rider of the bike, each head and the number plate. The old per-person crop cut the head off tall riders and ran the
    model once per rider plus once more for the plate.
  * Only heads over the rider zone and above the middle of the bike count; a head inside the box of a person who is not
    on this bike (a pedestrian, the rider of the next bike) does not. A head smaller than minHeadPx never counts (below it
    dark hair and a dark helmet are the same blob), nor one weaker than headMinConf, nor one whose helmet and no-helmet
    scores are almost equal.
  * `decide` weighs the heads of every judged frame of one two-wheeler, each rider (rider / pillion, followed by their
    place on the bike) on its own. Unverified only when no frame showed a usable head, the evidence is too weak
    (decideMinScore) or it contradicts itself.
The rider model is required: without backend/models/twhelmet/rider_helmet.pt (or AIV_TWHELMET_MODEL) every crossing is
reported unverified.
"""
import logging
import math
import os
import threading
from collections import Counter

import cv2

from backend import config
from backend.runtime import gated

log = logging.getLogger("aivision.twhelmet")

HELMET, MISSING, UNCERTAIN = "HELMET", "MISSING", "UNCERTAIN"
NO_RIDER = "NO_RIDER"                # a frame / two-wheeler on which the rider model found no head and no person was near
MIN_HEAD_PX = 28                     # a head box shorter than this (frame pixels) never counts: below it a dark head of hair seen from
                                     # behind and a dark helmet are the same blob (field case 2026-10-30, track 429). Setting minHeadPx.
HEAD_MIN_CONF = 0.35                 # weakest head detection that is evidence (setting headMinConf)
DECIDE_MIN_SCORE = 0.5               # summed confidence the winning answer needs over the judged frames (setting decideMinScore)
AGREEMENT = 0.7                      # share of a rider's summed evidence the winning answer needs; less = the views disagree
AMBIGUOUS = 0.15                     # helmet and no-helmet scores of one head closer than this: neither
SIDE_MARGIN = 0.6                    # crop context on each side, fraction of the rider zone's width (best of 0 / 0.3 / 0.6 / bike area)
MAX_HEAD_FRAC = 0.6                  # a "head" wider than this share of the rider zone is something else (a parked bike behind)
RAW_CONF = 0.25                      # detections below this are not looked at at all
MODELS_DIR = config.BACKEND_DIR / "models" / "twhelmet"
CUSTOM = os.environ.get("AIV_TWHELMET_MODEL") or str(MODELS_DIR / "rider_helmet.pt")
POSITIVE = {"helmet", "with_helmet", "with helmet", "wearing_helmet", "helmet_on", "with-helmet"}
NEGATIVE = {"no_helmet", "no helmet", "without_helmet", "without helmet", "nohelmet", "head", "bare_head", "no-helmet"}
PLATE_NAMES = {"number-plate", "number_plate", "numberplate", "license-plate", "license_plate", "licence-plate", "plate"}

_LOCK = threading.Lock()
_STATE = {"model": None, "names": {}, "tried": False, "error": None}


def _load():
    with _LOCK:
        if _STATE["tried"]:
            return _STATE["model"]
        _STATE["tried"] = True
        try:
            from pathlib import Path
            if not Path(CUSTOM).is_file():
                raise FileNotFoundError(f"rider helmet model not found: {CUSTOM}")
            from ultralytics import YOLO
            model = YOLO(CUSTOM, task="detect")
            _STATE.update(model=model, names={int(k): str(v).lower() for k, v in (model.names or {}).items()})
            log.info("two-wheeler helmet judge: %s", CUSTOM)
        except Exception as exc:
            _STATE["error"] = repr(exc)
            log.warning("two-wheeler helmet judge unavailable: %s", exc)
        return _STATE["model"]


def status():
    _load()
    return {"model": ("custom: " + os.path.basename(CUSTOM)) if _STATE["model"] else None, "custom": bool(_STATE["model"]),
            "validated": False, "error": _STATE["error"]}


# ------------------------------------------------------------------ geometry
def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - ix * iy
    return ix * iy / u if u > 0 else 0.0


def _head_of(box, x, y):
    """Is (x, y) where the head of the person in `box` is (its upper 40 %, a little above it)?"""
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 - 0.1 * (y2 - y1) <= y <= y1 + 0.4 * (y2 - y1)


def bike_rider_box(vbox, fh, fw, up=0.7):
    """Stand-in rider box when no person was linked to a two-wheeler: the bike box stretched upward over where the
    rider's head and body are, so a rider the person detector missed (small, blurred, seen from behind) is still judged."""
    x1, y1, x2, y2 = vbox
    return [max(0.0, x1), max(0.0, y1 - up * (y2 - y1)), min(float(fw), x2), min(float(fh), y2)]


def rider_zone(bike, riders, fh, fw):
    """Box holding the two-wheeler and everybody on it (frame pixels): its box joined with the boxes of the persons linked
    to it; nobody linked: the bike box stretched upward (bike_rider_box)."""
    boxes = [list(bike)] + [list(r) for r in riders] if riders else [bike_rider_box(bike, fh, fw)]
    return [max(0.0, min(b[0] for b in boxes)), max(0.0, min(b[1] for b in boxes)),
            min(float(fw), max(b[2] for b in boxes)), min(float(fh), max(b[3] for b in boxes))]


def _sharpness(gray):
    """0..1: variance of the Laplacian on a 96 px tall copy (independent of the size), squashed."""
    if gray.size == 0 or gray.shape[0] < 4 or gray.shape[1] < 4:
        return 0.0
    s = 96.0 / gray.shape[0]
    g = cv2.resize(gray, (max(8, int(gray.shape[1] * s)), 96), interpolation=cv2.INTER_AREA)
    v = float(cv2.Laplacian(g, cv2.CV_32F).var())
    return v / (v + 60.0)


def make_view(frame, bike, riders=(), others=(), near=False, **meta):
    """What the judge needs of ONE frame for ONE two-wheeler, cut out now so that a queued job does not keep the whole
    frame alive. `bike` = the two-wheeler's box (all boxes the tracker has on it, joined), `riders` = boxes of the
    persons linked to it, `others` = boxes of persons NOT on it whose heads must not count (riders of other bikes; with a
    rider linked, also persons standing by), `near` = a person is close to it without being linked (blocks "vehicle
    only"). `meta` (frame id, time) is carried into the evidence. None when the crop would be too small.
    `quality` ranks the views of one two-wheeler for best-frame selection: the rider zone's height (pixels: a bigger rider,
    a bigger head) times the sharpness of its upper half (where the heads are)."""
    fh, fw = frame.shape[:2]
    zone = rider_zone(bike, riders, fh, fw)
    zw, zh = zone[2] - zone[0], zone[3] - zone[1]
    x1, x2 = max(0, int(zone[0] - SIDE_MARGIN * zw)), min(fw, int(zone[2] + SIDE_MARGIN * zw))
    y1, y2 = max(0, int(zone[1] - 0.15 * zh)), min(fh, int(zone[3] + 0.05 * zh))
    if x2 - x1 < 24 or y2 - y1 < 24:
        return None
    crop = frame[y1:y2, x1:x2].copy()
    top = crop[max(0, int(zone[1]) - y1):max(0, int(zone[1] + 0.5 * zh) - y1), max(0, int(zone[0]) - x1):max(0, int(zone[2]) - x1)]
    sharp = _sharpness(cv2.cvtColor(top, cv2.COLOR_BGR2GRAY)) if top.size else 0.0
    return dict(meta, crop=crop, origin=(x1, y1), zone=[round(v, 1) for v in zone], bike=[round(float(v), 1) for v in bike],
                riders=[list(r) for r in riders], others=[list(o) for o in others], near=bool(near or riders),
                quality=round(zh * sharp, 1), sharpness=round(sharp, 3))


# ------------------------------------------------------------------ one frame
def judge_view(view, min_head_px=MIN_HEAD_PX, min_conf=HEAD_MIN_CONF, plate_conf=0.35, augment=False):
    """Run the rider model on a view (make_view) -> the evidence of that frame (see `evidence`). `augment` = the model's
    test-time augmentation (the crop also at 0.83 / 0.67 scale and mirrored, ~1.5x the time): kept for a two-wheeler the
    plain pass has not decided - on the 17-12-2026 crossings it found the head on 3 of 8 riders (black full-face helmets,
    a mask) the plain pass saw nothing on, with no wrong answer."""
    model = _load()
    if not model:
        return dict(_meta(view), verdict=UNCERTAIN, reason="no helmet model available", heads=[], plate=None,
                    tiny=0, weak=0, ambiguous=0, foreign=0, seen=0, augmented=False)
    with _LOCK, gated():
        r = model.predict(view["crop"], imgsz=640, conf=RAW_CONF, augment=bool(augment), verbose=False)[0]
    names = _STATE["names"]
    dets = [(names.get(int(b.cls), ""), float(b.conf), [float(v) for v in b.xyxy[0]]) for b in (r.boxes if r.boxes is not None else [])]
    return dict(evidence(dets, view, min_head_px, min_conf, plate_conf, plate_class=any(n in PLATE_NAMES for n in names.values())),
                augmented=bool(augment))


def _meta(view):
    return {k: v for k, v in view.items() if k not in ("crop", "riders", "others")}


def evidence(dets, view, min_head_px=MIN_HEAD_PX, min_conf=HEAD_MIN_CONF, plate_conf=0.35, plate_class=True):
    """Detections of the rider model on a view's crop -> evidence of that frame:
    heads   = usable heads [{"verdict": HELMET | MISSING, "conf", "helmetConf", "noHelmetConf", "box", "px", "rel"}]
              (`rel` = centre relative to the bike box, used to follow a rider from frame to frame)
    tiny / weak / ambiguous / foreign = heads on the rider zone that are not evidence (too small, below headMinConf, both
              classes alike, wider than a head can be); seen = any head detection anywhere in the crop
    verdict = MISSING (a head without helmet) / HELMET (every head with one) / NO_RIDER (no head at all and nobody near)
              / UNCERTAIN, with its reason; plate = best number plate on the bike, None when the model has no plate class."""
    ox, oy = view["origin"]
    zx1, zy1, zx2, zy2 = view["zone"]
    bx1, by1, bx2, by2 = view["bike"]
    zw, zh = max(1.0, zx2 - zx1), max(1.0, zy2 - zy1)
    bw, bh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
    own, others = view.get("riders") or [], view.get("others") or []
    out = dict(_meta(view), heads=[], plate=None, tiny=0, weak=0, ambiguous=0, foreign=0, seen=0)
    cands = []
    best_plate = None
    for name, conf, b in dets:
        x1, y1, x2, y2 = b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if name in PLATE_NAMES:
            if conf >= plate_conf and bx1 - 0.1 * bw <= cx <= bx2 + 0.1 * bw and by1 <= cy <= by2 + 0.1 * bh \
                    and (best_plate is None or conf > best_plate[0]):
                best_plate = (conf, [x1, y1, x2, y2])
            continue
        pos, neg = name in POSITIVE, name in NEGATIVE
        if not (pos or neg):
            continue
        out["seen"] += 1
        # where a rider's head can be: over the rider zone, from a little above it down to the middle of the bike
        if not (zx1 - 0.1 * zw <= cx <= zx2 + 0.1 * zw and zy1 - 0.15 * zh <= cy <= by1 + 0.5 * bh):
            continue
        if any(_head_of(o, cx, cy) for o in others) and not any(_head_of(r, cx, cy) for r in own):
            continue                                       # the head of someone who is not on this bike
        side = min(x2 - x1, y2 - y1)
        if side < min_head_px:
            out["tiny"] += 1
            continue
        if x2 - x1 > MAX_HEAD_FRAC * zw:
            out["foreign"] += 1
            continue
        box = [x1, y1, x2, y2]
        for c in cands:                                    # the same head reported twice (helmet and no-helmet, or two boxes)
            if _iou(c["box"], box) >= 0.3 or (c["box"][0] <= cx <= c["box"][2] and c["box"][1] <= cy <= c["box"][3]):
                if conf > max(c["h"], c["n"]):
                    c["box"] = box
                c["h" if pos else "n"] = max(c["h" if pos else "n"], conf)
                break
        else:
            cands.append({"box": box, "h": conf if pos else 0.0, "n": conf if neg else 0.0})
    for c in cands:
        conf, other = max(c["h"], c["n"]), min(c["h"], c["n"])
        if other > 0 and conf - other < AMBIGUOUS:
            out["ambiguous"] += 1
            continue
        if conf < min_conf:
            out["weak"] += 1
            continue
        x1, y1, x2, y2 = c["box"]
        out["heads"].append({"verdict": HELMET if c["h"] >= c["n"] else MISSING, "conf": round(conf, 3), "helmetConf": round(c["h"], 3),
                             "noHelmetConf": round(c["n"], 3), "box": [round(v, 1) for v in c["box"]], "px": int(min(x2 - x1, y2 - y1)),
                             "rel": (round(((x1 + x2) / 2 - (bx1 + bx2) / 2) / bw, 3), round(((y1 + y2) / 2 - by1) / bh, 3))})
    if plate_class:
        out["plate"] = ({"detected": True, "conf": round(best_plate[0], 3), "box": [round(v, 1) for v in best_plate[1]]} if best_plate
                        else {"detected": False, "conf": None, "box": None})
    heads = out["heads"]
    if any(hd["verdict"] == MISSING for hd in heads):
        out.update(verdict=MISSING, reason="rider without helmet")
    elif heads:
        out.update(verdict=HELMET, reason="helmet on every rider seen")
    elif out["tiny"]:
        out.update(verdict=UNCERTAIN, reason="head too small to judge")
    elif out["ambiguous"]:
        out.update(verdict=UNCERTAIN, reason="head unclear (helmet and no-helmet score alike)")
    elif out["weak"]:
        out.update(verdict=UNCERTAIN, reason="head unclear (low confidence)")
    elif out["foreign"]:
        out.update(verdict=UNCERTAIN, reason="head seen near, not on, the two-wheeler")
    elif out["near"] or out["seen"]:
        out.update(verdict=UNCERTAIN, reason="head not visible")
    else:
        out.update(verdict=NO_RIDER, reason="no rider found on the two-wheeler")
    return out


# ------------------------------------------------------------------ several frames
def _riders(evs):
    """Follow the heads of one two-wheeler from frame to frame by their place on the bike (relative to the bike box; a head
    joins the nearest rider within 0.35 bike sizes not already taken in that frame): rider and pillion keep their places, so
    each gets its own evidence. -> per rider {"h", "m": summed helmet / no-helmet confidence, "frames", "best", "bestH",
    "bestM", "px", "rel"}."""
    slots = []
    for e in sorted(evs, key=lambda e: (e.get("t") or 0.0, e.get("fid") or 0)):
        used = set()
        for hd in sorted(e["heads"], key=lambda hd: -hd["conf"]):
            rx, ry = hd["rel"]
            free = [(math.hypot(rx - s["rel"][0], ry - s["rel"][1]), i) for i, s in enumerate(slots) if i not in used]
            d, i = min(free) if free else (None, None)
            if d is None or d > 0.35:
                slots.append({"rel": (rx, ry), "h": 0.0, "m": 0.0, "frames": 0, "best": 0.0, "bestH": 0.0, "bestM": 0.0, "px": 0})
                i = len(slots) - 1
            s = slots[i]
            used.add(i)
            s["rel"] = ((s["rel"][0] * s["frames"] + rx) / (s["frames"] + 1), (s["rel"][1] * s["frames"] + ry) / (s["frames"] + 1))
            s["frames"] += 1
            s["h" if hd["verdict"] == HELMET else "m"] += hd["conf"]
            s["best"] = max(s["best"], hd["conf"])
            s["bestH"], s["bestM"] = max(s["bestH"], hd["helmetConf"]), max(s["bestM"], hd["noHelmetConf"])
            s["px"] = max(s["px"], hd["px"])
    return slots


def riders_summary(evs):
    """Per rider seen on the two-wheeler (rider, pillion): frames with a usable head, summed helmet / no-helmet evidence,
    best confidences and the largest head size - what the event and the alert report."""
    return [{"frames": s["frames"], "helmetScore": round(s["h"], 3), "noHelmetScore": round(s["m"], 3), "helmetConf": round(s["bestH"], 3),
             "noHelmetConf": round(s["bestM"], 3), "headPx": s["px"]} for s in _riders([e for e in evs if e])]


def decide(evs, min_score=DECIDE_MIN_SCORE, min_no_rider=3):
    """(verdict, reason) of one two-wheeler from the evidence of its judged frames (judge_view results, any order).
    Each rider on its own: the answer with the larger summed confidence wins when it reaches `min_score` and holds
    AGREEMENT of that rider's evidence. A rider seen in only one of several usable frames (a passer-by, a glimpse) does
    not decide. MISSING when any rider is MISSING; HELMET when every rider who decides is HELMET and none contradicts
    itself; NO_RIDER when at least `min_no_rider` frames, all of them, found nobody on the bike; else UNCERTAIN."""
    evs = [e for e in evs if e]
    usable = sum(1 for e in evs if e["heads"])
    if usable:
        need = 1 if usable == 1 else 2
        decided, conflict, best = [], 0, 0.0
        for s in _riders(evs):
            best = max(best, s["best"])
            if s["frames"] < need:
                continue
            win, w = (MISSING, s["m"]) if s["m"] > s["h"] else (HELMET, s["h"])
            if w < min_score:
                continue
            if w < AGREEMENT * (s["h"] + s["m"]):
                conflict += 1
            else:
                decided.append(win)
        frames = f"{usable} frame{'s' if usable > 1 else ''}"
        if MISSING in decided:
            return MISSING, f"rider without helmet ({frames})"
        if decided and not conflict:
            return HELMET, f"helmet on every rider ({frames})"
        if conflict:
            return UNCERTAIN, "views of the head disagree"
        return UNCERTAIN, f"helmet evidence too weak (best {best:.2f} in {frames})"
    if not evs:
        return UNCERTAIN, "rider not judged"
    if len(evs) >= min_no_rider and all(e["verdict"] == NO_RIDER for e in evs):
        return NO_RIDER, f"no rider found on the two-wheeler in {len(evs)} frames"
    rest = [e["reason"] for e in evs if e["verdict"] != NO_RIDER]
    if rest:
        return UNCERTAIN, Counter(rest).most_common(1)[0][0]
    return UNCERTAIN, f"nobody seen on the two-wheeler, but in only {len(evs)} frame{'s' if len(evs) > 1 else ''}"
