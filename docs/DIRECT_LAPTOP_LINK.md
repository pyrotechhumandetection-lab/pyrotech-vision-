# Laptop to the AI box, fully offline - `http://192.168.0.200:5173`

Power on the AI box, connect the laptop, open **http://192.168.0.200:5173**. No router, no internet, no
display needed.

## The box's network - never changed by the project's scripts

| Port | Address | Cable |
|---|---|---|
| LAN0 `enP2p33s0` (profile "Ethernet connection 1") | `192.168.0.200/24` | laptop (`192.168.0.10/24`) |
| LAN1 `enP3p49s0` (profile "Ethernet connection 2") | `192.168.192.216/24` | camera switch (cameras on `192.168.192.x`, e.g. `192.168.192.10`) |

```
 Laptop 192.168.0.10 ──── LAN0 enP2p33s0  192.168.0.200    AI box    LAN1 enP3p49s0  192.168.192.216 ──── camera switch ──── cameras
                          web UI 0.0.0.0:5173 -> backend 127.0.0.1:8000
```

* **Each address on one port only.** When the camera address `192.168.192.216` sits on both ports, the box
  sends all camera traffic out of one of them - on 18 Dec 2026 that was LAN0, where no camera is, and every
  camera answered *Destination Host Unreachable*. Fix: section 6.
* `setup-box.sh`, `aivision.sh install` and `aivision.sh update` never change the network.
  `setup-box.sh` warns (read-only) when an address is on two ports.

---

## 1. The services: `./setup-box.sh`

```bash
cd ~/ui-system/pyrotech-vision-
git pull --ff-only origin main      # needs internet (for example the laptop's hotspot over Wi-Fi)
./setup-box.sh
```

It manages exactly two systemd services and nothing else - no network, no cameras, no firewall:

| Service | What |
|---|---|
| `pyrotech-vision-backend` | `backend/main.py` on `127.0.0.1:8000` (reachable on the box only) |
| `pyrotech-vision-frontend` | web UI on `0.0.0.0:5173` - every address of the box, so also `192.168.0.200` |

* Both start at every boot (`WantedBy=multi-user.target`), after the network is up
  (`After=` / `Wants=network-online.target`, as they always did), and restart after any crash
  (`Restart=always`, no start limit).
* It checks the project, the backend Python (`backend/.venv`) and Node.js 16+, writes and enables the two
  unit files, restarts both services, waits for the web UI and the API (up to 120 s), and lists the
  box's addresses with the web UI URL.
* Read-only warnings, nothing changed: an address on two ports, ufw blocking port 5173, and the network
  profile of its first version still installed (section 4).
* `./aivision.sh install` and `./aivision.sh update` write exactly the same two unit files.
* Options: `--ui-port N`, `--wait N`, `--user NAME`, `--uninstall` (removes the two services only).
* Needs `backend/.venv` and Node.js - `./aivision.sh setup` installs both, once, while the box has internet.

How the browser reaches the backend: it calls `/api` on the address it opened
(`http://192.168.0.200:5173/api/...`); the web UI passes the call to the backend on the box's own
`127.0.0.1:8000`. The web UI has no build step (plain HTML / CSS / JavaScript, no npm packages);
`server.js` serves the files as they are, with `NODE_ENV=production`.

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

Internet Connection Sharing must be off for this adapter (it forces `192.168.137.1` onto it).

---

## 3. Checklist after a reboot

| # | Where | Check | Expected |
|---|---|---|---|
| 1 | laptop | `ping 192.168.0.200` | replies |
| 2 | laptop | browser `http://192.168.0.200:5173` | console loads, cameras live |
| 3 | box | `ip -4 -br addr` | `enP2p33s0` only `192.168.0.200/24`; `enP3p49s0` `192.168.192.216/24` |
| 4 | box | `ip route get 192.168.192.10` | `dev enP3p49s0` (the camera port) |
| 5 | box | `ping -c 2 192.168.192.10` | replies |
| 6 | box | `./aivision.sh status` | both services active, API answers, cameras connected |

---

