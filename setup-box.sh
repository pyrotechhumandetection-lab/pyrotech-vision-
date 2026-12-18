#!/usr/bin/env bash
# ==========================================================================================
#  PYROTECH VISION - set up the AI box in one go: both services + fixed IP 192.168.0.200
#
#      ./setup-box.sh
#
#  What it does (safe to run again - it only rewrites its own files):
#   1. checks the project, the Python environment (backend/.venv), Node.js and the Ethernet ports
#   2. writes and enables two systemd services that start at every boot and restart after any crash:
#        pyrotech-vision-backend    backend/main.py on 127.0.0.1:8000 (reachable on the box only)
#        pyrotech-vision-frontend   web UI on 0.0.0.0:5173 - the browser calls /api on the same address
#                                   and the web UI passes those calls on to the backend
#   3. gives the Ethernet port of the laptop cable the fixed address 192.168.0.200/24 (NetworkManager
#      profile "pyrotech-direct": no DHCP, no gateway, no internet needed, active at every boot)
#   4. starts both services and checks the web UI, the backend API and the box address
#
#  Laptop (its Ethernet adapter): IP 192.168.0.10, subnet mask 255.255.255.0, gateway and DNS empty
#  Then open:                     http://192.168.0.200:5173
#
#  Run it as the user who owns this folder (it asks for the sudo password), with the laptop cable
#  plugged into the box. It needs backend/.venv and Node.js: ./aivision.sh setup installs both
#  (once, while the box has internet). After that nothing is downloaded any more.
#
#  Options:
#    --iface PORT          Ethernet port of the laptop cable (default: found automatically)
#    --address IP/PREFIX   address of the box on that port (default 192.168.0.200/24)
#    --ui-port N           web UI port (default: PORT in .env, else 5173)
#    --now                 switch the port now even if this SSH session runs over it (the session drops)
#    --force               go on although another network of the box uses the same addresses,
#                          or although --iface names a port that is in use
#    --no-network          services only - leave the network alone
#    --wait N              seconds to wait for the backend after starting it (default 120)
#    --user NAME           run the services as NAME (default: the owner of this folder)
#    --uninstall           remove both services and the network profile (cameras, events, snapshots stay)
#
#  Checks after a reboot, troubleshooting: docs/DIRECT_LAPTOP_LINK.md
# ==========================================================================================
set -euo pipefail

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/$(basename "${BASH_SOURCE[0]}")"
REPO="$(dirname "$SELF")"
cd "$REPO"

BACKEND_UNIT="pyrotech-vision-backend.service"
FRONTEND_UNIT="pyrotech-vision-frontend.service"
UNITS=("$BACKEND_UNIT" "$FRONTEND_UNIT")
# the AIV_* overrides exist for the tests only (backend/tests/test_setup_box.py)
UNIT_DIR="${AIV_UNIT_DIR:-/etc/systemd/system}"
NM_DIR="${AIV_NM_DIR:-/etc/NetworkManager/system-connections}"
SYSNET="${AIV_SYSFS_NET:-/sys/class/net}"
# same marker as ./aivision.sh install: both scripts write the same two unit files and accept each other's
MARKER="# Managed by PYROTECH VISION scripts/debian/install-services.sh"
PROFILE_ID="pyrotech-direct"
PROFILE_UUID="638040cb-8aad-48d4-a215-1e08aa65948b"
BIND="0.0.0.0"
# ufw lives in /usr/sbin, which is not in a normal user's PATH on Debian
UFW="$(command -v ufw 2>/dev/null || { [[ -x /usr/sbin/ufw ]] && echo /usr/sbin/ufw; } || true)"

