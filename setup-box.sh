#!/usr/bin/env bash
# ==========================================================================================
#  PYROTECH VISION - backend + web UI as services that start at every boot of the AI box
#
#      ./setup-box.sh
#
#  It manages exactly two things, the systemd services
#      pyrotech-vision-backend    backend/main.py on 127.0.0.1:8000 (reachable on the box only)
#      pyrotech-vision-frontend   web UI on 0.0.0.0:5173 - on every address the box has, so also
#                                 on 192.168.0.200 (LAN0): http://192.168.0.200:5173
#  Both start at every boot, after the network is up (as before), and restart after any crash.
#
#  It never changes the network, the cameras, the firewall or any other setting of the box: the box
#  keeps its own network settings. It only reads them, to warn when one address sits on two ports
#  (then traffic for that network leaves through one port only, and devices on the other are cut off).
#
#  Run it as the user who owns this folder (it asks for the sudo password). Safe to run again.
#  It needs backend/.venv and Node.js: ./aivision.sh setup installs both (once, with internet).
#  ./aivision.sh install and ./aivision.sh update write the very same two unit files.
#
#  Options:
#    --ui-port N    web UI port (default: PORT in .env, else 5173)
#    --wait N       seconds to wait for the backend after starting it (default 120)
#    --user NAME    run the services as NAME (default: the owner of this folder)
#    --uninstall    stop and remove the two services (cameras, events, snapshots and settings stay)
#
#  Details and troubleshooting: docs/DIRECT_LAPTOP_LINK.md
# ==========================================================================================
set -euo pipefail

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/$(basename "${BASH_SOURCE[0]}")"
REPO="$(dirname "$SELF")"
cd "$REPO"

BACKEND_UNIT="pyrotech-vision-backend.service"
FRONTEND_UNIT="pyrotech-vision-frontend.service"
UNITS=("$BACKEND_UNIT" "$FRONTEND_UNIT")
UNIT_DIR="${AIV_UNIT_DIR:-/etc/systemd/system}"     # AIV_UNIT_DIR: tests only (backend/tests/test_setup_box.py)
# same marker as ./aivision.sh install: both scripts write the same two unit files and accept each other's
MARKER="# Managed by PYROTECH VISION scripts/debian/install-services.sh"
BIND="0.0.0.0"
# The first version of this script (18 Dec 2026, commit 341a6c0) also wrote the NetworkManager profile
# "pyrotech-direct" with this UUID; at boot it replaced LAN0's own profile. This version only LOOKS for it
# (read-only) and says how to remove it.
OLD_PROFILE_UUID="638040cb-8aad-48d4-a215-1e08aa65948b"
# ufw lives in /usr/sbin, which is not in a normal user's PATH on Debian (only read here, never changed)
UFW="$(command -v ufw 2>/dev/null || { [[ -x /usr/sbin/ufw ]] && echo /usr/sbin/ufw; } || true)"

say()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31m[FAIL]\033[0m %s\n' "$*"; }
note() { printf '  \033[1;33m[WARN]\033[0m %s\n' "$*"; }
info() { printf '  [INFO] %s\n' "$*"; }
die()  { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
usage() { sed -n '3,/^# =====/p' "$SELF" | sed -e '$d' -e 's/^#  //' -e 's/^#$//'; }

# ---------------------------------------------------------------- options
UI_PORT=""; SVC_USER=""; WAIT=120; UNINSTALL=0
while (($#)); do
  case "$1" in
    --ui-port)   UI_PORT="${2:?--ui-port needs a number}"; shift ;;
    --user)      SVC_USER="${2:?--user needs a name}"; shift ;;
    --wait)      WAIT="${2:?--wait needs seconds}"; shift ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help)   usage; exit 0 ;;
    *) die "Unknown option: $1 (see ./setup-box.sh --help)" ;;
  esac
  shift
done
[[ "$WAIT" =~ ^[0-9]+$ ]] || die "--wait needs a number of seconds"