## 4. Undo the first version of setup-box.sh (18 Dec 2026, commit 341a6c0)

The first version also wrote a NetworkManager profile `pyrotech-direct` for LAN0 (192.168.0.200/24 only,
priority 100), which replaced LAN0's own profile at boot. LAN0's own profile was not edited or deleted.
If `nmcli connection show` still lists `pyrotech-direct`, delete it and restart:

```bash
sudo sh -c 'nmcli connection delete uuid 638040cb-8aad-48d4-a215-1e08aa65948b; reboot'
```

(One command on purpose: when the SSH session runs over LAN0, it may freeze after the delete; the restart
still happens.) Then run checks 3-6. Then update the services: `git pull --ff-only origin main` and
`./setup-box.sh`. If ufw was active, the first version also allowed port 5173/tcp - harmless for the
cameras; remove it with `sudo ufw delete allow 5173/tcp` if you do not want it.

---

## 5. Offline: what has to be on the box

| Part | Where | Downloaded at runtime? |
|---|---|---|
| Web UI, icons, fonts | `index.html`, `css/`, `js/`, `assets/` - no CDN, no web fonts | no |
| Web UI server | `server.js` + Node.js from the system - no npm packages | no |
| Python packages | `backend/.venv` (once: `./aivision.sh setup`; offline reinstall from `backend/wheels/linux`) | no |
| AI models | `backend/models/` in the repository | no |
| NPU runtime | `backend/npu/librknnrt.so` (once: `./aivision.sh npu setup`; offline: `--lib FILE`) | no |
| Ultralytics | offline mode by default (`YOLO_OFFLINE=1`, `YOLO_AUTOINSTALL=0`) | no |
| Object monitor, other object list | needs `mobileclip2_b.ts` (~254 MB, not shipped) in `backend/models/object_monitor/` beforehand | no |
| Object monitor name check (Grounding DINO, optional, off by default) | not shipped (~690 MB); only if copied into `backend/models/object_monitor/hf/` | no |

---

## 6. Troubleshooting

| Symptom | Likely cause - check | Fix |
|---|---|---|
| Box: `ping 192.168.192.10` → *Destination Host Unreachable* while the laptop reaches the camera; `ip route get 192.168.192.10` shows `dev enP2p33s0` | the camera address `192.168.192.216` is on both ports (`ip -4 -br addr`), and the box uses LAN0, where no camera is | take it off LAN0 (cameras on LAN1): `sudo nmcli connection modify "Ethernet connection 1" -ipv4.addresses 192.168.192.216/24` then `sudo nmcli device reapply enP2p33s0`; then checks 3-5 and `./aivision.sh restart` |
| Cameras offline, `pyrotech-direct` listed in `nmcli connection show` | the profile of the first version (section 4) | section 4 |
| Cameras offline, route and addresses right (checks 3-4) | camera / PoE power, cable on the wrong switch | check the camera switch and its cabling |
| Laptop: no ping to 192.168.0.200 | laptop address - `ipconfig` must show `192.168.0.10`; cable in LAN0 | section 2; Internet Connection Sharing off |
| Ping works, page does not load | web UI not running - `systemctl status pyrotech-vision-frontend` | `./aivision.sh restart frontend`; ufw active: `sudo ufw allow 5173/tcp` |
| Page loads, *backend not reachable* | `journalctl -u pyrotech-vision-backend -n 80`, `./aivision.sh status` | fix the cause in the log; common: incomplete `backend/.venv`, root disk full (`df -h /`) |
| `setup-box.sh`: *Backend Python not found* / *Node.js not found* | software not installed yet | with internet: `./aivision.sh setup` |
| `setup-box.sh`: *Port 5173 is already in use* | a copy started by hand (`./aivision.sh run`, `npm start`) | stop it (Ctrl+C there), run again |
| Event times wrong | the box image is set to China time (`+08:00`), and offline there is no time server | `sudo timedatectl set-timezone Asia/Kolkata`, then `./aivision.sh restart` |
| Remove the services | - | `./setup-box.sh --uninstall` (cameras, events, snapshots, network stay) |
