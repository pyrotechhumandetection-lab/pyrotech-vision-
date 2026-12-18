# Direct cable to a laptop, fully offline - `http://192.168.0.200:5173`

Power on the AI box, connect it to the laptop with one Ethernet cable, open **http://192.168.0.200:5173**.
No router, no DHCP, no internet, no display. A normal (straight) cable is enough.

```
 Laptop (Windows)                        one cable                     AI box (Debian 11, RK3588)
 Ethernet 192.168.0.10/24  ───────────────────────────────────  192.168.0.200/24 on the free Ethernet port
 browser  http://192.168.0.200:5173                              pyrotech-vision-frontend  0.0.0.0:5173
                                                                    └── /api ──▶ pyrotech-vision-backend  127.0.0.1:8000
```

**One script does the box side: `./setup-box.sh`.** It writes and enables both systemd services, gives
the laptop's Ethernet port the fixed address, starts everything and checks it.

---

## 1. Run it once

While the box still has internet (Wi-Fi, for example the laptop's Mobile hotspot), make sure the software
is complete - only these steps download anything:

```bash
cd ~/ui-system/pyrotech-vision-
git pull --ff-only origin main
./aivision.sh setup          # Python environment (backend/.venv) and Node.js - adds only what is missing
./aivision.sh npu status     # NPU runtime missing? ./aivision.sh npu setup
```

Then plug the laptop cable into the box's **free** Ethernet port (not the camera port) and run:

```bash
./setup-box.sh
```

Run it as the normal user who owns the folder (`linaro`); it asks for the sudo password. Running it again
is safe: it only rewrites its own files.

What it prints, in four steps:

1. **Checks** - project files, the service user, ports 5173 / 8000 free, backend Python, Node.js 16+, and a
   list of the Ethernet ports (cable, IPv4 address, in use or free). It picks the port for the laptop:
   a port that already has the profile, else the one free port with a cable, else the only free port
   (the address then comes up when the laptop is connected). A port that has another address - the camera
   port - is never picked. When a check fails, it stops before any service or network file is written.
2. **Services** - `/etc/systemd/system/pyrotech-vision-backend.service` and `...-frontend.service`,
   verified with `systemd-analyze verify`, enabled for every boot. With an active ufw firewall it allows
   port 5173/tcp (nothing else).
3. **Network** - NetworkManager profile `pyrotech-direct`: `192.168.0.200/24` on that port, no DHCP, no
   gateway, active at every boot. It switches the port right away, unless this SSH session runs over it.
4. **Start and check** - restarts both services, waits for the web UI and the backend API (up to 120 s)
   and opens `http://192.168.0.200:5173` on the box itself. At the end it prints the laptop settings.

| Option | Use |
|---|---|
| `--iface enP3p49s0` | name the laptop's port instead of finding it |
| `--address 10.10.0.200/24` | another network for the cable (the laptop then gets `10.10.0.10`) |
| `--now` | switch the port even though this SSH session runs over it (the session drops; reconnect to 192.168.0.200) |
| `--force` | go on although another network of the box uses 192.168.0.x, or `--iface` names a port in use |
| `--no-network` | services only |
| `--wait 300` | wait longer for the backend after starting it |
| `--uninstall` | remove both services and the network profile (cameras, events, snapshots stay) |

`./aivision.sh install` and `./aivision.sh update` write exactly the same two service files, so the two
scripts never undo each other.

### What the services do

* `WantedBy=multi-user.target` - both start at every boot, before anyone logs in.
* `Restart=always`, `StartLimitIntervalSec=0` - restarted 10 s (backend) / 5 s (web UI) after any exit or
  crash, without ever giving up.
* `After=network.target`, no wait for `network-online.target` - neither service needs an address to
  start, so they never wait for a network that is not there. The backend reconnects to cameras by itself.
* The web UI listens on `0.0.0.0:5173` (all addresses, including 192.168.0.200 as soon as it is up).
* The browser calls `/api` on the address it opened - `http://192.168.0.200:5173/api/...`, never
  localhost - and the web UI passes those calls to the backend on the box's own `127.0.0.1:8000`. That
  hop stays inside the box on purpose: it works while no cable is plugged in, and port 8000 is never
  open on the cable.
* The web UI has no build step (plain HTML / CSS / JavaScript, no npm packages); `server.js` serves the
  files as they are and runs with `NODE_ENV=production`. There is no development server involved.

### The network profile it writes

`/etc/NetworkManager/system-connections/pyrotech-direct.nmconnection` (root, mode 600 - NetworkManager
ignores profile files that others can read; its comment lines are left out here):

```ini
[connection]
id=pyrotech-direct
uuid=638040cb-8aad-48d4-a215-1e08aa65948b
type=ethernet
interface-name=enP3p49s0
autoconnect=true
autoconnect-priority=100

[ethernet]

[ipv4]
method=manual
address1=192.168.0.200/24
never-default=true
may-fail=false

[ipv6]
method=disabled
```

No gateway and `never-default`: the cable never becomes the way to the internet, so Wi-Fi keeps working
next to it. `autoconnect-priority=100`: wins over any DHCP profile of the same port at every boot.

---

## 2. Laptop settings (Windows)

`Win+R` → `ncpa.cpl` → right-click the **Ethernet** adapter → Properties → *Internet Protocol Version 4
(TCP/IPv4)* → Properties → *Use the following IP address*:

| Field | Value |
|---|---|
| IP address | `192.168.0.10` |
| Subnet mask | `255.255.255.0` |
| Default gateway | empty |
| DNS servers | empty |

Or in PowerShell as administrator (`Get-NetAdapter` shows the adapter name):

```powershell
$if = "Ethernet"
Set-NetIPInterface -InterfaceAlias $if -Dhcp Disabled
Get-NetIPAddress -InterfaceAlias $if -AddressFamily IPv4 -ErrorAction SilentlyContinue | Remove-NetIPAddress -Confirm:$false
New-NetIPAddress -InterfaceAlias $if -IPAddress 192.168.0.10 -PrefixLength 24
```

**Internet Connection Sharing must be off for this adapter** - it forces `192.168.137.1` onto it:
`ncpa.cpl` → the adapter that has internet (Wi-Fi) → Properties → Sharing → untick *Allow other network
users...*. The Mobile hotspot in Windows Settings is separate and can stay on. Windows shows the cable as
*Unidentified network* - normal without a gateway.

---

## 3. Checklist after a reboot

Switch the box off and on, wait 1-2 minutes, then on the laptop (PowerShell):

| # | Check | Expected |
|---|---|---|
| 1 | `ping 192.168.0.200` | replies |
| 2 | `Test-NetConnection 192.168.0.200 -Port 5173` | `TcpTestSucceeded : True` |
| 3 | `curl.exe -s http://192.168.0.200:5173/api/system/health` | `"status": "ok"` |
| 4 | browser `http://192.168.0.200:5173` | console loads, no "backend not reachable" |
| 5 | `ssh linaro@192.168.0.200`, then `./aivision.sh status` | both services active, API answers |
| 6 | on the box: `systemctl show -p NRestarts pyrotech-vision-backend pyrotech-vision-frontend` | `NRestarts=0` after a clean boot |

Crash test (optional): `sudo systemctl kill -s KILL pyrotech-vision-frontend; sleep 7; systemctl is-active pyrotech-vision-frontend` → `active`.

---

## 4. Offline: what has to be on the box

| Part | Where | Downloaded at runtime? |
|---|---|---|
| Web UI, icons, fonts | `index.html`, `css/`, `js/`, `assets/` - no CDN, no web fonts | no |
| Web UI server | `server.js` + Node.js from the system - no npm packages | no |
| Python packages | `backend/.venv` (once: `./aivision.sh setup`; offline reinstall from `backend/wheels/linux`) | no |
| AI models | `backend/models/` in the repository | no |
| NPU runtime | `backend/npu/librknnrt.so` (once: `./aivision.sh npu setup`; offline: `--lib FILE`) | no |
| Ultralytics | offline mode by default (`YOLO_OFFLINE=1`, `YOLO_AUTOINSTALL=0`) | no |
| Object monitor, other object list | needs `mobileclip2_b.ts` (~254 MB, not shipped) in `backend/models/object_monitor/` beforehand; the shipped list works without it | no |
| Object monitor name check (Grounding DINO, optional, off by default) | not shipped (~690 MB); only if copied into `backend/models/object_monitor/hf/` beforehand | no |

---

## 5. Troubleshooting

| Symptom | Likely cause - check | Fix |
|---|---|---|
| `setup-box.sh`: *No free Ethernet port for the laptop* | both ports have an address - the list in step 1 shows which | plug the laptop into the port without the cameras; a laptop that shares its internet over the cable gives it `192.168.137.x`: turn sharing off, or name the port with `--iface PORT --force` |
| `setup-box.sh`: *the same network as 192.168.0.200/24* | Wi-Fi or the camera port already uses 192.168.0.x | run it while that network is disconnected, use another network (`--address 10.10.0.200/24`, laptop `10.10.0.10`), or `--force` if that network is never there together with the laptop |
| `setup-box.sh`: *Backend Python not found* / *Node.js not found* | software not installed yet | with internet: `./aivision.sh setup` |
| `setup-box.sh`: *Port 5173 is already in use* | a copy started by hand (`./aivision.sh run`, `npm start`) | stop it (Ctrl+C there), run again |
| `setup-box.sh`: *not managed by NetworkManager* | the port is listed in `/etc/network/interfaces` | remove that port's lines there (keep `lo`), `sudo systemctl restart NetworkManager` |
| Laptop: *Network cable unplugged* | cable / socket - on the box `grep . /sys/class/net/enP*/carrier` (1 = link) | reseat or swap the cable |
| No ping, link is up | laptop address wrong - `ipconfig` shows `169.254.x.x` or `192.168.137.1` | set `192.168.0.10` (section 2), Internet Connection Sharing off |
| No ping, laptop address right | cable in the other box port - `nmcli -f NAME,DEVICE connection show --active` | move the cable to the port with `pyrotech-direct`, or run `./setup-box.sh --iface PORT` for the other one |
| Works only with Wi-Fi off on the laptop | the laptop's Wi-Fi network is also 192.168.0.x | disconnect that Wi-Fi, or use another network on both ends (`--address 10.10.0.200/24`, laptop `10.10.0.10`) |
| Ping works, page does not load | web UI not running - `systemctl status pyrotech-vision-frontend`, `journalctl -u pyrotech-vision-frontend -n 50` | `./aivision.sh restart frontend`; ufw active: `sudo ufw allow 5173/tcp` |
| Page loads, *backend not reachable* | backend not running or crashing - `journalctl -u pyrotech-vision-backend -n 80`, `./aivision.sh status` | fix the cause in the log; common: incomplete `backend/.venv`, root disk full (`df -h /`) |
| Console calls another address | an old API address saved in this browser - Settings → Backend connection | *Use default* (`/api`), then *Save & check connection* |
| SSH dropped during `setup-box.sh --now` | expected - the session ran over that port | laptop on `192.168.0.10`, `ssh linaro@192.168.0.200` |
| Cameras show offline | the cable reaches only the laptop | cameras on the box's other port (their own network), or a switch |
| Event times wrong | the box image is set to China time (`+08:00`), and offline there is no time server | `sudo timedatectl set-timezone Asia/Kolkata`; set the clock from the laptop (PowerShell): `ssh -t linaro@192.168.0.200 "sudo date -u -s '$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss'))'; sudo hwclock -w"`, then `./aivision.sh restart` |
| Services fail, disk errors | root partition full - `df -h /` | `sudo journalctl --vacuum-size=200M`; keep snapshots on `/userdata`: `./aivision.sh update --data-dir /userdata/pyrotech-vision` |
| Undo everything | - | `./setup-box.sh --uninstall` (cameras, events, snapshots stay) |
