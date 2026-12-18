#!/usr/bin/env python3
"""Line Crossing dataset collector - every snapshot of the two Gate 2 cameras, in one folder, continuously.

Collects every snapshot that the Line Crossing modules (Two-Wheeler Helmet (Line Crossing) and Person Line Crossing)
save for the two Gate 2 cameras, while the system keeps running, and packs the result into a ZIP for analysis /
retraining:

    gate_2_Line_Crossing/
        Camera_1/2026-12-18_10-15-30-123_helmet_missing_T654_in_SN-20261218101530-a1b2c3_annotated.jpg
                 2026-12-18_10-15-30-123_helmet_missing_T654_in_SN-20261218101530-a1b2c3_original.jpg
        Camera_2/...
        metadata.csv      one row per crossing: time, camera, verdict, reason, confidences, track, box, line, files, sha256
        metadata.jsonl    the backend's complete record of every crossing (judge votes, riders, plate ...)
        cameras.json      which camera is Camera_1 and which is Camera_2

Run it on the box from the repository folder (only the Python standard library is needed):

    python3 backend/tools/line_crossing_collector.py cameras        # list the cameras, shows which ones match "Gate 2"
    python3 backend/tools/line_crossing_collector.py run            # collect continuously (Ctrl+C stops)
    python3 backend/tools/line_crossing_collector.py run --camera1 CAM-05 --camera2 CAM-06     # choose the cameras
    python3 backend/tools/line_crossing_collector.py status         # what has been collected so far
    python3 backend/tools/line_crossing_collector.py zip            # one ZIP with everything collected
    python3 backend/tools/line_crossing_collector.py zip --since 2026-12-18 --max-mb 200      # one day on, 200 MB parts
    python3 backend/tools/line_crossing_collector.py service | sudo tee /etc/systemd/system/gate2-line-crossing.service

How it stays out of the way of the running system:
  * It only reads. It asks the backend API which line-crossing snapshots exist (GET /api/events/version - a tiny
    change token - and /api/snapshots?cameraId=..&module=.. only when that token changed). Detection code, camera
    connections and all other modules are not touched, and it runs at low CPU / disk priority.
  * The pictures are the backend's own JPEG files, byte for byte - same quality, same resolution, never re-encoded.
    On the box they are hard-linked from the snapshot folder (no extra disk space; the copy stays even if the
    snapshot is deleted in the UI later) or copied when a link is not possible. From another PC (--api
    http://<box>:5173/api) they are downloaded through the API. The SHA-256 of every file is in metadata.csv.
  * A backend that restarts or is unreachable is expected: the collector waits (2, 4, 8, 15, 30 s ...) and, when the
    backend answers again, re-reads the snapshot list and collects whatever is new. Nothing is lost and nothing is
    collected twice: metadata.jsonl records every collected snapshot, also across restarts of the collector.
  * On the box it also looks into the snapshot folders, so snapshots that have dropped out of the backend's list
    (it keeps the newest 5000 records of all modules together) are still collected.
  * It never fills the disk: copies and downloads pause while the partition has less than --min-free-mb free.
"""
import argparse
import csv
import getpass
import hashlib
import http.client
import io
import json
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("collector")

REPO = Path(__file__).resolve().parents[2]          # <repo>  (this file: <repo>/backend/tools/)
LINE_MODULES = ("twhelmet", "pcross")              # Two-Wheeler Helmet (Line Crossing), Person Line Crossing
DEFAULT_API = "http://127.0.0.1:8000/api"
BACKOFF = (2, 4, 8, 15, 30)                         # seconds between attempts while the backend does not answer
INCREMENTAL_LIMIT = 50                              # newest records read per camera/module when something changed
FULL_LIMIT = 5000                                   # the backend's own maximum
FULL_PASS_EVERY = 1800                              # also re-read the complete list every 30 min (safety net)
DISK_SCAN_EVERY = 60                                # seconds between looks into the snapshot folders (box only)
DISK_MIN_AGE = 60                                   # files younger than this are left to the index (record has the details)
STOP = threading.Event()

CSV_FIELDS = ["timestamp", "camera", "cameraId", "cameraName", "module", "label", "verdict", "category", "confirmed", "reason",
              "confidence", "trackId", "direction", "decidedAfterSec", "riders", "plate", "box", "crossingPoint", "line",
              "frameSize", "width", "height", "annotatedFile", "originalFile", "annotatedBytes", "originalBytes",
              "annotatedSha256", "originalSha256", "snapshotId", "status", "source", "sourceKey", "collectedAt"]
# label names of the two modules (backend/detection/modules.py) - for snapshots known only by their file name
KNOWN_LABELS = {"twhelmet": ("Helmet compliant", "Helmet missing", "Helmet unverified", "Vehicle only"),
                "pcross": ("Person IN", "Person OUT")}
FNAME_RX = re.compile(r"^(?P<label>.+)_(?P<d>\d{8})_(?P<t>\d{6})_(?P<ms>\d{3})_(?P<hex>[0-9a-f]{4})\.jpg$")


# ------------------------------------------------------------------------------------------------ small helpers
def slug(text):
    """Same rule as the backend's snapshot file names (backend/services/events.py _slug)."""
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "event"


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_ts(value):
    """Record timestamp (ISO with offset) -> naive local datetime of this machine."""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def parse_day(text, what):
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        raise SystemExit(f"{what} must look like 2026-12-18 (got {text!r})")


def free_mb(path):
    try:
        return shutil.disk_usage(path).free / 1e6
    except OSError:
        return float("inf")