say()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31m[FAIL]\033[0m %s\n' "$*"; }
note() { printf '  \033[1;33m[WARN]\033[0m %s\n' "$*"; }
info() { printf '  [INFO] %s\n' "$*"; }
die()  { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
usage() { sed -n '3,/^# =====/p' "$SELF" | sed -e '$d' -e 's/^#  //' -e 's/^#$//'; }

# ---------------------------------------------------------------- options
IFACE=""; ADDRESS="192.168.0.200/24"; UI_PORT=""; SVC_USER=""; WAIT=120
NOW=0; FORCE=0; NO_NET=0; UNINSTALL=0
while (($#)); do
  case "$1" in
    --iface)      IFACE="${2:?--iface needs a port name}"; shift ;;
    --address)    ADDRESS="${2:?--address needs IP/PREFIX}"; shift ;;
    --ui-port)    UI_PORT="${2:?--ui-port needs a number}"; shift ;;
    --user)       SVC_USER="${2:?--user needs a name}"; shift ;;
    --wait)       WAIT="${2:?--wait needs seconds}"; shift ;;
    --now)        NOW=1 ;;
    --force)      FORCE=1 ;;
    --no-network) NO_NET=1 ;;
    --uninstall)  UNINSTALL=1 ;;
    -h|--help)    usage; exit 0 ;;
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

