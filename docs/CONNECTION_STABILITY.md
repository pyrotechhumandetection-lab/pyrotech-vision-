# Backend connection stability — diagnosis and fix (2026-12-17)

Symptom reported: the web UI keeps showing "Backend connection lost" / "Backend connected", live streams
restart, cameras flap between connected and disconnected, and the box seems to need restarts.

Everything below was measured, not assumed: the unmodified `main` (016b4e9) was run against simulated
cameras (MediaMTX RTSP server + ffmpeg test sources, a tar-pit host, and a fake camera that completes the
RTSP handshake but never sends video — the behaviour of the DVR at .184 and of any camera whose encoder
has stopped), with fault injection (camera publisher killed, RTSP server killed, backend frozen with
SIGSTOP, backend killed) and a headless Chrome running the real frontend.

## Root causes

| # | Where | What was happening | Measured on `main` |
|---|-------|--------------------|--------------------|
| 1 | `js/api.js`, `js/app.js`, `js/state.js` | **One** failed `/system/health` (6 s timeout; a second try only if the first was a transport error) set `connected=false`. `refreshFromBackend()` then wiped every remote list, `emit('backend')` re-rendered every page, `media.release()` tore down **all** live streams, and the "Backend connection lost" toast fired. 30 s later the next check succeeded → full reload → "Backend connected". Health checks ran on `setInterval` without single-flight; the 4 s / 5 s pollers could stack requests while the backend was slow. | A single 6 s+ hiccup = complete UI teardown + reload. |
| 2 | `backend/detection/frame_reader.py` | A lost stream was re-opened in a tight loop (0.5–2 s), forever, with no connection state (only ok / not ok). | 98 reopen attempts in a 54 s outage. |
| 3 | `backend/services/sessions.py` | The camera open (RTSP probe + OpenCV open + first-frame wait, up to ~20 s for a camera that answers RTSP but sends no video) ran **inside the manager lock**. Every other start/stop/viewer request and the idle janitor waited behind it. In addition OpenCV serialises `VideoCapture` opens **process-wide**, so a dead camera's open also blocked healthy cameras' opens. | Healthy camera requested 0.3 s after a frozen camera: first frame after **23.4 s** (2.9 s alone). Frozen camera: 19.4 s per attempt. |
| 4 | `backend/services/sessions.py` | Concurrent requests for the same camera (two tiles, a re-render, a Start click) each started their own connection attempt; nothing remembered that a camera had just failed, so a re-rendering UI could trigger a new 20 s attempt every few seconds. Viewer-only sessions were never re-created after a camera came back unless a client asked again. | — |
| 5 | `backend/api/server.py` | Live-view handler sockets had no inactivity timeout: a browser that vanished (sleep, Wi-Fi drop) could leave a handler thread blocked in `write()` holding its viewer slot. | — |

Why it looked like "the backend keeps disconnecting": the UI's own definition of "connected" was one
health probe with a 6 s budget, and #3 made the API slow exactly when a camera was down. The backend
process itself did not crash (systemd `Restart=always` was not the trigger); it was the UI declaring it
lost and rebuilding everything.

## Fixes

### Backend

* **`backend/detection/frame_reader.py`** — one reconnect process per reader with back-off **2, 4, 8, 10, 10 s**
  (was 0.5–2 s for ever); explicit state `connected → reconnecting → failed` (5 consecutive attempts without
  a frame; retries continue every 10 s); counters reset only when a **frame** arrives, not on the handshake;
  `connection()` snapshot (state, attempts, consecutive failures, next retry, last error) for status/metrics;
  interruptible waits so `release()` returns promptly; the reader thread survives unexpected exceptions
  (logged, treated as a lost stream) instead of dying silently; an optional `preflight` check runs before every
  reopen so a dead camera never reaches OpenCV's serialised open.
* **`backend/detection/rtsp_probe.py`** — the pre-check can now do the full handshake (DESCRIBE → SETUP
  TCP-interleaved → PLAY) and wait for the first RTP packet within the camera's timeout. A camera that accepts
  the session but sends no video is reported as such after one timeout, without OpenCV (was open timeout +
  read timeout = 20 s while holding OpenCV's lock). Anything the probe is not sure about (odd SDP, SETUP/PLAY
  not 200, TLS) falls through to the OpenCV open exactly as before. Digest auth nonce counts per request.
* **`backend/services/sessions.py`** — `_get_or_open()` opens the camera **outside** the manager lock; exactly
  one open per camera at a time (concurrent requests wait for that result); per-camera record of failed opens
  with back-off 5/10/20/30 s for viewer-triggered opens (HTTP 503 `CAMERA_RECONNECTING` with the next-attempt
  time instead of another 20 s attempt; user Start / autostart always attempt); `start_module`, `add_viewer`
  and `camera_changed` restructured around it; a session is never registered for a camera deleted/disabled
  during its open. Session states `reconnecting` / `failed` added (module status keeps the pages' vocabulary
  `disconnected`; fine state in `cameraState` and `metrics.connection`); supervisor around the frame loop;
  guarded idle janitor; `connection_info()` for the API.
* **`backend/api/server.py`** — handler socket timeout 120 s; `connection` block in `/cameras/{id}/status`,
  in `/system/metrics` sessions (plus cameras currently being opened as `connecting`), and in
  `CAMERA_RECONNECTING` errors.

### Frontend