def human_mb(n_bytes):
    return f"{n_bytes / 1e6:.1f} MB" if n_bytes < 1e9 else f"{n_bytes / 1e9:.2f} GB"


def dotenv_value(name):
    """Value of name in <repo>/backend/.env or <repo>/.env (the backend reads them in that order)."""
    for env in (REPO / "backend" / ".env", REPO / ".env"):
        try:
            for line in env.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith(f"{name}=") or line.startswith(f"export {name}="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
        except OSError:
            continue
    return None


def snapshot_root_candidates(explicit=None):
    """Where the backend may keep its snapshots, most specific first (same rules as backend/config.py)."""
    out = []
    for raw in (explicit, os.environ.get("AIV_SNAPSHOT_DIR"), dotenv_value("AIV_SNAPSHOT_DIR")):
        if raw:
            p = Path(raw).expanduser()
            out.append(p if p.is_absolute() else REPO / "backend" / p)     # relative paths: against backend/
    data = os.environ.get("AIV_DATA_DIR") or dotenv_value("AIV_DATA_DIR")
    if data:
        p = Path(data).expanduser()
        out.append((p if p.is_absolute() else REPO / "backend" / p) / "snapshots")
    out += [Path("/userdata/pyrotech-vision/snapshots"), REPO / "backend" / "snapshots", REPO / "backend" / "data" / "snapshots",
            Path.home() / ".local" / "share" / "AIVISION" / "data" / "snapshots"]
    seen, uniq = set(), []
    for p in out:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def find_snapshot_root(explicit=None, modules=LINE_MODULES):
    """First candidate folder that holds line-crossing snapshot folders (None: not on this machine)."""
    for p in snapshot_root_candidates(explicit):
        if any((p / f"{m}_detection").is_dir() for m in modules):
            return p.resolve()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_dir():
            return p.resolve()
    return None


# ------------------------------------------------------------------------------------------------ backend API
class BackendDown(Exception):
    """The backend did not answer properly (stopped, restarting, network) - try again later."""


class Gone(Exception):
    """HTTP 404: the snapshot no longer exists."""


class NoSpace(Exception):
    """The dataset partition is below the free-space reserve."""


class Api:
    def __init__(self, base, timeout=10.0):
        base = base.strip().rstrip("/")
        if "://" not in base:
            base = "http://" + base
        if urllib.parse.urlparse(base).path in ("", "/"):
            base += "/api"
        self.base, self.timeout = base, timeout
        # the backend runs on this machine / the LAN: never route it through an HTTP proxy from the environment
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _open(self, path, params=None, timeout=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"User-Agent": "line-crossing-collector", "Cache-Control": "no-cache"})
        try:
            return self.opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise Gone(path) from e
            if e.code >= 500 or e.code in (408, 429):     # 502/503/504 also from the web UI proxy while the backend is down
                raise BackendDown(f"HTTP {e.code} on {path}") from e
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise BackendDown(str(getattr(e, "reason", None) or e)) from e

    def get_json(self, path, params=None):
        try:
            with self._open(path, params) as r:
                data = r.read()
        except (http.client.HTTPException, OSError) as e:         # connection dropped while reading the reply
            raise BackendDown(f"reply interrupted on {path}: {e}") from e
        try:
            return json.loads(data)
        except ValueError as e:
            raise BackendDown(f"{self.base}{path} did not answer with JSON - is this the PYROTECH VISION API address?") from e

    def download(self, path, dst):
        """Stream the file to dst. Returns (bytes, sha256). An interrupted / short transfer raises BackendDown."""
        h, n = hashlib.sha256(), 0
        with self._open(path, timeout=max(30.0, self.timeout)) as r, open(dst, "wb") as f:
            expected = int(r.headers.get("Content-Length") or -1)
            while True:
                try:
                    chunk = r.read(1 << 16)
                except (http.client.HTTPException, OSError) as e:
                    raise BackendDown(f"download interrupted: {e}") from e
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                n += len(chunk)
        if expected >= 0 and n != expected:
            raise BackendDown(f"download incomplete ({n} of {expected} bytes)")
        return n, h.hexdigest()

    def cameras(self):
        data = self.get_json("/cameras")
        return data if isinstance(data, list) else (data.get("items") or [])


