"""Connection-stability tests (no camera needed).

    python -m unittest backend.tests.test_connection -v      (from the repository root)

Covers the root causes of the "backend keeps disconnecting" reports:
  * the reader retried a lost stream twice a second for ever and had no connection state
  * a camera open ran with the session-manager lock held, so one dead camera stalled every request
  * concurrent requests for the same camera each started their own connection attempt
  * a re-rendering UI could start a new 20 s open every few seconds for a camera that is down
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))
_tmp = tempfile.mkdtemp(prefix="aiv-conn-test-")
# always a throw-away folder: ManagerOpenTests empties the camera registry, so these tests must never see the
# real data folder (an exported AIV_DATA_DIR would otherwise win over a setdefault)
os.environ["AIV_DATA_DIR"] = _tmp
os.environ["AIV_SNAPSHOT_DIR"] = os.path.join(_tmp, "snapshots")

import backend  # noqa: E402,F401
from backend import config  # noqa: E402
from backend.detection.frame_reader import LatestFrameReader  # noqa: E402
from backend.services import sessions as S  # noqa: E402
from backend.services.cameras import CameraRegistry  # noqa: E402
from backend.services.events import EventStore  # noqa: E402

config.setup_logging()


class BackoffTests(unittest.TestCase):
    def test_backoff_schedule(self):
        self.assertEqual([LatestFrameReader.backoff_seconds(n) for n in (0, 1, 2, 3, 4, 5, 6, 50)],
                         [2.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0, 10.0])

    def test_unreachable_source_reports_state_and_releases_promptly(self):
        # a closed port: the open fails at once, the reader goes to "reconnecting" with the first retry in 2 s
        r = LatestFrameReader("rtsp://127.0.0.1:1/none", open_timeout_sec=2.0, tag="rd:test")
        try:
            self.assertFalse(r.ok)
            self.assertEqual(r.state, "reconnecting")
            c = r.connection()
            self.assertEqual(c["state"], "reconnecting")
            self.assertEqual(c["consecutiveFailures"], 1)
            self.assertIsNotNone(c["nextRetryInSec"])
            self.assertLessEqual(c["nextRetryInSec"], 2.0)
            t0 = time.time()
        finally:
            r.release()
        # release() interrupts the back-off wait: the thread must not linger for the whole 2 s
        r.thread.join(timeout=3)
        self.assertFalse(r.thread.is_alive())
        self.assertLess(time.time() - t0, 1.5)
        self.assertEqual(r.state, "stopped")

    def test_failed_after_five_consecutive_failures(self):
        r = LatestFrameReader.__new__(LatestFrameReader)
        r.stopped, r.ok, r.cap = False, False, None
        r.consecutive_failures, r.reconnect_attempts = LatestFrameReader.FAILED_AFTER, 7
        r.next_retry_at, r.state_since, r.last_error, r.last_reopen_error = time.time() + 30, time.time(), None, None
        self.assertEqual(r.state, "failed")
        self.assertEqual(r.connection()["state"], "failed")
        r.consecutive_failures = LatestFrameReader.FAILED_AFTER - 1
        self.assertEqual(r.state, "reconnecting")


class FakeSession:
    """Stands in for CameraSession: open() takes `delay` seconds or fails, and records whether the
    manager lock was held while it ran (it must not be)."""
    delay = 0.0
    fail = None
    opens = []
    lock_held = []

    def __init__(self, mgr, cam):
        self.mgr, self.cam, self.camera_id = mgr, cam, cam["id"]
        self.state = "connecting"
        self.modules, self.viewers, self.main_viewers, self.idle_since = {}, 0, 0, None
        self.reader = None
        self.thread = self.enc_thread = None

    def open(self, timeout):
        FakeSession.opens.append((self.camera_id, time.time()))
        FakeSession.lock_held.append(self.mgr.lock._is_owned())
        if FakeSession.delay:
            time.sleep(FakeSession.delay)
        if FakeSession.fail:
            self.state = "error"
            raise S.SessionError("CAMERA_UNAVAILABLE", f"{self.camera_id}: {FakeSession.fail}", 502)
        self.state = "connected"

    def in_use(self):
        return bool(self.modules) or self.viewers > 0 or self.main_viewers > 0

    def close(self):
        self.state = "stopped"


class ManagerOpenTests(unittest.TestCase):
    def setUp(self):
        self.old_cls = S.CameraSession
        S.CameraSession = FakeSession
        FakeSession.delay, FakeSession.fail, FakeSession.opens, FakeSession.lock_held = 0.0, None, [], []
        if not Path(config.DATA_DIR).resolve().is_relative_to(Path(_tmp).resolve()):   # never empty a real registry
            self.fail(f"refusing to run: data folder {config.DATA_DIR} is not the test's temporary folder")
        self.reg = CameraRegistry()
        for c in list(self.reg.list()):
            self.reg.delete(c["id"])
        for cid in ("C1", "C2"):
            self.reg.save({"id": cid, "name": cid, "type": "rtsp", "sourceUrl": f"rtsp://127.0.0.1:1/{cid}", "enabled": True})
        self.mgr = S.SessionManager(self.reg, EventStore())

    def tearDown(self):
        S.CameraSession = self.old_cls
        for s in list(self.mgr.sessions.values()):
            s.close()

    def test_open_runs_without_the_manager_lock(self):
        self.mgr.add_viewer("C1")
        self.assertEqual(len(FakeSession.opens), 1)
        self.assertEqual(FakeSession.lock_held, [False])

    def test_one_open_per_camera_for_concurrent_requests(self):
        FakeSession.delay = 0.8
        results, errors = [], []

        def viewer():
            try:
                results.append(self.mgr.add_viewer("C1"))
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=viewer) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(len(FakeSession.opens), 1, "every concurrent request must share the single open")
        self.assertEqual(len(results), 5)
        self.assertTrue(all(r is results[0] for r in results))
        self.assertEqual(results[0].viewers, 5)

    def test_a_slow_camera_does_not_block_another_camera(self):
        FakeSession.delay = 1.5
        t = threading.Thread(target=lambda: self.mgr.add_viewer("C1"))
        t.start()
        time.sleep(0.2)                       # C1's open is in progress now
        FakeSession.delay = 0.0
        t0 = time.time()
        self.mgr.add_viewer("C2")
        self.assertLess(time.time() - t0, 0.5, "C2 waited for C1's open (the lock was held during the open)")
        t.join(timeout=5)
        self.assertEqual([o[0] for o in FakeSession.opens], ["C1", "C2"])

    def test_failed_open_is_backed_off_for_viewers_but_not_for_start(self):
        FakeSession.fail = "connection refused"
        with self.assertRaises(S.SessionError) as cm:
            self.mgr.add_viewer("C1")
        self.assertEqual(cm.exception.code, "CAMERA_UNAVAILABLE")
        self.assertEqual(len(FakeSession.opens), 1)
        info = self.mgr.connection_info("C1")
        self.assertEqual(info["state"], "reconnecting")
        self.assertEqual(info["consecutiveFailures"], 1)
        self.assertGreater(info["nextRetryInSec"], 0)
        # a viewer inside the back-off window is refused at once, without another 20 s connection attempt
        with self.assertRaises(S.SessionError) as cm:
            self.mgr.add_viewer("C1")
        self.assertEqual(cm.exception.code, "CAMERA_RECONNECTING")
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(len(FakeSession.opens), 1)
        # a forced open (user Start / autostart) always attempts
        with self.assertRaises(S.SessionError):
            self.mgr._get_or_open("C1", force=True)
        self.assertEqual(len(FakeSession.opens), 2)
        self.assertEqual(self.mgr.connection_info("C1")["consecutiveFailures"], 2)
        # after the back-off window a viewer attempts again, and a success clears the record
        self.mgr.conn["C1"]["nextRetryAt"] = time.time() - 1
        FakeSession.fail = None
        s = self.mgr.add_viewer("C1")
        self.assertEqual(s.state, "connected")
        self.assertEqual(self.mgr.conn["C1"]["failures"], 0)
        self.assertEqual(self.mgr.connection_info("C1")["session"], "connected")

    def test_waiters_get_the_error_of_the_shared_open(self):
        FakeSession.delay, FakeSession.fail = 0.5, "no route to host"
        errors = []

        def viewer():
            try:
                self.mgr.add_viewer("C1")
            except S.SessionError as e:
                errors.append(e.code)
        ts = [threading.Thread(target=viewer) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=5)
        self.assertEqual(len(FakeSession.opens), 1)
        self.assertEqual(errors, ["CAMERA_UNAVAILABLE"] * 3)
        self.assertNotIn("C1", self.mgr.opening)
        self.assertNotIn("C1", self.mgr.sessions)

    def test_runtime_status_for_the_new_states(self):
        s = FakeSession(self.mgr, {"id": "C1"})
        self.mgr.sessions["C1"] = s
        for st, want in (("connected", "online"), ("processing", "online"), ("disconnected", "offline"),
                         ("reconnecting", "offline"), ("failed", "offline"), ("error", "error"), ("connecting", None)):
            s.state = st
            self.assertEqual(self.mgr.camera_runtime_status("C1"), want, st)


if __name__ == "__main__":
    unittest.main()
