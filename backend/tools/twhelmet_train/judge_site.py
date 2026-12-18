"""Run the shipped single-frame judge (backend.detection.crossing.judge) over a labelled own-camera set and score every labelled
head: does the judge confirm the right class, the wrong class, or leave it unverified? This is the number a client cares about
(box mAP on web photos is not), and it is per head position / size, which is what the camera-zone map is built from.

    AIV_TWHELMET_MODEL=<weights.pt> python3 judge_site.py --set <labelled dir> [--set ...] --raw <capture dir with the .json files> [--raw ...] \
        --json out.json [--min-conf 0.35 --min-head 28]

<labelled dir> = images/ + labels/ (YOLO: 0 bike, 1 helmet, 2 no-helmet). The .json next to each captured frame (riders linked to
each two-wheeler) gives the view the engine would have judged: the rider zone of the two-wheeler the head is on (its box joined
with its linked riders; nobody linked: the bike stretched upward, judge.bike_rider_box) - what the live module judges per frame.
The labelled head's verdict is the judged head it falls in (plain pass, headMinConf); none = unverified with the frame's reason.
Output: one record per labelled head (label, verdict, confidences, headPx, centre, size, day, crop kind) and summary tables."""
import argparse
import collections
import glob
import json
import os
import sys

import cv2

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import backend  # noqa: E402,F401
from backend.detection.crossing import judge as jd  # noqa: E402

CLS = {1: "helmet", 2: "no-helmet"}


def centre_in(box, x, y, up=0.0):
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 - up * (y2 - y1) <= y <= y2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", action="append", required=True)
    ap.add_argument("--raw", action="append", required=True)
    ap.add_argument("--json", required=True)
    ap.add_argument("--min-conf", type=float, default=jd.HEAD_MIN_CONF, help="headMinConf")
    ap.add_argument("--min-head", type=int, default=jd.MIN_HEAD_PX)
    a = ap.parse_args()
    metas = {}
    for r in a.raw:
        for jf in glob.glob(os.path.join(r, "**", "*.json"), recursive=True):
            metas[os.path.basename(jf)[:-5]] = json.load(open(jf))
    recs = []
    for s in a.set:
        for lf in sorted(glob.glob(os.path.join(s, "labels", "*.txt"))):
            base = os.path.basename(lf)[:-4]
            heads = []
            for l in open(lf):
                p = l.split()
                if len(p) == 5 and int(p[0]) in CLS:
                    heads.append((int(p[0]), *map(float, p[1:])))
            if not heads:
                continue
            img = cv2.imread(os.path.join(s, "images", base + ".jpg"))
            fh, fw = img.shape[:2]
            m = metas.get(base, {"twoWheelers": []})
            for c, cx, cy, w, h in heads:
                x, y, hw, hh = cx * fw, cy * fh, w * fw, h * fh
                kind, bike, riders = None, None, []
                # the two-wheeler the head is on: the one a linked rider's head area (top 40 % of the person box) holds it for,
                # else the one whose box stretched upward holds it
                for t in m["twoWheelers"]:
                    for p in t.get("riders", []):
                        px1, py1, px2, py2 = p["box"]
                        if px1 <= x <= px2 and py1 - 0.1 * (py2 - py1) <= y <= py1 + 0.4 * (py2 - py1):
                            kind, bike, riders = "person", t["box"], [r["box"] for r in t.get("riders", [])]
                if bike is None:
                    for t in m["twoWheelers"]:
                        if centre_in(t["box"], x, y, up=1.0):
                            kind, bike, riders = "bike-area", t["box"], [r["box"] for r in t.get("riders", [])]
                if bike is None:                                   # no capture metadata: a stand-in two-wheeler below the head
                    kind = "synthetic"
                    bike = [max(0.0, x - 2.0 * hw), min(float(fh), y + 1.5 * hh), min(float(fw), x + 2.0 * hw), min(float(fh), y + 7 * hh)]
                view = jd.make_view(img, bike, riders)
                ev = jd.judge_view(view, min_head_px=a.min_head, min_conf=a.min_conf) if view is not None else None
                hd = next((hd for hd in (ev or {}).get("heads", []) if hd["box"][0] <= x <= hd["box"][2] and hd["box"][1] <= y <= hd["box"][3]), None)
                if hd is not None:
                    res = {"verdict": hd["verdict"], "helmetConf": hd["helmetConf"], "noHelmetConf": hd["noHelmetConf"], "reason": "head judged", "headPx": hd["px"]}
                else:
                    res = {"verdict": jd.UNCERTAIN, "helmetConf": 0, "noHelmetConf": 0, "reason": ev["reason"] if ev else "rider too small to judge", "headPx": None}
                recs.append({"frame": base, "day": base.split("_")[1] if "_" in base else "", "label": CLS[c], "verdict": res["verdict"],
                             "helmetConf": res["helmetConf"], "noHelmetConf": res["noHelmetConf"], "reason": res["reason"],
                             "headPx": res.get("headPx"), "cx": round(x), "cy": round(y), "w": round(hw), "h": round(hh), "crop": kind,
                             # where the two-wheeler touches the ground (the point that crosses the line) - for zone_map.py --at ground
                             "gx": round((bike[0] + bike[2]) / 2) if bike else round(x), "gy": round(bike[3]) if bike else round(y + 5 * hh)})
    # summaries
    def table(rows):
        t = collections.Counter((r["label"], r["verdict"]) for r in rows)
        out = {}
        for lab in ("helmet", "no-helmet"):
            n = sum(v for (l, _v), v in t.items() if l == lab)
            out[lab] = {"n": n, "confirmed helmet": t[(lab, jd.HELMET)], "confirmed no-helmet": t[(lab, jd.MISSING)],
                        "unverified": n - t[(lab, jd.HELMET)] - t[(lab, jd.MISSING)]}
        conf = t[("helmet", jd.HELMET)] + t[("no-helmet", jd.MISSING)]
        wrong = t[("helmet", jd.MISSING)] + t[("no-helmet", jd.HELMET)]
        out["confirmed"] = conf + wrong
        out["confirmed right"] = conf
        out["confirmed wrong"] = wrong
        out["precision of confirmed"] = round(conf / (conf + wrong), 3) if conf + wrong else None
        out["coverage (confirmed / heads)"] = round((conf + wrong) / len(rows), 3) if rows else None
        return out
    summary = {"all": table(recs)}
    for d in sorted({r["day"] for r in recs}):
        summary["day " + d] = table([r for r in recs if r["day"] == d])
    for lo, hi in ((0, 28), (28, 40), (40, 60), (60, 1000)):
        rows = [r for r in recs if lo <= min(r["w"], r["h"]) < hi]
        if rows:
            summary[f"head {lo}-{hi} px"] = table(rows)
    json.dump({"weights": os.environ.get("AIV_TWHELMET_MODEL") or jd.CUSTOM, "headMinConf": a.min_conf, "minHeadPx": a.min_head,
               "heads": len(recs), "summary": summary, "records": recs}, open(a.json, "w"), indent=1)
    for k, v in summary.items():
        print(k, json.dumps(v))


if __name__ == "__main__":
    main()