# IPv4 arithmetic in bash (no extra tools)
OCT='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
is_ipv4()     { [[ $1 =~ ^$OCT\.$OCT\.$OCT\.$OCT$ ]]; }
ip2int()      { local IFS=.; local -a o; read -ra o <<<"$1"; echo $(( (10#${o[0]} << 24) | (10#${o[1]} << 16) | (10#${o[2]} << 8) | 10#${o[3]} )); }
int2ip()      { echo "$(( ($1 >> 24) & 255 )).$(( ($1 >> 16) & 255 )).$(( ($1 >> 8) & 255 )).$(( $1 & 255 ))"; }
prefix_mask() { echo $(( (0xFFFFFFFF << (32 - $1)) & 0xFFFFFFFF )); }
overlap() {     # overlap A/PA B/PB - true when the two networks share addresses
  local pa="${1#*/}" pb="${2#*/}" p m
  p=$(( pa < pb ? pa : pb )); m="$(prefix_mask "$p")"
  (( ($(ip2int "${1%/*}") & m) == ($(ip2int "${2%/*}") & m) ))
}

# ---------------------------------------------------------------- uninstall
if (( UNINSTALL )); then
  say "Removing the PYROTECH VISION services (cameras, events, snapshots and settings stay)"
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
  if command -v nmcli >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager; then
    if grep -qxF "$PROFILE_UUID" < <(nmcli -t -f UUID connection show 2>/dev/null || true); then
      as_root nmcli connection delete uuid "$PROFILE_UUID" >/dev/null
      ok "network profile $PROFILE_ID removed"
    else info "no network profile $PROFILE_ID"
    fi
  elif [[ -f "$NM_DIR/$PROFILE_ID.nmconnection" ]]; then
    as_root rm -f "$NM_DIR/$PROFILE_ID.nmconnection"; ok "network profile $PROFILE_ID removed"
  fi
  [[ -z "$UFW" ]] || info "a ufw rule for the web UI port stays (remove it with: sudo ufw delete allow <port>/tcp)"
  exit 0
fi

# ================================================================ 1. checks (nothing is changed here)
say "1/4 Checking the box and the project ($REPO)"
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

# network: address, port for the laptop cable, conflicts
NET_OK=1; SSH_RISK=0
if (( NO_NET )); then
  info "--no-network: the network is left as it is"
else
  command -v nmcli >/dev/null 2>&1 || die "nmcli not found - NetworkManager is needed for the fixed address (or use --no-network)."
  systemctl is-active --quiet NetworkManager || die "NetworkManager is not running (sudo systemctl enable --now NetworkManager), or use --no-network."

  re='^([0-9.]+)/([0-9]{1,2})$'
  [[ "$ADDRESS" =~ $re ]] || die "--address must be an IPv4 address with its prefix, e.g. 192.168.0.200/24 (prefix 8-30)"
  IP="${BASH_REMATCH[1]}"; PREFIX="$((10#${BASH_REMATCH[2]}))"
  if ! is_ipv4 "$IP" || (( PREFIX < 8 || PREFIX > 30 )); then
    die "--address must be an IPv4 address with its prefix, e.g. 192.168.0.200/24 (prefix 8-30)"
  fi
  first="${IP%%.*}"
  if (( first < 1 || first > 223 || first == 127 )) || [[ "$IP" == 169.254.* ]]; then
    die "$IP cannot be used on a cable (loopback, link-local or multicast address)"
  fi
  MASKN="$(prefix_mask "$PREFIX")"; IPN="$(ip2int "$IP")"; NETN=$(( IPN & MASKN )); BCN=$(( NETN | (~MASKN & 0xFFFFFFFF) ))
  (( IPN != NETN && IPN != BCN )) || die "$IP/$PREFIX is the network or broadcast address - choose a host address"
  NETWORK="$(int2ip "$NETN")/$PREFIX"; MASK="$(int2ip "$MASKN")"; LAPTOP=""
  for k in 10 11 1 2; do
    c=$(( NETN + k ))
    if (( c != IPN && c < BCN )); then LAPTOP="$(int2ip "$c")"; break; fi
  done

  # physical Ethernet ports only (a "device" link in sysfs) - Docker's veth pairs and bridges are not ports
  declare -A V4=() LINK=() CONN=() KIND=()
  PORTS=()
  while read -r _ dev fam cidr _; do
    [[ "$fam" == "inet" ]] || continue
    [[ "$cidr" == */* ]] || cidr="$cidr/32"
    [[ "$cidr" == 169.254.* ]] && continue
    V4[$dev]="${V4[$dev]:-}${V4[$dev]:+ }$cidr"
  done < <(ip -4 -o addr show 2>/dev/null || true)
  while IFS=: read -r dev typ st conn; do
    [[ "$typ" == "ethernet" && -e "$SYSNET/$dev/device" ]] || continue
    PORTS+=("$dev")
    LINK[$dev]="$(cat "$SYSNET/$dev/carrier" 2>/dev/null || echo 0)"
    CONN[$dev]="${conn//\\:/:}"
    if [[ "$st" == "unmanaged" ]]; then KIND[$dev]="unmanaged"
    elif [[ "${CONN[$dev]}" == "$PROFILE_ID" || " ${V4[$dev]:-} " == *" $IP/"* ]]; then KIND[$dev]="ours"
    elif [[ -n "${V4[$dev]:-}" ]]; then KIND[$dev]="busy"
    else KIND[$dev]="free"
    fi
  done < <(nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status 2>/dev/null || true)
  ((${#PORTS[@]})) || die "No Ethernet port found (nmcli device status)."

  ours=(); free=(); freelink=()
  for d in "${PORTS[@]}"; do
    case "${KIND[$d]}" in
      ours)      what="$PROFILE_ID (this setup)"; ours+=("$d") ;;
      busy)      what="in use - profile '${CONN[$d]}'" ;;
      unmanaged) what="not managed by NetworkManager" ;;
      *)         what="free"; free+=("$d"); if [[ "${LINK[$d]}" == "1" ]]; then freelink+=("$d"); fi ;;
    esac
    info "$(printf '%-12s cable: %-8s IPv4: %-20s %s' "$d" "$([[ "${LINK[$d]}" == "1" ]] && echo link || echo 'no link')" "${V4[$d]:-none}" "$what")"
  done

  if [[ -n "$IFACE" ]]; then
    [[ " ${PORTS[*]} " == *" $IFACE "* ]] || die "$IFACE is not an Ethernet port of this box (ports: ${PORTS[*]})"
    case "${KIND[$IFACE]}" in
      unmanaged) die "$IFACE is not managed by NetworkManager (it is listed in /etc/network/interfaces).
       Remove that port's lines there (keep lo), then: sudo systemctl restart NetworkManager" ;;
      busy) (( FORCE )) || die "$IFACE is in use (${V4[$IFACE]}, profile '${CONN[$IFACE]}'). The fixed address would replace that,
       and whatever is on that port (cameras) would stop. Plug the laptop into a free port, or add --force." ;;
    esac
  elif ((${#ours[@]} == 1)); then
    IFACE="${ours[0]}"; info "keeping the existing $PROFILE_ID profile on $IFACE (--iface PORT moves it)"
  elif ((${#freelink[@]} == 1)); then
    IFACE="${freelink[0]}"
  elif ((${#freelink[@]} > 1)); then
    die "Cables are plugged into more than one free port (${freelink[*]}) - name the laptop's port: --iface PORT"
  elif ((${#free[@]} == 1)); then
    IFACE="${free[0]}"
  elif ((${#free[@]} > 1)); then
    die "Several free ports (${free[*]}) and no cable in any of them - plug the laptop in and run again,
       or name the port: --iface PORT"
  else
    die "No free Ethernet port for the laptop (see the list above).
       Plug the laptop into a free port and run again, or name its port: --iface PORT
       (a laptop that shares its internet over this cable gives it a 192.168.137.x address - turn sharing off)"
  fi
  ok "laptop port: $IFACE -> $IP/$PREFIX"

  # the same network on another interface: replies to the laptop could leave through the wrong one
  CONFLICT=0
  while read -r _ dev fam cidr _; do
    [[ "$fam" == "inet" && "$dev" != "$IFACE" && "$dev" != "lo" ]] || continue
    [[ "$cidr" == */* ]] || cidr="$cidr/32"
    if overlap "$cidr" "$NETWORK"; then note "$dev has $cidr - the same network as $IP/$PREFIX"; CONFLICT=1; fi
  done < <(ip -4 -o addr show 2>/dev/null || true)
  if (( CONFLICT && ! FORCE )); then
    die "Replies to the laptop could leave through the wrong port. Disconnect that network and run again,
       use another network for the cable (--address 10.10.0.200/24 -> laptop 10.10.0.10), or add --force
       if that network will not be connected while the laptop is."
  fi

  # an SSH session that would move to the cable port (or runs over it) is not cut without --now
  if [[ -n "${SSH_CONNECTION:-}" ]]; then
    client="${SSH_CONNECTION%% *}"; client="${client#::ffff:}"
    if is_ipv4 "$client"; then
      route="$(ip route get "$client" 2>/dev/null || true)"; sdev=""
      re=' dev ([^ ]+)'; if [[ $route =~ $re ]]; then sdev="${BASH_REMATCH[1]}"; fi
      if [[ "$sdev" == "$IFACE" ]] || overlap "$client/32" "$NETWORK"; then SSH_RISK=1; fi
    fi
  fi
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# ================================================================ 2. services
say "2/4 systemd services: start at every boot, restart after a crash"
q() { local s="${1//%/%%}"; printf '"%s"' "$s"; }     # quote a path for ExecStart
BACKEND_FILE="$TMP/$BACKEND_UNIT"; FRONTEND_FILE="$TMP/$FRONTEND_UNIT"

cat > "$BACKEND_FILE" <<EOF
$MARKER
# Written by ./aivision.sh install and ./setup-box.sh (same file) - edits here are overwritten.
[Unit]
Description=PYROTECH VISION backend (detection API: human, vehicle, human count, fire & smoke, object)
Documentation=file://${REPO// /%20}/docs/DEBIAN_AI_BOX_DEPLOYMENT.md
# no wait for network-online.target: offline (direct cable to a laptop, or nothing plugged in at boot) that wait
# only delays the start. The backend listens on 127.0.0.1 and retries cameras that are not reachable yet.
After=network.target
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
# listens on 0.0.0.0, so no address has to be up yet (no wait for network-online.target)
After=network.target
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

# the laptop has to reach the web UI port
if [[ -n "$UFW" ]]; then
  st="$(as_root "$UFW" status 2>/dev/null || true)"
  if [[ "$st" == *"Status: active"* ]]; then
    if grep -qE "^$UI_PORT(/tcp)?[[:space:]]+ALLOW" <<<"$st"; then ok "ufw already allows port $UI_PORT"
    else as_root "$UFW" allow "$UI_PORT/tcp" comment 'PYROTECH VISION web UI' >/dev/null; ok "ufw: allowed port $UI_PORT/tcp (nothing else)"
    fi
  else info "ufw is installed but not active"
  fi
else
  info "no ufw firewall"
fi

# ================================================================ 3. network
if (( NO_NET )); then
  say "3/4 Network: left as it is (--no-network)"
else
  say "3/4 Network: $IP/$PREFIX on $IFACE (NetworkManager profile $PROFILE_ID)"
  cat > "$TMP/$PROFILE_ID.nmconnection" <<EOF
# PYROTECH VISION - direct Ethernet cable to a laptop. Written by ./setup-box.sh; edits here are overwritten.
#   box $IP/$PREFIX on $IFACE   laptop $LAPTOP, mask $MASK, no gateway, no DNS   web UI http://$IP:$UI_PORT
# no gateway + never-default: the cable never becomes the way to the internet (Wi-Fi keeps that role);
# autoconnect-priority 100: chosen over any DHCP profile of the same port, at every boot.
[connection]
id=$PROFILE_ID
uuid=$PROFILE_UUID
type=ethernet
interface-name=$IFACE
autoconnect=true
autoconnect-priority=100

[ethernet]

[ipv4]
method=manual
address1=$IP/$PREFIX
never-default=true
may-fail=false

[ipv6]
method=disabled
EOF
  # an older copy under another UUID (for example made by hand with nmcli) would compete with this one
  while IFS=: read -r uuid name; do
    if [[ "$name" == "$PROFILE_ID" && "$uuid" != "$PROFILE_UUID" ]]; then
      as_root nmcli connection delete uuid "$uuid" >/dev/null && info "removed an older '$PROFILE_ID' profile ($uuid)"
    fi
  done < <(nmcli -t -f UUID,NAME connection show 2>/dev/null || true)
  # NetworkManager ignores profile files that other users can read: root, mode 600
  as_root install -m 0600 -o root -g root "$TMP/$PROFILE_ID.nmconnection" "$NM_DIR/$PROFILE_ID.nmconnection"
  as_root nmcli connection reload
  ok "$NM_DIR/$PROFILE_ID.nmconnection - $IP/$PREFIX on $IFACE at every boot, no DHCP, no gateway"

  if [[ " ${V4[$IFACE]:-} " == *" $IP/$PREFIX "* ]]; then
    ok "$IFACE already has $IP/$PREFIX"
  elif [[ "${LINK[$IFACE]}" != "1" ]]; then
    info "no cable in $IFACE yet - the address comes up by itself when the laptop is connected"
  elif (( SSH_RISK && ! NOW )); then
    note "this SSH session would be cut by switching $IFACE now, so it was not switched. It switches at the next
         boot (or when the cable is plugged in again) - or run again with --now and reconnect to $IP."
  else
    if out="$(as_root nmcli connection up uuid "$PROFILE_UUID" ifname "$IFACE" 2>&1)"; then
      for _ in $(seq 1 10); do
        [[ " $(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | tr '\n' ' ') " == *" $IP/$PREFIX "* ]] && break
        sleep 0.5
      done
      if [[ " $(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | tr '\n' ' ') " == *" $IP/$PREFIX "* ]]; then
        ok "$IFACE has $IP/$PREFIX now"
      else
        bad "$IFACE does not show $IP/$PREFIX - check: nmcli device show $IFACE"; NET_OK=0
      fi
    else
      bad "NetworkManager could not switch $IFACE: $out"; NET_OK=0
    fi
  fi
fi

# ================================================================ 4. start + checks
say "4/4 Starting the services and checking them"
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
if (( ! NO_NET )) && [[ " $(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | tr '\n' ' ') " == *" $IP/$PREFIX "* ]]; then
  if [[ "$(http_status "http://$IP:$UI_PORT/")" == "200" ]]; then ok "http://$IP:$UI_PORT answers on the box address"
  else bad "http://$IP:$UI_PORT does not answer"; NET_OK=0
  fi
fi

say "Done"
if (( NO_NET )); then
  echo "  Open http://<box address>:$UI_PORT"
else
  echo "  Laptop (Ethernet adapter):  IP $LAPTOP   subnet mask $MASK   gateway: empty   DNS: empty"
  echo "  Then open:                  http://$IP:$UI_PORT"
  echo "  Cable: into $IFACE (the address belongs to that port)"
fi
echo "  Test a cold start: sudo reboot - checks and troubleshooting: docs/DIRECT_LAPTOP_LINK.md"
(( ui && api && enabled && NET_OK )) || exit 1