# ---------------------------------------------------------------- helpers
SUDO=""
if [[ $EUID -ne 0 ]]; then SUDO="sudo"; fi
as_root() {     # sudo only where root is needed
  if [[ -n "$SUDO" ]] && ! command -v sudo >/dev/null 2>&1; then die "This step needs root rights and sudo is not installed: $*"; fi
  $SUDO "$@"
}
as_user() {     # run a command as the service account
  if [[ "$(id -un)" == "$SVC_USER" ]]; then "$@"
  elif [[ $EUID -eq 0 ]]; then runuser -u "$SVC_USER" -- "$@"
  else sudo -u "$SVC_USER" -H -- "$@"
  fi
}
env_get() {     # env_get KEY [DEFAULT] - value from the project's .env (real environment wins), else DEFAULT
  local key="$1" def="${2:-}" val=""
  if [[ -n "${!key:-}" ]]; then printf '%s' "${!key}"; return; fi
  if [[ -f "$REPO/.env" ]]; then
    val="$( (grep -E "^[[:space:]]*${key}=" "$REPO/.env" || true) | tail -n1 | cut -d= -f2- | tr -d '\r' \
            | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/')"
  fi
  printf '%s' "${val:-$def}"
}
unit_installed() { [[ -f "$UNIT_DIR/$1" ]]; }
unit_ours()      { [[ -f "$UNIT_DIR/$1" ]] && grep -qxF "$MARKER" "$UNIT_DIR/$1"; }
port_in_use()    { [[ -n "$(ss -ltnH "sport = :$1" 2>/dev/null || true)" ]]; }
listening_pid()  { local out; out="$(ss -ltnpH "sport = :$1" 2>/dev/null || true)"; [[ $out =~ pid=([0-9]+) ]] && echo "${BASH_REMATCH[1]}" || true; }
rockchip_soc() {   # AIV_RKNN_SOC in the environment overrides the device tree (tests only)
  if [[ -n "${AIV_RKNN_SOC:-}" ]]; then echo "$AIV_RKNN_SOC"; return; fi
  [[ -r /proc/device-tree/compatible ]] || return 0
  tr '\0' ',' < /proc/device-tree/compatible 2>/dev/null | tr ',' '\n' | grep -oE '^(rk3588|rk3576|rk3568|rk3566|rk3562|rv1126b)' | head -n1 || true
}
npu_groups() { local g found=(); for g in render video; do getent group "$g" >/dev/null && found+=("$g"); done; echo "${found[*]}"; }
http_status() {    # http_status URL -> HTTP status code (000 = no answer); python3 is always there, curl may not be
  if command -v curl >/dev/null 2>&1; then
    curl -s -o /dev/null -m 3 --noproxy '*' -w '%{http_code}' "$1" 2>/dev/null || true
  else
    python3 - "$1" <<'PY' 2>/dev/null || echo 000
import sys, urllib.error, urllib.request
try:
    print(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(sys.argv[1], timeout=3).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception:
    print("000")
PY
  fi
}
old_profile_present() {   # read-only: is the network profile of the first version still installed?
  command -v nmcli >/dev/null 2>&1 || return 1
  grep -qxF "$OLD_PROFILE_UUID" < <(nmcli -t -f UUID connection show 2>/dev/null || true)
}
old_profile_help() {
  note "The network profile 'pyrotech-direct' from the first version of this script is still installed.
         At boot it replaces LAN0's own profile, which can cut the cameras off. This script does not touch
         the network - remove the profile yourself and restart (LAN0's own profile comes back, as before):
             sudo sh -c 'nmcli connection delete uuid $OLD_PROFILE_UUID; reboot'"
}

# ---------------------------------------------------------------- uninstall (services only)
if (( UNINSTALL )); then
  say "Removing the two PYROTECH VISION services (cameras, events, snapshots and settings stay)"
  for u in "$FRONTEND_UNIT" "$BACKEND_UNIT"; do
    if unit_ours "$u"; then
      as_root systemctl disable --now "$u" >/dev/null 2>&1 || true
      as_root rm -f "$UNIT_DIR/$u"
      ok "$u removed"
    elif unit_installed "$u"; then note "$UNIT_DIR/$u was not written by these scripts - left alone"
    else info "$u is not installed"
    fi
  done
  as_root systemctl daemon-reload
  if old_profile_present; then old_profile_help; fi
  exit 0
fi

# ================================================================ 1. checks (nothing is changed here)
say "1/3 Checking the project ($REPO)"
[[ "$(uname -s)" == "Linux" ]] || die "Linux only."
command -v systemctl >/dev/null 2>&1 || die "systemctl not found - this needs a systemd-based Debian."
for f in backend/main.py server.js index.html; do
  [[ -f "$f" ]] || die "$f is missing - is this a complete clone of the repository?"
done
case "$REPO" in
  *%*|*\"*|*\\*|*$'\n'*) die "The project path contains characters systemd cannot use (% \" \\ newline): $REPO" ;;
esac
for u in "${UNITS[@]}"; do
  if unit_installed "$u" && ! unit_ours "$u"; then
    die "$UNIT_DIR/$u exists but was not written by these scripts - not overwritten. Rename or remove it first."
  fi
done

# service account: the owner of the project folder, never root
if [[ -z "$SVC_USER" ]]; then SVC_USER="$(stat -c %U "$REPO")"; fi
id "$SVC_USER" >/dev/null 2>&1 || die "User '$SVC_USER' does not exist."
[[ "$SVC_USER" != "root" ]] || die "The project folder belongs to root, and the services must not run as root.
       Give the folder to the normal user (sudo chown -R linaro: \"$REPO\") or name one: --user NAME"
SVC_GROUP="$(id -gn "$SVC_USER")"
NPU_GROUPS=""
if [[ -n "$(rockchip_soc)" ]]; then NPU_GROUPS="$(npu_groups)"; fi    # NPU device access for the backend
for d in "$REPO" "$REPO/backend"; do
  as_user test -r "$d" -a -x "$d" || die "'$SVC_USER' cannot read $d"
done
for d in backend/data backend/snapshots backend/models/head_yolov8m backend/models/head_yolov8m/head_yolov8m_openvino_model; do
  [[ -d "$d" ]] || as_user mkdir -p "$d"
  as_user test -w "$d" || die "'$SVC_USER' cannot write to $REPO/$d - fix: sudo chown -R $SVC_USER: \"$REPO\""
done
ok "services run as '$SVC_USER' (group '$SVC_GROUP'${NPU_GROUPS:+, NPU access: $NPU_GROUPS})"

# ports
UI_PORT="${UI_PORT:-$(env_get PORT 5173)}"
API_PORT="$(env_get AIV_PORT 8000)"
for p in "$UI_PORT" "$API_PORT"; do
  if ! [[ "$p" =~ ^[0-9]+$ ]] || (( p < 1 || p > 65535 )); then die "Invalid port: $p"; fi
done
(( UI_PORT != 80 )) || die "Port 80 is used by other software on this box - choose another web UI port (--ui-port 5173)."
(( UI_PORT != API_PORT )) || die "Web UI port and backend port must differ ($UI_PORT)."
(( UI_PORT >= 1024 )) || die "Ports below 1024 need root; the services run as '$SVC_USER'. Use a port >= 1024."
for p in "$API_PORT" "$UI_PORT"; do
  if port_in_use "$p"; then
    pid="$(listening_pid "$p")"; owner=""
    if [[ -n "$pid" ]]; then owner="$(ps -o unit= -p "$pid" 2>/dev/null | tr -d ' ' || true)"; fi
    if [[ "$owner" == "$BACKEND_UNIT" || "$owner" == "$FRONTEND_UNIT" ]]; then
      info "port $p is used by $owner (restarted below)"
    else
      die "Port $p is already in use${pid:+ by PID $pid ($(ps -o args= -p "$pid" 2>/dev/null | cut -c1-70))}.
       Stop that program first (a copy started by hand with ./aivision.sh run: press Ctrl+C there)."
    fi
  fi
done
ok "web UI on $BIND:$UI_PORT, backend on 127.0.0.1:$API_PORT (only reachable through the web UI)"

# runtimes (installed once by ./aivision.sh setup)
PY="$(env_get AIV_PYTHON "")"
PY="${PY:-$REPO/backend/.venv/bin/python}"
[[ -x "$PY" ]] || die "Backend Python not found: $PY
       Install it once while the box has internet: ./aivision.sh setup"
PY="$(cd "$(dirname "$PY")" && pwd -P)/$(basename "$PY")"     # absolute, venv symlink kept
as_user "$PY" -c 'import ultralytics, torch, cv2, numpy; assert hasattr(cv2, "TrackerCSRT_create")' >/dev/null 2>&1 \
  || die "The backend environment is incomplete ($PY cannot import ultralytics / torch / OpenCV contrib).
       Run ./aivision.sh setup while the box has internet."
ok "backend Python $("$PY" -V 2>&1 | cut -d' ' -f2) ($PY)"
NODE="$(command -v node || true)"
[[ -n "$NODE" ]] || die "Node.js not found - install it once while the box has internet: ./aivision.sh setup"
NODE="$(readlink -f "$NODE")"
NODE_MAJOR="$("$NODE" -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if ! [[ "$NODE_MAJOR" =~ ^[0-9]+$ ]] || (( NODE_MAJOR < 16 )); then
  die "Node.js 16 or newer is needed (found: $("$NODE" -v 2>/dev/null || echo none))."
fi
ok "Node.js $("$NODE" -v) ($NODE) - the web UI needs no npm packages and no build step"

OLD_PROFILE=0
if old_profile_present; then OLD_PROFILE=1; old_profile_help; fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# ================================================================ 2. the two services
say "2/3 systemd services: start at every boot, restart after a crash"
q() { local s="${1//%/%%}"; printf '"%s"' "$s"; }     # quote a path for ExecStart
BACKEND_FILE="$TMP/$BACKEND_UNIT"; FRONTEND_FILE="$TMP/$FRONTEND_UNIT"

cat > "$BACKEND_FILE" <<EOF
$MARKER
# Written by ./aivision.sh install and ./setup-box.sh (same file) - edits here are overwritten.
[Unit]
Description=PYROTECH VISION backend (detection API: human, vehicle, human count, fire & smoke, object)
Documentation=file://${REPO// /%20}/docs/DEBIAN_AI_BOX_DEPLOYMENT.md
# cameras are on the network; the backend itself retries cameras that are not reachable yet
After=network-online.target
Wants=network-online.target
# never give up restarting (each failure is logged in the journal)
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_GROUP
WorkingDirectory=${REPO//%/%%}
Environment=PYTHONUNBUFFERED=1
Environment=AIV_HOST=127.0.0.1
Environment=AIV_PORT=$API_PORT
${NPU_GROUPS:+SupplementaryGroups=$NPU_GROUPS}
ExecStart=$(q "$PY") $(q "$REPO/backend/main.py")
# SIGINT = the backend's clean shutdown (closes cameras, saves counts / pending alerts)
KillSignal=SIGINT
TimeoutStopSec=60
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=pyrotech-vision-backend
NoNewPrivileges=true
UMask=0027

[Install]
WantedBy=multi-user.target
EOF

cat > "$FRONTEND_FILE" <<EOF
$MARKER
# Written by ./aivision.sh install and ./setup-box.sh (same file) - edits here are overwritten.
[Unit]
Description=PYROTECH VISION web UI (serves the operator console, forwards /api to the backend)
Documentation=file://${REPO// /%20}/docs/DEBIAN_AI_BOX_DEPLOYMENT.md
After=network-online.target
Wants=network-online.target
# independent of the backend: the UI stays reachable and shows "backend not reachable" meanwhile
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_GROUP
WorkingDirectory=${REPO//%/%%}
Environment=NODE_ENV=production
Environment=HOST=$BIND
Environment=PORT=$UI_PORT
Environment=BACKEND_URL=http://127.0.0.1:$API_PORT/api
ExecStart=$(q "$NODE") $(q "$REPO/server.js")
TimeoutStopSec=15
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=pyrotech-vision-frontend
NoNewPrivileges=true
UMask=0027

[Install]
WantedBy=multi-user.target
EOF

if command -v systemd-analyze >/dev/null 2>&1; then
  if ! out="$(systemd-analyze verify "$BACKEND_FILE" "$FRONTEND_FILE" 2>&1)"; then
    rel="$(printf '%s\n' "$out" | grep -E 'pyrotech-vision-(backend|frontend)' || true)"     # only our two units count
    if [[ -n "$rel" ]]; then printf '%s\n' "$rel"; die "systemd rejected the generated unit files (see above)."; fi
  fi
  ok "unit files pass systemd-analyze verify"
fi
as_root install -m 0644 -o root -g root "$BACKEND_FILE" "$UNIT_DIR/$BACKEND_UNIT"
as_root install -m 0644 -o root -g root "$FRONTEND_FILE" "$UNIT_DIR/$FRONTEND_UNIT"
as_root systemctl daemon-reload
out="$(as_root systemctl enable "${UNITS[@]}" 2>&1)" || die "systemctl enable failed: $out"
ok "$UNIT_DIR/$BACKEND_UNIT and $FRONTEND_UNIT - enabled for every boot"

# ================================================================ 3. start + checks
say "3/3 Starting the services and checking them"
as_root systemctl restart "$BACKEND_UNIT"
as_root systemctl restart "$FRONTEND_UNIT"
ui=0; api=0; t0=$SECONDS
while :; do
  if (( ! ui )) && [[ "$(http_status "http://127.0.0.1:$UI_PORT/")" == "200" ]]; then ui=1; fi
  if (( ! api )) && [[ "$(http_status "http://127.0.0.1:$UI_PORT/api/system/health")" == "200" ]]; then api=1; fi
  if (( (ui && api) || SECONDS - t0 >= WAIT )); then break; fi
  sleep 2
done
if (( ui )); then ok "web UI answers on port $UI_PORT"; else bad "web UI does not answer - journalctl -u $FRONTEND_UNIT -n 50"; fi
if (( api )); then ok "backend API answers through the web UI (/api/system/health)"
else bad "backend API does not answer after ${WAIT} s - journalctl -u $BACKEND_UNIT -n 80 (models may still be loading: ./aivision.sh status)"
fi
enabled=1
for u in "${UNITS[@]}"; do
  [[ "$(systemctl is-enabled "$u" 2>/dev/null || true)" == "enabled" ]] || { bad "$u is not enabled for boot"; enabled=0; }
done
(( ! enabled )) || ok "both services start at every boot and restart after a crash"

# read-only: things the services cannot change, but that decide whether the laptop gets in
if [[ -n "$UFW" ]]; then
  st="$(as_root "$UFW" status 2>/dev/null || true)"
  if [[ "$st" == *"Status: active"* ]] && ! grep -qE "^$UI_PORT(/tcp)?[[:space:]]+ALLOW" <<<"$st"; then
    note "ufw is active and does not allow port $UI_PORT - other PCs cannot open the web UI. Run: sudo ufw allow $UI_PORT/tcp"
  fi
fi

say "Done - the network was not changed. Open the web UI at an address of this box:"
listed=0; declare -A ADDR_DEV=(); DUPES=()
while read -r _ dev fam cidr _; do
  [[ "$fam" == "inet" && "$dev" != "lo" && "$cidr" != 169.254.* ]] || continue
  a="${cidr%/*}"
  if [[ -n "${ADDR_DEV[$a]:-}" && "${ADDR_DEV[$a]}" != "$dev" ]]; then DUPES+=("$a ${ADDR_DEV[$a]} $dev"); fi
  ADDR_DEV[$a]="$dev"
  case "$dev" in docker*|br-*|veth*) continue ;; esac
  printf '    http://%-18s (%s)\n' "$a:$UI_PORT" "$dev"
  listed=1
done < <(ip -4 -o addr show 2>/dev/null || true)
(( listed )) || echo "    http://<box address>:$UI_PORT"
echo "  Status: ./aivision.sh status     Logs: journalctl -u $BACKEND_UNIT -f"
# read-only: the same address on two ports - the box then reaches that network through one port only
for dup in "${DUPES[@]}"; do
  read -r a d1 d2 <<<"$dup"
  note "$a is on two ports, $d1 and $d2. The box sends traffic for that network out of one of them only,
         so devices on the other one (for example the cameras) cannot be reached. Keep the address only on
         the port those devices are plugged into (docs/DIRECT_LAPTOP_LINK.md, section 6). Not changed here."
done
if (( OLD_PROFILE )); then old_profile_help; fi
(( ui && api && enabled && ! OLD_PROFILE )) || exit 1
