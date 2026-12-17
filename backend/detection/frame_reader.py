"""LatestFrameReader from the original human_detect_yolo-2.py.

Keeps only the newest frame so live RTSP never lags behind real time (frames the
detector is too slow to reach are dropped - documented trade-off of the original).

Additions for the API (behaviour of the read/reconnect loop is unchanged):
  * open timeout, so a dead camera does not block startup forever
  * counters (frames read, disconnections) and last-frame timestamp for status/metrics
  * a sequence number so consumers can tell a new frame from the same one
  * the capture time of the newest frame (snapshots / events carry the time the frame was received)
  * the stream's own frame rate and resolution (reported next to the measured rate)
  * optional FIFO queue (enable_queue): every decoded frame is queued for the detection loop instead of
    only the newest one. The queue is bounded (frames and memory); when it is full the OLDEST queued
    frame is discarded and counted (queue_dropped) - an explicit, measured overload policy.
  * gaps in the stream's own timestamps (frames the camera / network never delivered) are counted
    separately (camera_gaps), so application-side and camera-side frame loss can be told apart.
  * ONE reconnect process per reader with back-off (2, 4, 8, 10, 10 s between attempts instead of a fixed
    0.5-2 s), an explicit connection state (connected / reconnecting / failed, see state and connection()),
    an interruptible wait so release() returns promptly, and no capture left open when release() races a
    reopen. The reader thread survives unexpected exceptions (logged, treated as a lost stream), so a camera
    can never end up in a state where nothing retries it any more.
"""
import logging
import threading
import time
from collections import deque

import cv2

from backend.runtime import name_thread

log = logging.getLogger("aivision.reader")