* **`js/api.js`** — connection state machine `connecting / connected / reconnecting / disconnected`.
  A failed check while connected → `reconnecting` (data and streams kept, pill says so). `disconnected` only
  after 3 consecutive failures or 25 s of failing since the first failed check. Single-flight checks; adaptive
  schedule 30 s while connected, 3/5/8/12/20/30 s otherwise; `suspect()` lets a transport error in a data poll
  bring the next check forward to 2 s (once per 2 s).
* **`js/app.js`** — `setTimeout` chain driven by the state instead of `setInterval`; the reconnecting window
  neither wipes data nor re-renders; pill labels "Backend reconnecting… (n)"; toasts only on confirmed loss and
  on recovery; system-status dialog shows failed checks and last OK.
* **`js/state.js`** — pollers are single-flight; a transport failure keeps the last good data and does not
  change the error map (a changed error map re-rendered every page — this was a second, hidden teardown path
  on recovery); HTTP errors from the backend are handled as before.
* **`js/media.js`** — a tile whose stream fails or ends retries by itself with back-off 3/5/10/20/30 s (or when
  the backend says its next attempt is due), shows "Retrying in N s (attempt n)", and a watchdog reloads a
  stream whose backend session disappeared (backend restart) using the session list already polled every 4 s.
  Retry timers are cancelled on release.
* **`js/ui.js`** — live badges for `reconnecting` / `failed`.
* **`js/live-view.js`** — tiles are filled with the cameras once the list has arrived (the page could render
  empty slots on a fresh browser profile).

Nothing else changed: no timeout values were raised, module/page status vocabulary is unchanged, the API
contract is extended only (new fields), systemd units untouched.

## Tests

### Unit (no camera needed)

* `python3 -m unittest backend.tests.test_connection -v` — 9 tests: back-off schedule, reader state on an
  unreachable source and prompt release, `failed` after 5 attempts, open runs without the lock, one open per
  camera for 5 concurrent requests, a slow camera does not block another camera (0.5 s budget vs 1.5 s open),
  viewer back-off vs forced start, waiters receive the shared open's error, runtime status mapping.
  All fail on the old code, all pass on the new code. The rest of the backend suite is unchanged (the 13
  failures/errors seen in this workspace are the same on untouched `main`: torch/RKNN/ultralytics not
  installed here).
* `node backend/tests/test_frontend_connection.js` — 13 checks of the api.js state machine (single-flight,
  reconnecting on first failure even 60 s after the last OK, disconnected on the 3rd, schedule, recovery,
  `suspect()` rules). All pass.

### Fault-injection soak (backend, two simulated cameras, MJPEG viewers attached)

| Scenario | `main` before | After the fix |
|----------|---------------|---------------|
| Camera publisher killed 50–60 s: reconnect attempts | 98 in 54 s (≈2/s) | **7** in 58 s (2, 4, 8, 10, 10 s) |
| Camera back: session recovered / viewer frames flowing | 3.5 s / 0.5 s | 7.5 s / 0.5 s (≤ 10 s by design) |
| New viewer on the healthy camera while the other is down | immediate | immediate |
| RTSP server killed 45 s, then restored: frames flowing again | 3.5 s / 2.0 s | 11.5 s / 0.5 s |
| Healthy camera cold-open requested 0.3 s after a frozen camera | **23.4 s** | **2.4 s** (2.6 s while the frozen camera keeps failing) |
| Frozen camera, UI retrying every 3 s for 60 s: backend connection attempts | one 20 s attempt after another | 3–4 (back-off), others answered 503 at once |
| Reader / session threads left after viewers leave | none | none |
| Session states during an outage | connected → disconnected | connected → disconnected → reconnecting → failed → connected |

### Headless Chrome against the real frontend (Live View with 3 tiles)

| Phase | Result |
|-------|--------|
| 20 s steady state | 0 extra health checks, no toasts, tiles untouched |
| Backend frozen (SIGSTOP) 16 s | pill "Backend reconnecting… (1)"; **no** "connection lost"; back to "Backend connected" 2.8 s after resume; "Backend connection restored" toast; **both live `<img>` elements kept** (not torn down) |
| Camera SIM-1 down 35 s | SIM-1 badge Offline after 12 s, SIM-2 untouched; backend session kept its viewer (state `failed`, attempts bounded); camera back → connected in 12 s, same `<img>` elements, badge Online |
| Backend killed 45 s, restarted | reconnecting after the first refused check, "Backend connection lost" after the 3rd (10 s); 2 health checks during the 45 s (adaptive schedule); after restart: "Backend connected" and all streams re-attached within 5 s without any user action |
| Frozen camera for 60 s | 3 backend attempts, tile shows "Stream unavailable — Retrying in 20 s (attempt n)", healthy tiles unaffected |
| Health-check intervals over the run | 30 9 30 30 3 5 8 12 20 30 30 s — exactly the designed schedule, one check at a time |

## Deploying on the box

```bash
cd ~/ui-system/pyrotech-vision-
git fetch --prune origin
git checkout fix/connection-stability      # main, once this branch has been merged
git pull --ff-only
./aivision.sh restart                      # backend first, then the web UI
```
Then reload the browser tab (the static files are served with `no-cache`, a normal reload picks up the
new JS). Nothing to change in `.env` or the systemd units.

What to expect afterwards: a camera outage shows "Disconnected · reconnecting" and then "Unreachable ·
still retrying" on that camera only; the camera is picked up within ~10 s of coming back; a slow backend
answer shows "Backend reconnecting… (n)" in the pill without touching the streams; only a backend that is
really gone (≥ 3 failed checks) produces "Backend connection lost", and it reconnects by itself.