# ------------------------------------------------------------------------------------------------ dataset folder
class Dataset:
    """The output folder. metadata.jsonl is the append-only record of every collected snapshot (it is also the
    memory that prevents duplicates); metadata.csv is the same as a table."""

    def __init__(self, root):
        self.root = Path(root)
        self.jsonl = self.root / "metadata.jsonl"
        self.csv = self.root / "metadata.csv"
        self.zipped_file = self.root / ".zipped"
        self.done = {}                 # sourceKey -> status
        self.count_rows = 0

    def open(self, write=False):
        """write=True only for the collector itself; status / zip just read (they may run next to the collector)."""
        if write:
            self.root.mkdir(parents=True, exist_ok=True)
            for p in self.root.rglob("*.part"):       # leftovers of an interrupted copy / download
                p.unlink(missing_ok=True)
        rows = self.rows()
        self.done = {r.get("sourceKey"): r.get("status") for r in rows}
        self.count_rows = len(rows)
        if write and self._csv_count() != len(rows):  # interrupted between the two appends: rebuild the table
            self.rebuild_csv(rows)
        return self

    def rows(self):
        out = []
        try:
            with open(self.jsonl, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue                      # a line cut off by a crash: that snapshot is collected again
        except OSError:
            pass
        return out

    def _csv_count(self):
        try:
            with open(self.csv, encoding="utf-8", newline="") as f:
                return max(0, sum(1 for _ in csv.reader(f)) - 1)
        except OSError:
            return -1 if self.count_rows else 0

    def rebuild_csv(self, rows):
        tmp = Path(str(self.csv) + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            w.writeheader()
            for r in rows:
                w.writerow(csv_row(r))
        os.replace(tmp, self.csv)

    def append(self, entry):
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with open(self.jsonl, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        new = not self.csv.exists()
        with open(self.csv, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerow(csv_row(entry))
        self.done[entry["sourceKey"]] = entry["status"]
        self.count_rows += 1

    def cameras(self):
        return read_json(self.root / "cameras.json", None)

    def save_cameras(self, mapping):
        write_json_atomic(self.root / "cameras.json", mapping)

    def zipped(self):
        try:
            return set(self.zipped_file.read_text(encoding="utf-8").split())
        except OSError:
            return set()

    def mark_zipped(self, keys):
        with open(self.zipped_file, "a", encoding="utf-8") as f:
            f.write("".join(k + "\n" for k in keys))


def csv_row(entry):
    rec, files = entry.get("record") or {}, entry.get("files") or {}
    riders = rec.get("riders") or []
    plate = rec.get("plate")
    ann, org = files.get("annotated") or {}, files.get("original") or {}
    return {
        "timestamp": entry.get("timestamp"), "camera": entry.get("camera"), "cameraId": rec.get("cameraId"),
        "cameraName": rec.get("cameraName"), "module": rec.get("module"), "label": rec.get("label"), "verdict": rec.get("verdict"),
        "category": rec.get("category"), "confirmed": rec.get("confirmed"), "reason": rec.get("reason"),
        "confidence": rec.get("confidence"), "trackId": rec.get("trackId"), "direction": rec.get("direction"),
        "decidedAfterSec": rec.get("decidedAfterSec"),
        "riders": "; ".join(f"{r.get('verdict')} votes={','.join(map(str, r.get('votes') or []))} helmet={r.get('helmetConf')} "
                            f"noHelmet={r.get('noHelmetConf')} headPx={r.get('headPx')} ({r.get('reason')})" for r in riders),
        "plate": "" if not isinstance(plate, dict) else ("visible" if plate.get("detected") else "not visible"),
        "box": json.dumps(rec.get("box")) if rec.get("box") is not None else "",
        "crossingPoint": json.dumps(rec.get("crossingPoint")) if rec.get("crossingPoint") is not None else "",
        "line": json.dumps(rec.get("line")) if rec.get("line") is not None else "",
        "frameSize": json.dumps(rec.get("frameSize")) if rec.get("frameSize") is not None else "",
        "width": rec.get("width"), "height": rec.get("height"),
        "annotatedFile": ann.get("file", ""), "originalFile": org.get("file", ""),
        "annotatedBytes": ann.get("bytes", ""), "originalBytes": org.get("bytes", ""),
        "annotatedSha256": ann.get("sha256", ""), "originalSha256": org.get("sha256", ""),
        "snapshotId": rec.get("id") or "", "status": entry.get("status"), "source": entry.get("source"),
        "sourceKey": entry.get("sourceKey"), "collectedAt": entry.get("collectedAt"),
    }


def event_basename(ts, label, track, direction, uid):
    name = f"{ts:%Y-%m-%d_%H-%M-%S}-{ts.microsecond // 1000:03d}_{slug(label)}"
    if track not in (None, ""):
        name += f"_T{slug(track)}"
    if direction:
        name += f"_{slug(direction)}"
    return f"{name}_{uid}"


def check_jpeg(path):
    with open(path, "rb") as f:
        if f.read(2) != b"\xff\xd8":
            raise OSError(f"{path.name} is not a JPEG file")


# ------------------------------------------------------------------------------------------------ the collector
class Collector:
    def __init__(self, args, ds, api, cams, snap_root):
        self.args, self.ds, self.api = args, ds, api
        self.cams = cams                                # [(slot, {"id", "name"}), ...]
        self.snap_root = snap_root                      # local snapshot folder or None (download through the API)
        self.modules = args.modules
        self.since = args.since_day
        self.copy_mode = "copy" if args.copy else "link"
        self.space_warned = False
        self.new_count = 0

    # -- one snapshot
    def collect(self, rec, slot, origin):
        key = rec.get("path") or f"id:{rec.get('id')}"
        if key in self.ds.done:
            return False
        ts = parse_ts(rec.get("timestamp")) or datetime.now()
        if self.since and ts.date() < self.since:
            return False
        uid = rec.get("id") or f"F{rec.get('_hex', '0000')}"
        base = event_basename(ts, rec.get("label") or rec.get("type") or "event", rec.get("trackId"), rec.get("direction"), uid)
        folder = self.ds.root / slot
        folder.mkdir(parents=True, exist_ok=True)
        files, hows = {}, set()
        for kind, field, url_kind in (("annotated", "path", "image"), ("original", "originalPath", "original")):
            rel = rec.get(field)
            if not rel:
                continue
            dst = folder / f"{base}_{kind}.jpg"
            try:
                files[kind] = self._fetch(rec, rel, url_kind, dst)
                hows.add(files[kind]["how"])
            except Gone:
                files[kind] = {"file": "", "missing": True}
        status = "ok" if any(f.get("file") for f in files.values()) else "missing"
        clean = {k: v for k, v in rec.items() if not k.startswith("_")}
        entry = {"sourceKey": key, "status": status, "camera": slot, "timestamp": f"{ts:%Y-%m-%d %H:%M:%S}.{ts.microsecond // 1000:03d}",
                 "source": origin, "collectedAt": datetime.now().isoformat(timespec="seconds"), "files": files, "record": clean}
        self.ds.append(entry)
        self.new_count += 1
        what = rec.get("label") or rec.get("type") or "event"
        extra = ", ".join(x for x in (f"T{rec['trackId']}" if rec.get("trackId") not in (None, "") else "", rec.get("direction") or "") if x)
        log.info("%s %-8s %s  %-18s%s -> %s", slot, rec.get("cameraId") or "", entry["timestamp"][:19], what,
                 f" ({extra})" if extra else "",
                 f"{sum(1 for f in files.values() if f.get('file'))} file(s), {'/'.join(sorted(hows))}" if status == "ok"
                 else "image no longer exists on the box (recorded as missing)")
        return True

    def _fetch(self, rec, rel, url_kind, dst):
        if self.snap_root is not None:
            src = self.snap_root / rel
            if src.is_file():
                how = self._place_local(src, dst)
                return {"file": dst.name, "bytes": dst.stat().st_size, "sha256": sha256_file(dst), "how": how}
        if not rec.get("id"):                              # found on disk only, and gone now
            raise Gone(rel)
        size = rec.get("sizeBytes") if url_kind == "image" else None
        self._ensure_space(size or 2_000_000)
        tmp = dst.with_name(dst.name + ".part")
        try:
            n, digest = self.api.download(f"/snapshots/{urllib.parse.quote(str(rec['id']), safe='')}/{url_kind}", tmp)
            check_jpeg(tmp)
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return {"file": dst.name, "bytes": n, "sha256": digest, "how": "download"}

    def _place_local(self, src, dst):
        tmp = dst.with_name(dst.name + ".part")
        tmp.unlink(missing_ok=True)
        if self.copy_mode == "link":
            try:
                os.link(src, tmp)                          # same file, no extra space; survives deletion of the original
                os.replace(tmp, dst)
                return "link"
            except OSError:
                tmp.unlink(missing_ok=True)                # other partition / not permitted: copy instead
        st = src.stat()
        self._ensure_space(st.st_size)
        try:
            shutil.copyfile(src, tmp)
            os.utime(tmp, (st.st_atime, st.st_mtime))
            if tmp.stat().st_size != st.st_size:
                raise OSError(f"copy of {src.name} is incomplete")
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return "copy"

    def _ensure_space(self, need_bytes):
        free = free_mb(self.ds.root)
        if free - need_bytes / 1e6 < self.args.min_free_mb:
            raise NoSpace(f"only {free:.0f} MB free on the partition of {self.ds.root} (reserve {self.args.min_free_mb} MB)")

    # -- sources
    def index_pass(self, limit):
        """Read the backend's snapshot list for every camera / module; collect what is new (oldest first).
        Returns True when a list came back completely new (more may be hidden beyond the limit)."""
        overflow = False
        for slot, cam in self.cams:
            for mod in self.modules:
                recs = self.api.get_json("/snapshots", {"cameraId": cam["id"], "module": mod, "limit": limit})
                if not isinstance(recs, list):
                    recs = recs.get("items") or [] if isinstance(recs, dict) else []
                fresh = [r for r in recs if (r.get("path") or f"id:{r.get('id')}") not in self.ds.done]
                if limit < FULL_LIMIT and recs and len(fresh) == len(recs):
                    overflow = True
                for r in reversed(fresh):                  # the list is newest first: collect in time order
                    if STOP.is_set():
                        return False
                    self.collect(r, slot, "index")
        return overflow

    def disk_pass(self, all_days=False):
        """Snapshots that are on disk but not (any more) in the backend's list. Box only."""
        if self.snap_root is None:
            return
        now = time.time()
        first = self.since or (date.min if all_days else (date.today() - timedelta(days=2)))
        for mod in self.modules:
            labels = {slug(lab): lab for lab in KNOWN_LABELS.get(mod, ())}
            prefixes = [(f"{slug(cam['id']).upper()}_{mod}_", slot, cam) for slot, cam in self.cams]
            for day_dir in self._day_dirs(self.snap_root / f"{mod}_detection", first):
                try:
                    entries = sorted(os.scandir(day_dir), key=lambda e: e.name)   # one listing per day for both cameras
                except OSError:
                    continue
                names = {e.name for e in entries}
                rel_dir = day_dir.relative_to(self.snap_root).as_posix()
                for e in entries:
                    if STOP.is_set():
                        return
                    name = e.name
                    if not name.endswith(".jpg") or name.endswith("_original.jpg"):
                        continue
                    hit = next(((pre, slot, cam) for pre, slot, cam in prefixes if name.startswith(pre)), None)
                    if hit is None:
                        continue
                    pre, slot, cam = hit
                    rel = f"{rel_dir}/{name}"
                    if rel in self.ds.done:
                        continue
                    try:
                        if now - e.stat().st_mtime < DISK_MIN_AGE:
                            continue                       # just written: the backend's record (with details) comes first
                    except OSError:
                        continue
                    m = FNAME_RX.match(name[len(pre):])
                    if not m:
                        continue
                    ts = datetime.strptime(m["d"] + m["t"], "%Y%m%d%H%M%S").replace(microsecond=int(m["ms"]) * 1000)
                    label = labels.get(m["label"], m["label"])
                    rec = {"path": rel, "timestamp": ts.isoformat(timespec="milliseconds"), "label": label,
                           "module": mod, "cameraId": cam["id"], "cameraName": cam.get("name"), "_hex": m["hex"],
                           "note": "found in the snapshot folder; the backend no longer lists it, so verdict details are not available"}
                    if label in ("Person IN", "Person OUT"):
                        rec["direction"] = label.split()[-1].lower()
                    orig = name[:-4] + "_original.jpg"
                    if orig in names:
                        rec["originalPath"] = f"{rel_dir}/{orig}"
                    self.collect(rec, slot, "disk")

    @staticmethod
    def _day_dirs(base, first):
        out = []
        if not base.is_dir():
            return out
        for y in sorted(p for p in base.iterdir() if p.is_dir() and p.name.isdigit()):
            for m in sorted(p for p in y.iterdir() if p.is_dir() and p.name.isdigit()):
                for d in sorted(p for p in m.iterdir() if p.is_dir() and p.name.isdigit()):
                    try:
                        if date(int(y.name), int(m.name), int(d.name)) >= first:
                            out.append(d)
                    except ValueError:
                        continue
        return out

    # -- main loop
    def run(self, once=False):
        last_version, last_boot, last_full, last_disk = None, None, 0.0, 0.0
        down_since, fails, disk_all_days = None, 0, True
        while not STOP.is_set():
            try:
                v = self._version()
                now = time.time()
                full = False
                if down_since is not None:
                    log.info("backend reachable again after %.0f s - checking for anything new", now - down_since)
                    down_since, fails, full = None, 0, True
                boot = v.rsplit("-", 1)[0]
                if boot != last_boot:                      # first pass, or the backend restarted
                    full, last_boot = True, boot
                if now - last_full > FULL_PASS_EVERY:
                    full = True
                if full or v != last_version:
                    if self.index_pass(FULL_LIMIT if full else INCREMENTAL_LIMIT):
                        self.index_pass(FULL_LIMIT)        # more new records than the quick look returned
                    last_version = v
                    if full:
                        last_full = now
                if self.snap_root is not None and (now - last_disk > DISK_SCAN_EVERY or once):
                    self.disk_pass(all_days=disk_all_days)
                    disk_all_days, last_disk = False, now
                self.space_warned = False
                if once:
                    return 0
                STOP.wait(self.args.poll)
            except BackendDown as e:
                fails += 1
                if down_since is None:
                    down_since = time.time()
                    log.warning("backend not reachable (%s) - retrying; snapshots taken meanwhile are collected when it is back", e)
                elif fails % 20 == 0:
                    log.warning("backend still not reachable after %.0f s (%s) - still retrying", time.time() - down_since, e)
                if once and fails >= 3:
                    log.error("backend not reachable at %s - giving up (once)", self.api.base)
                    return 2
                STOP.wait(BACKOFF[min(len(BACKOFF), fails) - 1])
            except NoSpace as e:
                if not self.space_warned:
                    log.warning("collection paused: %s - it continues by itself when space is freed", e)
                    self.space_warned = True
                if once:
                    return 3
                STOP.wait(60)
            except urllib.error.HTTPError as e:            # the backend answered, but refused (4xx): report, retry later
                log.error("backend refused a request: HTTP %s %s - retrying in 30 s", e.code, e.reason)
                if once:
                    return 4
                STOP.wait(30)
            except OSError as e:                           # local disk problem (permissions, I/O): report, retry later
                log.error("file error: %s - retrying in 30 s", e)
                if once:
                    return 4
                STOP.wait(30)
        return 0

    def _version(self):
        """Change token of the backend's event lists (older backends without it: check every poll)."""
        try:
            return str(self.api.get_json("/events/version").get("version"))
        except Gone:
            return f"noversion-{time.time()}"


# ------------------------------------------------------------------------------------------------ cameras
def gate_regex(gate):
    return re.compile(rf"\bgate[\s_\-]*0*{re.escape(str(gate))}\b", re.I)


def wait_for_cameras(api, patient):
    fails = 0
    while True:
        try:
            return api.cameras()
        except BackendDown as e:
            fails += 1
            if not patient or STOP.is_set():
                raise SystemExit(f"backend not reachable at {api.base} ({e}). Is it running?  ./aivision.sh status")
            if fails == 1:
                log.warning("backend not reachable (%s) - waiting for it to read the camera list", e)
            STOP.wait(BACKOFF[min(len(BACKOFF), fails) - 1])


def resolve_cameras(args, ds, api, patient):
    saved = ds.cameras() or {}
    saved_ids = [(saved.get(s) or {}).get("id") for s in ("Camera_1", "Camera_2")]
    if args.camera1 or args.camera2:
        if not (args.camera1 and args.camera2):
            raise SystemExit("give both --camera1 and --camera2")
        wanted = [args.camera1, args.camera2]
        try:
            cams = api.cameras()
        except BackendDown:
            cams = None                                    # backend down: trust the ids given
        by_id = {c.get("id"): c for c in cams or []}
        if cams is not None:
            unknown = [c for c in wanted if c not in by_id]
            if unknown:
                raise SystemExit(f"unknown camera id(s) {', '.join(unknown)}. Cameras on the backend:\n" + camera_table(cams, args.gate))
        chosen = [by_id.get(c) or {"id": c, "name": (saved.get(f"Camera_{i + 1}") or {}).get("name")} for i, c in enumerate(wanted)]
    elif all(saved_ids):
        chosen = [saved["Camera_1"], saved["Camera_2"]]
    else:
        cams = wait_for_cameras(api, patient)
        rx = gate_regex(args.gate)
        hits = sorted([c for c in cams if rx.search(str(c.get("name") or "")) or rx.search(str(c.get("id") or ""))],
                      key=lambda c: str(c.get("id")))
        if len(hits) != 2:
            raise SystemExit(f"found {len(hits)} camera(s) named like 'Gate {args.gate}', need exactly 2. Choose them with "
                             f"--camera1 ID --camera2 ID. Cameras on the backend:\n" + camera_table(cams, args.gate))
        chosen = hits
    ids = [c["id"] for c in chosen]
    if all(saved_ids) and saved_ids != ids and not args.remap:
        raise SystemExit(f"{ds.root} already holds Camera_1 = {saved_ids[0]} and Camera_2 = {saved_ids[1]}. Use another --out / "
                         f"--folder for different cameras, or add --remap if this is really what you want.")
    mapping = {"Camera_1": {"id": chosen[0]["id"], "name": chosen[0].get("name")},
               "Camera_2": {"id": chosen[1]["id"], "name": chosen[1].get("name")},
               "gate": str(args.gate), "modules": list(args.modules),
               "createdAt": saved.get("createdAt") or datetime.now().isoformat(timespec="seconds")}
    if {k: v for k, v in mapping.items() if k != "createdAt"} != {k: saved.get(k) for k in mapping if k != "createdAt"}:
        ds.save_cameras(mapping)
    return [("Camera_1", mapping["Camera_1"]), ("Camera_2", mapping["Camera_2"])]


def camera_table(cams, gate):
    rx = gate_regex(gate)
    lines = []
    for c in sorted(cams, key=lambda c: str(c.get("id"))):
        hit = rx.search(str(c.get("name") or "")) or rx.search(str(c.get("id") or ""))
        mods = ",".join(c.get("runningModules") or []) or "-"
        lines.append(f"  {'*' if hit else ' '} {str(c.get('id')):<12} {str(c.get('name') or ''):<30} modules running: {mods}")
    return "\n".join(lines) or "  (no cameras)"


# ------------------------------------------------------------------------------------------------ commands
def dataset_dir(args):
    if args.out:
        parent = Path(args.out).expanduser()
    else:
        root = find_snapshot_root(args.snapshot_dir, args.modules) if not args.no_local else None
        parent = root.parent if root else Path.cwd()       # on the box: next to the snapshots (/userdata), not on /
    return (parent / (args.folder or f"gate_{args.gate}_Line_Crossing")).resolve()


def cmd_run(args, once=False):
    ds = Dataset(dataset_dir(args)).open(write=True)
    api = Api(args.api)
    cams = resolve_cameras(args, ds, api, patient=not once)
    snap_root = None if args.no_local else find_snapshot_root(args.snapshot_dir, args.modules)
    try:
        os.nice(10)                                       # detection always comes first
    except (AttributeError, OSError):
        pass
    log.info("dataset folder: %s  (%d snapshot(s) collected before)", ds.root, ds.count_rows)
    for slot, cam in cams:
        log.info("%s = %s %s", slot, cam["id"], f"({cam.get('name')})" if cam.get("name") else "")
    log.info("modules: %s | pictures: %s | backend: %s", ", ".join(args.modules),
             f"from {snap_root} ({'hard links' if not args.copy else 'copies'}, original bytes)" if snap_root else
             "downloaded through the API (original bytes)", api.base)
    if free_mb(ds.root) < args.min_free_mb + 500:
        log.warning("only %.0f MB free on the partition of %s", free_mb(ds.root), ds.root)
    rc = Collector(args, ds, api, cams, snap_root).run(once=once)
    log.info("stopped - %d snapshot(s) in %s", ds.count_rows, ds.root)
    return rc


def cmd_cameras(args):
    api = Api(args.api)
    cams = wait_for_cameras(api, patient=False)
    print(f"cameras on {api.base}   (* = name matches 'Gate {args.gate}')")
    print(camera_table(cams, args.gate))
    return 0


def cmd_status(args):
    ds = Dataset(dataset_dir(args))
    if not ds.root.is_dir():
        print(f"no dataset folder yet at {ds.root} - start the collector with: run")
        return 0
    ds.open()
    rows = ds.rows()
    mapping = ds.cameras() or {}
    print(f"dataset: {ds.root}")
    if not rows:
        print("  nothing collected yet")
    linked = total = 0
    for slot in ("Camera_1", "Camera_2"):
        cam = mapping.get(slot) or {}
        mine = [r for r in rows if r.get("camera") == slot]
        labels = {}
        for r in mine:
            lab = (r.get("record") or {}).get("label") or "?"
            labels[lab] = labels.get(lab, 0) + 1
        missing = sum(1 for r in mine if r.get("status") != "ok")
        print(f"  {slot} = {cam.get('id', '?')} {cam.get('name') or ''}: {len(mine)} crossing(s)"
              + (f", first {mine[0]['timestamp'][:19]}, last {mine[-1]['timestamp'][:19]}" if mine else "")
              + (f", {missing} without image" if missing else ""))
        if labels:
            print("      " + ", ".join(f"{k} {v}" for k, v in sorted(labels.items(), key=lambda kv: -kv[1])))
        folder = ds.root / slot
        if folder.is_dir():
            for p in folder.iterdir():
                if p.suffix == ".jpg":
                    st = p.stat()
                    total += st.st_size
                    if st.st_nlink > 1:
                        linked += st.st_size
    print(f"  pictures: {human_mb(total)}" + (f" ({human_mb(linked)} of it shared with the backend's snapshot files - hard links, "
                                             f"no extra space)" if linked else ""))
    print(f"  free on this partition: {human_mb(free_mb(ds.root) * 1e6)}")
    try:
        Api(args.api, timeout=3).get_json("/events/version")
        print(f"  backend {args.api}: reachable")
    except (BackendDown, urllib.error.HTTPError, Gone) as e:
        print(f"  backend {args.api}: NOT reachable ({e})")
    return 0


def cmd_zip(args):
    ds = Dataset(dataset_dir(args))
    if not ds.root.is_dir():
        print(f"no dataset folder at {ds.root}")
        return 1
    ds.open()
    rows = [r for r in ds.rows() if r.get("status") == "ok"]
    since, until = args.since_day, parse_day(args.until, "--until")
    zipped = ds.zipped() if args.new else set()
    sel = []
    for r in rows:
        day = parse_day((r.get("timestamp") or "")[:10], "timestamp")
        if (since and day < since) or (until and day > until):
            continue
        if args.camera and r.get("camera") != f"Camera_{args.camera}":
            continue
        if r["sourceKey"] in zipped:
            continue
        files = []
        for kind in (("annotated", "original") if args.files == "both" else (args.files,)):
            f = (r.get("files") or {}).get(kind) or {}
            p = ds.root / r["camera"] / f["file"] if f.get("file") else None
            if p and p.is_file():
                files.append(p)
        if files:
            sel.append((r, files))
    if not sel:
        print("nothing to pack" + (" (everything was packed before; leave out --new for a full ZIP)" if args.new else ""))
        return 0
    sel.sort(key=lambda rf: rf[0].get("timestamp") or "")
    parts, cur, cur_size = [], [], 0
    limit = args.max_mb * 1e6 if args.max_mb else None
    for r, files in sel:
        size = sum(p.stat().st_size for p in files)
        if limit and cur and cur_size + size > limit:
            parts.append(cur)
            cur, cur_size = [], 0
        cur.append((r, files))
        cur_size += size
    parts.append(cur)
    need = sum(p.stat().st_size for _r, files in sel for p in files)
    out_dir = Path(args.zip_dir).expanduser().resolve() if args.zip_dir else ds.root.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    if free_mb(out_dir) * 1e6 < need + 50e6:
        print(f"not enough space in {out_dir}: {free_mb(out_dir):.0f} MB free, {need / 1e6:.0f} MB to pack. "
              f"Use --zip-dir <bigger partition>, --since / --until, or --files original.")
        return 1
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    readme = zip_readme(ds, sel, args)
    written = []
    for i, part in enumerate(parts, 1):
        name = f"{ds.root.name}_{stamp}" + (f"_part{i}of{len(parts)}" if len(parts) > 1 else "") + ".zip"
        final, tmp = out_dir / name, out_dir / (name + ".part")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
                for r, files in part:
                    for p in files:                       # JPEG stored as is: the exact original bytes
                        z.write(p, f"{ds.root.name}/{r['camera']}/{p.name}", compress_type=zipfile.ZIP_STORED)
                buf = io.StringIO()
                w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
                w.writeheader()
                w.writerows(csv_row(r) for r, _f in part)
                z.writestr(f"{ds.root.name}/metadata.csv", buf.getvalue())
                z.writestr(f"{ds.root.name}/metadata.jsonl", "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n"
                                                                     for r, _f in part))
                z.writestr(f"{ds.root.name}/cameras.json", json.dumps(ds.cameras() or {}, indent=1, ensure_ascii=False))
                z.writestr(f"{ds.root.name}/README.txt", readme + (f"\nThis is part {i} of {len(parts)}.\n" if len(parts) > 1 else ""))
            with zipfile.ZipFile(tmp) as z:               # read back the directory: a broken ZIP is never handed out
                if len(z.namelist()) != sum(len(f) for _r, f in part) + 4:
                    raise OSError("ZIP check failed")
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)                   # never leave a half-written ZIP filling the disk
            raise
        written.append(final)
    if args.new:
        ds.mark_zipped(r["sourceKey"] for r, _f in sel)
    n_files = sum(len(f) for _r, f in sel)
    print(f"{len(sel)} crossing(s), {n_files} picture(s), {need / 1e6:.1f} MB of JPEG")
    for p in written:
        print(f"written {p} ({human_mb(p.stat().st_size)})")
    print(f"copy to the PC (run on the PC):  scp linaro@<box>:{written[0].parent}/{ds.root.name}_{stamp}*.zip .")
    return 0


def zip_readme(ds, sel, args):
    mapping = ds.cameras() or {}
    first, last = sel[0][0]["timestamp"][:19], sel[-1][0]["timestamp"][:19]
    cams = "\n".join(f"  {s} = {(mapping.get(s) or {}).get('id')} {(mapping.get(s) or {}).get('name') or ''}" for s in ("Camera_1", "Camera_2"))
    return (f"Line Crossing snapshots - Gate {mapping.get('gate', args.gate)}\n"
            f"Collected by backend/tools/line_crossing_collector.py; packed {datetime.now():%Y-%m-%d %H:%M}.\n\n"
            f"{len(sel)} crossing(s) from {first} to {last}\n{cams}\n\n"
            "Files per crossing (same name, two endings):\n"
            "  ..._annotated.jpg  the picture as the backend saved it (boxes, line, verdict drawn in)\n"
            "  ..._original.jpg   the clean camera frame of the same moment (use this one for labelling / training)\n"
            "Both are the backend's own JPEG files, byte for byte (no re-encoding, original resolution);\n"
            "metadata.csv has their SHA-256.\n\n"
            "Name: <date>_<time>_<label>_T<track>_<direction>_<snapshot id>_<annotated|original>.jpg\n"
            "metadata.csv: one row per crossing - verdict, reason, per-rider votes / confidences / head size,\n"
            "  crossing box and point, line, frame size, files. metadata.jsonl: the complete backend record.\n"
            "Rows with source=disk were found in the snapshot folder after the backend had dropped them from its\n"
            "list; for those only time, camera and label are known.\n")


def cmd_service(args):
    py = sys.executable or "/usr/bin/python3"
    ds = Dataset(dataset_dir(args))
    saved = ds.cameras() or {}
    c1 = args.camera1 or (saved.get("Camera_1") or {}).get("id")
    c2 = args.camera2 or (saved.get("Camera_2") or {}).get("id")
    cmd = [py, str(Path(__file__).resolve()), "run", "--api", args.api, "--gate", str(args.gate), "--out", str(ds.root.parent),
           "--folder", ds.root.name, "--modules", ",".join(args.modules)]
    if c1 and c2:
        cmd += ["--camera1", c1, "--camera2", c2]
    if args.copy:
        cmd.append("--copy")
    if args.no_local:
        cmd.append("--no-local")
    print(f"""[Unit]
Description=PYROTECH VISION - Gate {args.gate} line-crossing snapshot collector (dataset)
After=network-online.target pyrotech-vision-backend.service
Wants=network-online.target

[Service]
Type=simple
User={getpass.getuser()}
WorkingDirectory={REPO}
ExecStart={' '.join(_q(c) for c in cmd)}
Restart=always
RestartSec=15
Nice=15
IOSchedulingClass=idle
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target""")
    return 0


def _q(s):
    return s if re.fullmatch(r"[A-Za-z0-9_./:,=@+-]+", s) else "'" + s.replace("'", "'\\''") + "'"


# ------------------------------------------------------------------------------------------------ entry point
def build_parser():
    p = argparse.ArgumentParser(description="Collect the Line Crossing snapshots of the two Gate 2 cameras into one dataset folder.",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 2)[2])
    p.add_argument("command", nargs="?", default="run", choices=["run", "once", "status", "zip", "cameras", "service"],
                   help="run = collect continuously (default), once = one pass then exit, status, zip, cameras, service")
    p.add_argument("--api", default=os.environ.get("AIV_API_URL", DEFAULT_API),
                   help=f"backend API address (default {DEFAULT_API}; from a PC: http://<box>:5173/api)")
    p.add_argument("--gate", default="2", help="gate number used to find the cameras by name and for the folder name (default 2)")
    p.add_argument("--camera1", help="camera id for Camera_1 (default: the two cameras named like 'Gate 2', sorted by id)")
    p.add_argument("--camera2", help="camera id for Camera_2")
    p.add_argument("--remap", action="store_true", help="allow changing the cameras of an existing dataset folder")
    p.add_argument("--modules", default=",".join(LINE_MODULES),
                   help="line-crossing modules to collect: twhelmet (two-wheeler helmet), pcross (person line crossing)")
    p.add_argument("--out", help="folder in which gate_2_Line_Crossing is created (default: next to the snapshot folder, "
                                 "e.g. /userdata/pyrotech-vision; else the current folder)")
    p.add_argument("--folder", help="dataset folder name (default gate_<gate>_Line_Crossing)")
    p.add_argument("--snapshot-dir", help="the backend's snapshot folder (found automatically)")
    p.add_argument("--no-local", action="store_true", help="always download through the API, even on the box")
    p.add_argument("--copy", action="store_true", help="real copies instead of hard links")
    p.add_argument("--since", help="only snapshots from this day on (YYYY-MM-DD); for zip: the first day to pack")
    p.add_argument("--poll", type=float, default=5.0, help="seconds between checks for new snapshots (default 5)")
    p.add_argument("--min-free-mb", type=float, default=1024, help="pause copying below this much free space (default 1024)")
    z = p.add_argument_group("zip")
    z.add_argument("--until", help="last day to pack (YYYY-MM-DD)")
    z.add_argument("--new", action="store_true", help="only crossings not packed into an earlier ZIP")
    z.add_argument("--camera", choices=["1", "2"], help="only Camera_1 or Camera_2")
    z.add_argument("--files", choices=["both", "original", "annotated"], default="both", help="which pictures to pack (default both)")
    z.add_argument("--max-mb", type=float, help="split into parts of at most this size (e.g. 200 for sharing)")
    z.add_argument("--zip-dir", help="where to write the ZIP (default: next to the dataset folder)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    args.modules = [m.strip() for m in args.modules.split(",") if m.strip()]
    bad = [m for m in args.modules if m not in LINE_MODULES]
    if bad or not args.modules:
        raise SystemExit(f"--modules: choose from {', '.join(LINE_MODULES)}")
    args.since_day = parse_day(args.since, "--since")

    def _stop(signum, frame):
        STOP.set()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, _stop)
        except (ValueError, OSError):
            pass
    cmd = args.command
    if cmd in ("run", "once"):
        return cmd_run(args, once=cmd == "once")
    return {"status": cmd_status, "zip": cmd_zip, "cameras": cmd_cameras, "service": cmd_service}[cmd](args)


if __name__ == "__main__":
    sys.exit(main())
