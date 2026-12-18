#!/usr/bin/env python3
"""Pack every snapshot of the two-wheeler helmet module (the crossing events: compliant / missing / unverified / vehicle only)
into ONE zip, with a table of what the judge said about each.

    python3 backend/tools/twhelmet_train/pack_snapshots.py                         # everything
    python3 backend/tools/twhelmet_train/pack_snapshots.py 2026-11-19              # one day
    python3 backend/tools/twhelmet_train/pack_snapshots.py 2026-12-17 2026-12-18   # several days (17-12-2026 18-12-2026 works too)
    python3 backend/tools/twhelmet_train/pack_snapshots.py --since 2026-11-15      # a day and everything after it
    python3 backend/tools/twhelmet_train/pack_snapshots.py --since 2026-12-01 --until 2026-12-15   # a range of days
    python3 backend/tools/twhelmet_train/pack_snapshots.py --new                   # only snapshots not packed before
    python3 backend/tools/twhelmet_train/pack_snapshots.py --label unverified      # one verdict only (compliant|missing|unverified|vehicle_only)

The zip lands next to the snapshots - <SNAPSHOT_DIR>/../twhelmet_snapshots_<days>_packed_<time>.zip, i.e. on the partition that
holds the images (on the box /userdata/pyrotech-vision, not the small root partition) - or in $OUT_DIR. It refuses to start when
that partition has less free space than the images take, and removes a half-written zip on failure. Inside:
    <label>/<snapshot id>.jpg            the annotated crossing picture (what the UI shows)
    <label>/<snapshot id>_original.jpg   the clean frame, when the module saved one
    events.csv                           one line per snapshot: time, camera, track, verdict, category, reason, decidedAfterSec,
                                         per-rider votes / confidences / head size, the crossing box and the line
    events.json                          the same records in full
Pictures are stored as they are (no recompression): the exact JPEG files the backend wrote.

Which snapshots: the backend's own index (DATA_DIR/snapshots.json + detections.json) gives the details of each crossing, but it
keeps only the newest records of all modules together (AIV_MAX_EVENT_RECORDS, default 5000). So the day folders
<SNAPSHOT_DIR>/twhelmet_detection/YYYY/MM/DD/ are read too: a picture that is on disk but no longer in the index is packed as
well, under <label>/<file name>.jpg, with what its file name tells (time, camera, verdict) and source=folder in events.csv.
Index rows whose image is no longer on disk are counted and skipped. Paths come from the backend's configuration
(AIV_SNAPSHOT_DIR / AIV_DATA_DIR, .env), so it works wherever they are.
Run it on the box, then copy the zip to the PC (run on the PC):
    scp linaro@<box>:/userdata/pyrotech-vision/twhelmet_snapshots_*.zip .
"""
import csv
import io
import json
import os
import re
import shutil
import sys
import time
import zipfile
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from backend import config  # noqa: E402

MODULE = "twhelmet"
FIELDS = ["snapshotId", "eventId", "timestamp", "cameraId", "label", "category", "confirmed", "verdict", "reason", "decidedAfterSec",
          "trackId", "direction", "confidence", "riders", "box", "line", "frameSize", "file", "originalFile", "source"]
# verdict labels of the module (backend/detection/modules.py) by the form they take in snapshot file names
LABELS = {"helmet_compliant": ("Helmet compliant", "compliant"), "helmet_missing": ("Helmet missing", "missing"),
          "helmet_unverified": ("Helmet unverified", "unverified"), "vehicle_only": ("Vehicle only", "vehicle_only")}
NAME_RX = re.compile(r"^(?P<cam>.+?)_" + MODULE + r"_(?P<label>.+)_(?P<d>\d{8})_(?P<t>\d{6})_(?P<ms>\d{3})_[0-9a-f]{4}\.jpg$")
FRESH_SEC = 10          # a picture younger than this may still be being written: left for the next run