class LatestFrameReader:
    def __init__(self, source, open_timeout_sec=10.0, tag=None, preflight=None):
        self.source = source
        self.tag = tag               # OS thread name of the reader (perf monitor), e.g. "rd:CAM-01"
        # optional cheap check run before every REOPEN attempt: returns (code, message, ...) with code None
        # when the camera delivers data. A camera that is down is then counted as a failed attempt without
        # an OpenCV open (which is serialised process-wide and costs the full open timeout). The initial
        # open is done by the caller after its own pre-check.
        self.preflight = preflight
        self.read_cpu_ms = None      # CPU time of this reader thread per frame (demux + conversion; EMA)
        self.open_timeout_ms = int(open_timeout_sec * 1000)
        self.lock = threading.Lock()
        self.latest_frame = None
        self.ok = False
        self.stopped = False
        self.seq = 0
        self.frames_read = 0
        self.disconnects = 0
        self.last_frame_time = 0.0
        self.latest_time = 0.0       # capture time of latest_frame
        self.nominal_fps = None      # frame rate announced by the stream (may be absent/wrong)
        self.width = self.height = None
        self.opened_once = False
        self.queue = None            # deque of (seq, frame, capture time) when enable_queue() was called
        self.queue_cap = 0
        self.queue_dropped = 0       # frames discarded because the queue was full (application-side loss)
        self.queue_peak = 0
        self.queue_stale = 0         # frames discarded because they exceeded the latency budget (next_frame max_age)
        self.qcond = threading.Condition(self.lock)
        self.camera_gaps = 0         # frames missing in the stream's timestamps (camera / network side)
        self._last_pts = None
        # why the stream was lost / how reconnects went (logged, and reported in the session metrics)
        self.last_error = None       # why the last read failed
        self.last_reopen_error = None   # last failed reopen (cleared when the stream is open again)
        self.frames_since_open = 0
        self.opened_at = None
        self.reconnect_attempts = 0
        # Connection state of this reader (one reconnect process per reader, with back-off):
        #   connected     frames are being decoded
        #   reconnecting  the stream was lost (or never opened) and the next attempt is scheduled
        #   failed        FAILED_AFTER consecutive attempts failed - still retrying at the slowest pace
        self.consecutive_failures = 0
        self.next_retry_at = None    # time.time() of the next reopen attempt while reconnecting / failed
        self.state_since = time.time()
        self.cap = self._open()
        if not self.cap.isOpened():
            self.consecutive_failures = 1
            self.next_retry_at = time.time() + self.backoff_seconds(1)
        self.thread = threading.Thread(target=self._update, name=tag or "frame-reader", daemon=True)
        self.thread.start()

    # Back-off between reopen attempts: 2, 4, 8, 10, 10 ... s (the first retry is quick, a long outage is
    # polled at a pace a camera and its switch can live with instead of twice a second, and a camera that
    # comes back is picked up within ~10 s at the slowest pace).
    BACKOFF = (2.0, 4.0, 8.0, 10.0, 10.0)
    FAILED_AFTER = 5                 # consecutive failed attempts before the state is reported as "failed"

    @classmethod
    def backoff_seconds(cls, consecutive_failures):
        return cls.BACKOFF[min(len(cls.BACKOFF), max(1, int(consecutive_failures))) - 1]

    @property
    def state(self):
        if self.stopped:
            return "stopped"
        if self.ok and self.cap is not None and self.cap.isOpened():
            return "connected"
        return "failed" if self.consecutive_failures >= self.FAILED_AFTER else "reconnecting"

    def connection(self):
        """Snapshot of the reconnect process for status / metrics (never estimated)."""
        now = time.time()
        return {"state": self.state, "attempts": self.reconnect_attempts, "consecutiveFailures": self.consecutive_failures,
                "nextRetryInSec": (round(max(0.0, self.next_retry_at - now), 1) if self.next_retry_at and not self.ok else None),
                "sinceSec": round(now - self.state_since, 1), "lastError": self.last_error, "lastReopenError": self.last_reopen_error}

    def _sleep(self, seconds):
        """Interruptible wait: returns early when release() is called."""
        end = time.time() + seconds
        while not self.stopped and time.time() < end:
            time.sleep(min(0.1, max(0.0, end - time.time())))

    def _reopen(self):
        """One reopen attempt with back-off bookkeeping. Returns True when the stream is open again."""
        t_o = time.time()
        self.reconnect_attempts += 1
        if self.preflight is not None:
            try:
                res = self.preflight()
            except Exception as e:  # noqa: BLE001 - a probe error never blocks the real open
                log.debug("[%s] preflight error: %s", self.tag or "reader", e)
                res = None
            if res and res[0]:
                if self.stopped:
                    return False
                self._attempt_failed(t_o, res[1])
                return False
        cap = self._open()
        if self.stopped:                     # release() happened while opening: never leave a stream behind
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass
            return False
        self.cap = cap
        if cap.isOpened():
            log.info("[%s] stream reopened in %.1f s (attempt %d)", self.tag or "reader", time.time() - t_o, self.reconnect_attempts)
            # counters are reset by the first FRAME, not by the handshake: a camera that accepts the RTSP
            # session but never sends video would otherwise look like a fresh failure every time
            self.last_reopen_error, self.next_retry_at = None, None
            return True
        self._attempt_failed(t_o)
        return False

    def _attempt_failed(self, t_o, why=None):
        self.consecutive_failures += 1
        wait = self.backoff_seconds(self.consecutive_failures)
        self.next_retry_at = time.time() + wait
        self.last_reopen_error = "reopen failed (attempt %d, %.1f s%s) - next try in %.0f s" % (
            self.reconnect_attempts, time.time() - t_o, (": " + why) if why else "", wait)
        if self.consecutive_failures in (1, 2, 3, self.FAILED_AFTER) or self.consecutive_failures % 10 == 0:   # no log flood
            log.warning("[%s] %s", self.tag or "reader", self.last_reopen_error)
        if self.consecutive_failures == self.FAILED_AFTER:
            self.state_since = time.time()

    def _open(self):
        if isinstance(self.source, int):
            cap = cv2.VideoCapture(self.source)
        else:
            params = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, self.open_timeout_ms, cv2.CAP_PROP_READ_TIMEOUT_MSEC, self.open_timeout_ms]
            try:
                cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG, params)
            except Exception:  # older OpenCV without the params overload
                cap = cv2.VideoCapture(self.source)
        if isinstance(self.source, str) and self.source.lower().startswith(("rtsp://", "rtsps://", "http://", "https://")):
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if cap.isOpened():
            self.opened_once = True
            self.opened_at = time.time()
            self.frames_since_open = 0
            try:
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
                self.nominal_fps = round(fps, 2) if 0 < fps < 241 else None
                self.width, self.height = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or None, int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or None
            except Exception:
                pass
        return cap

    def _update(self):
        if self.tag:
            name_thread(self.tag)
        while not self.stopped:
            try:
                self._step()
            except Exception:  # noqa: BLE001 - a reader thread must never die silently: that camera would never reconnect
                log.exception("[%s] reader error - treating it as a lost stream", self.tag or "reader")
                try:
                    self.cap.release()
                except Exception:  # noqa: BLE001
                    pass
                with self.lock:
                    self.ok = False
                self.consecutive_failures += 1
                self.next_retry_at = time.time() + self.backoff_seconds(self.consecutive_failures)
                self._sleep(self.backoff_seconds(self.consecutive_failures))

    def _step(self):
        """One iteration of the reader: a reopen attempt when the stream is down, else one frame."""
        if not self.cap.isOpened():
            # wait for the scheduled attempt (back-off), then try once; release() interrupts the wait
            if self.next_retry_at is None:
                self.next_retry_at = time.time() + self.backoff_seconds(max(1, self.consecutive_failures))
            self._sleep(max(0.0, self.next_retry_at - time.time()))
            if not self.stopped:
                self._reopen()
            return
        c0 = time.thread_time()
        ok, frame = self.cap.read()
        if ok:
            c = (time.thread_time() - c0) * 1000.0
            self.read_cpu_ms = c if self.read_cpu_ms is None else 0.9 * self.read_cpu_ms + 0.1 * c
        pts = None
        if ok:
            try:
                pts = float(self.cap.get(cv2.CAP_PROP_POS_MSEC))
            except Exception:
                pts = None
        with self.lock:
            was_ok = self.ok
            self.ok = ok
            if ok:
                if not was_ok and (self.reconnect_attempts or self.consecutive_failures):   # stream is back: the process is over
                    log.info("[%s] stream recovered after %d attempt(s)", self.tag or "reader", self.reconnect_attempts)
                    self.reconnect_attempts, self.consecutive_failures = 0, 0
                    self.last_reopen_error, self.next_retry_at = None, None
                    self.state_since = time.time()
                self.latest_frame = frame
                self.seq += 1
                self.frames_read += 1
                self.frames_since_open += 1
                self.last_frame_time = self.latest_time = time.time()
                self._count_gap(pts)
                if self.queue is not None:
                    if len(self.queue) >= self.queue_cap:
                        self.queue.popleft()          # overload policy: drop the OLDEST, count it
                        self.queue_dropped += 1
                    self.queue.append((self.seq, frame, self.latest_time))
                    self.queue_peak = max(self.queue_peak, len(self.queue))
                    self.qcond.notify()
            else:
                self._last_pts = None
        if not ok:
            if was_ok:
                self.disconnects += 1
                since = time.time() - self.last_frame_time if self.last_frame_time else None
                up = time.time() - self.opened_at if self.opened_at else None
                # OpenCV gives no error code: read() returns False on a socket close, a read timeout
                # (CAP_PROP_READ_TIMEOUT_MSEC = open timeout) or an unrecoverable decode error
                self.last_error = ("read failed after %d frames / %.0f s connected; last frame %.1f s before"
                                   % (self.frames_since_open, up or 0, since or 0))
                log.warning("[%s] stream read failed - reconnecting (%s)", self.tag or "reader", self.last_error)
                self.state_since = time.time()
            self.cap.release()
            # first retry after 2 s (as before), then with back-off; the wait is interrupted by release().
            # Every attempt that ends without a frame counts, including an open that succeeded but delivered nothing.
            self.consecutive_failures += 1
            self.next_retry_at = time.time() + self.backoff_seconds(self.consecutive_failures)
            self._sleep(max(0.0, self.next_retry_at - time.time()))
            if not self.stopped:
                self._reopen()

    def _count_gap(self, pts):
        """Frames missing between two consecutive stream timestamps (camera / network side)."""
        if pts is None or pts <= 0 or not self.nominal_fps:
            self._last_pts = pts if pts and pts > 0 else None
            return
        if self._last_pts is not None:
            interval = 1000.0 / self.nominal_fps
            gap = pts - self._last_pts
            if interval * 1.5 < gap < 5000:            # > 5 s or backwards: a reconnect / timestamp reset
                self.camera_gaps += int(round(gap / interval)) - 1
        self._last_pts = pts

    # ---------------------------------------------------------------- FIFO queue (detection loop)
    def enable_queue(self, capacity):
        with self.lock:
            self.queue_cap = max(2, int(capacity))
            if self.queue is None:
                self.queue = deque()

    def next_frame(self, timeout=0.2, max_age=None):
        """Oldest queued (seq, frame, capture time) or None. The frame is shared with the reader - never
        draw on it (copy first).
        max_age (s): latency budget - queued frames older than this are discarded (counted in queue_stale)
        as long as a newer frame is queued, so the analysed / displayed picture never falls further behind
        the camera than the budget when the AI is slower than the stream. The newest frame is always kept."""
        with self.qcond:
            if not self.queue:
                self.qcond.wait(timeout)
            if max_age and len(self.queue) > 1:
                limit = time.time() - max_age
                while len(self.queue) > 1 and self.queue[0][2] < limit:
                    self.queue.popleft()
                    self.queue_stale += 1
            return self.queue.popleft() if self.queue else None

    def take_newest(self):
        """(item, n_skipped): the NEWEST queued frame, discarding older queued ones (they are counted by the
        caller as replaced); (None, 0) when the queue is empty. Used when an analysis is due, so the AI gets
        the most recent frame instead of the oldest waiting one."""
        with self.qcond:
            if not self.queue:
                return None, 0
            n = len(self.queue) - 1
            item = self.queue.pop()
            self.queue.clear()
            return item, n

    def queue_len(self):
        with self.lock:
            return len(self.queue) if self.queue is not None else 0

    def read(self):
        with self.lock:
            return self.ok, (None if self.latest_frame is None else self.latest_frame.copy())

    def read_with_seq(self):
        with self.lock:
            return self.ok, self.seq, (None if self.latest_frame is None else self.latest_frame.copy())

    def read_latest(self):
        """(ok, seq, frame copy, capture time) of the newest decoded frame."""
        with self.lock:
            return self.ok, self.seq, (None if self.latest_frame is None else self.latest_frame.copy()), self.latest_time

    def isOpened(self):
        return self.cap.isOpened()

    def get(self, prop):
        return self.cap.get(prop)

    def wait_first_frame(self, timeout_sec):
        """Block until a frame has been decoded (True) or timeout (False)."""
        end = time.time() + timeout_sec
        while time.time() < end and not self.stopped:
            with self.lock:
                if self.latest_frame is not None:
                    return True
            time.sleep(0.05)
        return False

    def release(self):
        self.stopped = True
        with self.qcond:
            self.qcond.notify_all()
        self.thread.join(timeout=4)
        try:
            self.cap.release()
        except Exception:
            pass