def main(argv):
    days, since, until, new, label = set(), None, None, False, None
    args = list(argv)
    try:
        while args:
            a = args.pop(0)
            if a == "--new":
                new = True
            elif a == "--since":
                since = _day(args.pop(0))
            elif a == "--until":
                until = _day(args.pop(0))
            elif a == "--label":
                label = args.pop(0).strip().lower().replace("-", "_")
            elif a.startswith("-"):
                print(__doc__)
                return 2
            else:
                days.add(_day(a))
    except IndexError:
        print(__doc__)
        return 2
    except ValueError as e:
        print(e)
        return 2

    def wanted(day):
        return (not days or day in days) and (not since or day >= since) and (not until or day <= until)

    data_dir = Path(config.DATA_DIR)
    snap_root = Path(config.SNAPSHOT_DIR).resolve()
    snaps = _load(data_dir / "snapshots.json")
    dets = {d.get("eventId"): d for d in _load(data_dir / "detections.json") if d.get("eventId")}
    seen_file = snap_root / f"{MODULE}_detection" / ".packed_snapshots"
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    rows, missing = [], 0

    # 1. the backend's index: every crossing with its details
    for s in snaps:
        if s.get("module") != MODULE:
            continue
        if not wanted((s.get("timestamp") or "")[:10]):
            continue
        if new and s["id"] in seen:
            continue
        lab = (s.get("type") or "").replace(f"{MODULE}_", "") or "unknown"
        if label and lab != label:
            continue
        files = [(key, snap_root / s[key]) for key in ("path", "originalPath") if s.get(key)]
        present = [(k, p) for k, p in files if p.exists()]
        missing += len(files) - len(present)
        if not present:
            continue                                   # an index row whose pictures are gone: nothing to pack
        rows.append((s, lab, dets.get(s.get("eventId"), {}), present, "index"))

    # 2. the day folders: pictures the index no longer lists (it keeps only the newest records of all modules)
    indexed = {s.get(k) for s in snaps if s.get("module") == MODULE for k in ("path", "originalPath") if s.get(k)}
    cam_ids = _camera_ids(data_dir)
    now = time.time()
    from_folder = 0
    for day, day_dir in _day_dirs(snap_root / f"{MODULE}_detection"):
        if not wanted(day):
            continue
        try:
            names = sorted(os.listdir(day_dir))
        except OSError:
            continue
        name_set = set(names)
        rel_dir = day_dir.relative_to(snap_root).as_posix()
        for name in names:
            if not name.endswith(".jpg") or name.endswith("_original.jpg"):
                continue
            rel = f"{rel_dir}/{name}"
            if rel in indexed or (new and rel in seen):
                continue
            p = day_dir / name
            try:
                if now - p.stat().st_mtime < FRESH_SEC:
                    continue
            except OSError:
                continue
            m = NAME_RX.match(name)
            text, lab = LABELS.get(m["label"], (m["label"], m["label"])) if m else ("unknown", "unknown")
            if label and lab != label:
                continue
            rec = {"id": None, "path": rel, "module": MODULE, "type": f"{MODULE}_{lab}", "label": text,
                   "cameraId": cam_ids.get(m["cam"], m["cam"]) if m else None,
                   "timestamp": (datetime.strptime(m["d"] + m["t"], "%Y%m%d%H%M%S").isoformat() + f".{m['ms']}") if m else day}
            present = [("path", p)]
            orig = name[:-4] + "_original.jpg"
            if orig in name_set:
                rec["originalPath"] = f"{rel_dir}/{orig}"
                present.append(("originalPath", day_dir / orig))
            rows.append((rec, lab, {}, present, "folder"))
            from_folder += 1

    what = (f"{', '.join(sorted(days))}" if days else "all days") + (f" since {since}" if since else "") + \
        (f" until {until}" if until else "") + (" not packed before" if new else "") + (f" label {label}" if label else "")
    if not rows:
        print(f"nothing to pack ({what}) - {sum(1 for s in snaps if s.get('module') == MODULE)} {MODULE} snapshots in the index, "
              f"{missing} image file(s) missing on disk; snapshot folder {snap_root}")
        return 0
    rows.sort(key=lambda r: str(r[0].get("timestamp") or ""))
    need = sum(p.stat().st_size for _s, _l, _d, present, _o in rows for _k, p in present)
    out_dir = Path(os.environ.get("OUT_DIR") or snap_root.parent)
    out_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(out_dir).free
    if free < need + 50 * 1024 * 1024:
        print(f"not enough space in {out_dir}: {free / 1e6:.0f} MB free, {need / 1e6:.0f} MB of images to pack. "
              f"Use OUT_DIR=<folder on a bigger partition>, or pack fewer days / --new / --label.")
        return 1
    if days:
        tag = "_".join(sorted(days)) if len(days) <= 3 else f"{min(days)}_to_{max(days)}"
    elif since or until:
        tag = f"{since or 'start'}_to_{until or 'now'}"
    else:
        tag = "new" if new else "all"
    zip_path = out_dir / f"{MODULE}_snapshots_{tag}{'_' + label if label else ''}_packed_{datetime.now():%Y%m%d-%H%M%S}.zip"
    n = 2
    while zip_path.exists():                           # two runs in the same second: never overwrite a zip
        zip_path = zip_path.with_name(f"{zip_path.stem.rsplit('~', 1)[0]}~{n}.zip")
        n += 1
    counts, per_day = {}, {}
    try:
        _pack(zip_path, rows, counts, per_day)
    except BaseException:
        zip_path.unlink(missing_ok=True)               # never leave a half-written zip filling the disk
        raise
    seen_file.parent.mkdir(parents=True, exist_ok=True)
    with open(seen_file, "a") as f:                    # remembered for --new
        f.write("".join((s["id"] or s["path"]) + "\n" for s, _l, _d, _p, _o in rows))
    print(f"{len(rows)} snapshots ({what}) | " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" | {need / 1e6:.1f} MB of JPEG")
    print("per day: " + ", ".join(f"{d} {n}" for d, n in sorted(per_day.items()))
          + (f" | {from_folder} found in the day folders only (no longer in the backend's list: time, camera, verdict from the file name)"
             if from_folder else "")
          + (f" | {missing} image file(s) listed in the index but missing on disk (skipped)" if missing else ""))
    print(f"written {zip_path} ({zip_path.stat().st_size / 1e6:.1f} MB)")
    print(f"copy to the PC (run on the PC):  scp linaro@<box>:{zip_path} .")
    return 0


def _pack(zip_path, rows, counts, per_day):
    records, csv_rows = [], []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for s, lab, d, present, origin in rows:
            rec = {k: s.get(k, d.get(k)) for k in ("eventId", "timestamp", "cameraId", "label", "category", "confirmed", "verdict", "reason",
                                                  "decidedAfterSec", "trackId", "direction", "confidence", "box", "line", "frameSize")}
            rec["snapshotId"] = s["id"] or ""
            rec["source"] = origin
            riders = s.get("riders") or d.get("riders") or []
            rec["riders"] = "; ".join(f"{r.get('verdict')} votes={','.join(map(str, r.get('votes') or []))} helmet={r.get('helmetConf')} "
                                      f"noHelmet={r.get('noHelmetConf')} headPx={r.get('headPx')} ({r.get('reason')})" for r in riders)
            rec["file"] = rec["originalFile"] = ""
            ident = s["id"] or Path(s["path"]).stem       # pictures known only from the folder keep their file name
            for key, src in present:
                arc = f"{lab}/{ident}{'_original' if key == 'originalPath' else ''}.jpg"
                z.write(src, arc, compress_type=zipfile.ZIP_STORED)     # JPEG as is: the exact bytes the backend wrote
                rec["originalFile" if key == "originalPath" else "file"] = arc
            counts[lab] = counts.get(lab, 0) + 1
            day = str(s.get("timestamp") or "")[:10]
            per_day[day] = per_day.get(day, 0) + 1
            records.append(dict(d, snapshot=s, file=rec["file"], originalFile=rec["originalFile"], source=origin))
            csv_rows.append({k: (json.dumps(rec.get(k)) if k in ("box", "line", "frameSize") else rec.get(k)) for k in FIELDS})
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(csv_rows)
        z.writestr("events.csv", buf.getvalue())
        z.writestr("events.json", json.dumps(records, indent=1, default=str))


def _day(text):
    """'2026-12-17', '17-12-2026', '17/12/2026' or '2026/12/17' -> '2026-12-17'."""
    t = text.strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"not a date: {text!r} (use 2026-12-17 or 17-12-2026)")


def _day_dirs(base):
    """(YYYY-MM-DD, folder) of every day folder <base>/YYYY/MM/DD."""
    if not base.is_dir():
        return
    for y in sorted(p for p in base.iterdir() if p.is_dir() and p.name.isdigit()):
        for m in sorted(p for p in y.iterdir() if p.is_dir() and p.name.isdigit()):
            for d in sorted(p for p in m.iterdir() if p.is_dir() and p.name.isdigit()):
                try:
                    yield date(int(y.name), int(m.name), int(d.name)).isoformat(), d
                except ValueError:
                    continue


def _camera_ids(data_dir):
    """Camera id by the form it takes in snapshot file names (CAM-02 -> CAM_02)."""
    data = _load(data_dir / "cameras.json")
    cams = data.get("cameras", []) if isinstance(data, dict) else data
    return {re.sub(r"[^a-z0-9]+", "_", str(c.get("id")).lower()).strip("_").upper(): c.get("id") for c in cams if c.get("id")}


def _load(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return []


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
