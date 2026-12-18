"""./setup-box.sh - one script for both services and the fixed IP 192.168.0.200 (direct cable to a laptop).

The script runs for real in a throw-away copy of the project, against stand-ins for systemctl, nmcli, ip, ss,
curl, ufw, sudo, runuser, install, node and the backend Python, and a fake /sys/class/net (AIV_UNIT_DIR,
AIV_NM_DIR, AIV_SYSFS_NET): nothing on this machine is changed. Linux with bash only.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "setup-box.sh"
AIVISION = REPO / "aivision.sh"
UUID = "638040cb-8aad-48d4-a215-1e08aa65948b"
MARKER = "# Managed by PYROTECH VISION scripts/debian/install-services.sh"
BACKEND, FRONTEND = "pyrotech-vision-backend.service", "pyrotech-vision-frontend.service"

STUBS = {
    "nmcli": r'''#!/usr/bin/env bash
echo "nmcli $*" >> "$STUB_LOG"
case "$*" in
  "-t -f DEVICE,TYPE,STATE,CONNECTION device status") cat "$STUB_DIR/devices" ;;
  "-t -f UUID,NAME connection show") cat "$STUB_DIR/connections" 2>/dev/null || true ;;
  "-t -f UUID connection show") cut -d: -f1 "$STUB_DIR/connections" 2>/dev/null || true ;;
  "connection up uuid "*)
    dev="${@: -1}"
    addr="$(sed -n 's/^address1=//p' "$AIV_NM_DIR/pyrotech-direct.nmconnection")"
    sed -i "/^9: $dev /d" "$STUB_DIR/addrs"
    echo "9: $dev    inet $addr brd 0.0.0.0 scope global noprefixroute $dev" >> "$STUB_DIR/addrs"
    sed -i "s/^$dev:ethernet:.*/$dev:ethernet:connected:pyrotech-direct/" "$STUB_DIR/devices" ;;
esac
exit 0
''',
    "ip": r'''#!/usr/bin/env bash
echo "ip $*" >> "$STUB_LOG"
if [[ "$1 $2 $3 $4" == "-4 -o addr show" ]]; then
  if [[ "${5:-}" == "dev" ]]; then grep -E "^[0-9]+: $6 " "$STUB_DIR/addrs" || true; else cat "$STUB_DIR/addrs"; fi
elif [[ "$1 $2" == "route get" ]]; then
  echo "$3 dev $(cat "$STUB_DIR/route_dev") src 192.168.137.108 uid 1000"
fi
''',
    "systemctl": r'''#!/usr/bin/env bash
echo "systemctl $*" >> "$STUB_LOG"
case "$1" in
  is-active) if [[ "$*" == *NetworkManager* ]]; then [[ -f "$STUB_DIR/nm_running" ]]; else echo active; fi ;;
  is-enabled) echo enabled ;;
  *) exit 0 ;;
esac
''',
    "curl": r'''#!/usr/bin/env bash
url="${@: -1}"; echo "curl $url" >> "$STUB_LOG"
code="$(awk -v u="$url" '$1 == u {print $2}' "$STUB_DIR/http")"; printf '%s' "${code:-000}"
''',
    "ufw": r'''#!/usr/bin/env bash
echo "ufw $*" >> "$STUB_LOG"
if [[ "$1" == status ]]; then
  if [[ -f "$STUB_DIR/ufw_active" ]]; then echo "Status: active"; cat "$STUB_DIR/ufw_rules" 2>/dev/null; else echo "Status: inactive"; fi
fi
''',
    "ss": '#!/usr/bin/env bash\nexit 0\n',                           # no port in use
    "systemd-analyze": '#!/usr/bin/env bash\nexit 0\n',
    "sudo": '#!/usr/bin/env bash\nwhile [[ "${1:-}" == -* ]]; do case "$1" in -u) shift 2 ;; --) shift; break ;; *) shift ;; esac; done\nexec "$@"\n',
    "runuser": '#!/usr/bin/env bash\nwhile [[ "$1" != "--" ]]; do shift; done; shift\nexec "$@"\n',
    "node": '#!/usr/bin/env bash\ncase "$1" in -p) echo 20 ;; -v) echo v20.11.1 ;; esac\n',
    # install -m MODE -o root -g root SRC DEST: copy + mode (the owner needs root on a real box)
    "install": r'''#!/usr/bin/env bash
echo "install $*" >> "$STUB_LOG"
mode=""; args=()
while (($#)); do case "$1" in -m) mode="$2"; shift 2 ;; -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac; done
cp "${args[0]}" "${args[1]}" && chmod "$mode" "${args[1]}"
''',
}


def heredoc(text, var):
    m = re.search(r'^cat > "\$' + var + r'" <<EOF\n(.*?)\nEOF$', text, re.S | re.M)
    return m.group(1) if m else None


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "bash on Linux only")
class SetupBoxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aiv-setup-box-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.bin, self.stub = self.tmp / "repo", self.tmp / "bin", self.tmp / "stub"
        self.units, self.nm, self.net = self.tmp / "units", self.tmp / "nm", self.tmp / "net"
        for d in (self.bin, self.stub, self.units, self.nm, self.net, self.repo / "backend" / ".venv" / "bin"):
            d.mkdir(parents=True)
        for f in ("backend/main.py", "server.js", "index.html"):
            (self.repo / f).write_text("")
        self.exe(self.repo / "backend/.venv/bin/python", '#!/bin/sh\n[ "$1" = "-V" ] && echo "Python 3.13.1"\nexit 0\n')
        shutil.copy(SCRIPT, self.repo / "setup-box.sh")
        for name, body in STUBS.items():
            self.exe(self.bin / name, body)
        (self.stub / "nm_running").write_text("")
        (self.stub / "route_dev").write_text("wlan0")
        # the camera port is in use, the laptop cable is in the free port; a Docker veth is not a port
        self.devices("enP2p33s0:ethernet:connected:Wired connection 1", "enP3p49s0:ethernet:connecting (getting IP configuration):Wired connection 2",
                     "wlan0:wifi:connected:Hotspot", "veth12ab:ethernet:connected (externally):veth12ab", "lo:loopback:unmanaged:--")
        self.link(enP2p33s0=1, enP3p49s0=1)
        (self.net / "veth12ab").mkdir()
        (self.net / "veth12ab" / "carrier").write_text("1\n")                       # no "device" link: virtual
        self.addrs("2: wlan0    inet 192.168.137.108/24 brd 192.168.137.255 scope global dynamic wlan0",
                   "3: enP2p33s0    inet 192.168.1.50/24 brd 192.168.1.255 scope global enP2p33s0")
        self.http(**{"http://127.0.0.1:5173/": 200, "http://127.0.0.1:5173/api/system/health": 200, "http://192.168.0.200:5173/": 200})

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def exe(path, body):
        path.write_text(body)
        path.chmod(0o755)

    def devices(self, *lines):
        (self.stub / "devices").write_text("".join(f"{line}\n" for line in lines))

    def addrs(self, *lines):
        (self.stub / "addrs").write_text("".join(f"{line}\n" for line in lines))

    def http(self, **codes):
        (self.stub / "http").write_text("".join(f"{u} {c}\n" for u, c in codes.items()))

    def link(self, **ports):
        for port, up in ports.items():
            (self.net / port / "device").mkdir(parents=True, exist_ok=True)
            (self.net / port / "carrier").write_text(f"{up}\n")

    def run_script(self, *args, ssh=None, user="nobody"):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", STUB_DIR=str(self.stub),
                   STUB_LOG=str(self.stub / "log"), AIV_UNIT_DIR=str(self.units), AIV_NM_DIR=str(self.nm),
                   AIV_SYSFS_NET=str(self.net))
        for k in ("SSH_CONNECTION", "AIV_RKNN_SOC", "PORT", "AIV_PORT", "AIV_PYTHON"):
            env.pop(k, None)
        if ssh:
            env["SSH_CONNECTION"] = ssh
        cmd = ["bash", str(self.repo / "setup-box.sh"), *args, "--wait", "3"] + (["--user", user] if user else [])
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, re.sub(r"\x1b\[[0-9;]*m", "", r.stdout + r.stderr)

    def log(self):
        p = self.stub / "log"
        return p.read_text() if p.exists() else ""

    def unit(self, name):
        p = self.units / name
        return p.read_text() if p.exists() else None

    def profile(self):
        p = self.nm / "pyrotech-direct.nmconnection"
        return p.read_text() if p.exists() else None

    def assertNothingWritten(self):
        self.assertEqual(sorted(os.listdir(self.units)), [])
        self.assertIsNone(self.profile())
        self.assertNotIn("systemctl restart", self.log())

    # ---------------------------------------------------------------- tests
    def test_one_run_installs_services_and_fixed_ip_on_the_laptop_port(self):
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        back, front = self.unit(BACKEND), self.unit(FRONTEND)
        for text in (back, front):
            self.assertIn(MARKER, text)
            for line in ("User=nobody", "After=network.target", "Restart=always", "StartLimitIntervalSec=0", "WantedBy=multi-user.target"):
                self.assertIn(f"\n{line}\n", text)
            self.assertNotIn("network-online", text.replace("no wait for network-online.target", ""))
        self.assertIn(f'ExecStart="{self.repo}/backend/.venv/bin/python" "{self.repo}/backend/main.py"', back)
        self.assertIn("Environment=AIV_HOST=127.0.0.1\n", back)
        for line in ("Environment=HOST=0.0.0.0", "Environment=PORT=5173", "Environment=BACKEND_URL=http://127.0.0.1:8000/api", "Environment=NODE_ENV=production"):
            self.assertIn(line + "\n", front)
        for name in (BACKEND, FRONTEND):
            self.assertEqual(stat.S_IMODE((self.units / name).stat().st_mode), 0o644)
        log = self.log()
        self.assertIn(f"systemctl enable {BACKEND} {FRONTEND}", log)
        self.assertLess(log.index(f"systemctl restart {BACKEND}"), log.index(f"systemctl restart {FRONTEND}"))
        prof = self.profile()
        for line in ("interface-name=enP3p49s0", "address1=192.168.0.200/24", f"uuid={UUID}", "method=manual", "never-default=true"):
            self.assertIn(f"\n{line}\n", prof)
        self.assertNotIn("gateway", prof.split("[connection]")[1])
        self.assertEqual(stat.S_IMODE((self.nm / "pyrotech-direct.nmconnection").stat().st_mode), 0o600)
        self.assertLess(log.index("nmcli connection reload"), log.index(f"nmcli connection up uuid {UUID} ifname enP3p49s0"))
        self.assertNotIn("ifname enP2p33s0", log)                       # the camera port is left alone
        self.assertNotIn("veth12ab", out)                               # virtual ports are not offered
        self.assertIn("curl http://192.168.0.200:5173/", log)
        self.assertIn("IP 192.168.0.10   subnet mask 255.255.255.0", out)
        self.assertIn("Then open:                  http://192.168.0.200:5173", out)

    def test_free_port_without_cable_gets_the_address_for_later(self):
        self.link(enP3p49s0=0)
        self.devices("enP2p33s0:ethernet:connected:Wired connection 1", "enP3p49s0:ethernet:unavailable:--")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertIn("\ninterface-name=enP3p49s0\n", self.profile())
        self.assertNotIn("connection up", self.log())
        self.assertIn("the address comes up by itself when the laptop is connected", out)

    def test_no_free_port_changes_nothing(self):
        self.addrs("3: enP2p33s0    inet 192.168.1.50/24 brd 192.168.1.255 scope global enP2p33s0",
                   "4: enP3p49s0    inet 10.0.0.5/24 brd 10.0.0.255 scope global enP3p49s0")
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("No free Ethernet port for the laptop", out)
        self.assertNothingWritten()
        self.addrs("2: wlan0    inet 192.168.137.108/24 brd 192.168.137.255 scope global dynamic wlan0")
        self.link(enP2p33s0=0, enP3p49s0=0)                             # two free ports, cable in neither
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("Several free ports (enP2p33s0 enP3p49s0) and no cable in any of them", out)
        self.link(enP2p33s0=1, enP3p49s0=1)                             # cables in both free ports
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("Cables are plugged into more than one free port (enP2p33s0 enP3p49s0)", out)
        self.assertNothingWritten()

    def test_port_in_use_is_only_taken_with_force(self):
        code, out = self.run_script("--iface", "enP2p33s0")
        self.assertNotEqual(code, 0)
        self.assertIn("enP2p33s0 is in use (192.168.1.50/24, profile 'Wired connection 1')", out)
        self.assertNothingWritten()
        code, out = self.run_script("--iface", "enP2p33s0", "--force")
        self.assertEqual(code, 0, out)
        self.assertIn("\ninterface-name=enP2p33s0\n", self.profile())
        code, out = self.run_script("--iface", "wlan0")
        self.assertNotEqual(code, 0)
        self.assertIn("wlan0 is not an Ethernet port of this box", out)

    def test_same_network_elsewhere_is_refused_before_any_change(self):
        self.addrs("2: wlan0    inet 192.168.0.55/24 brd 192.168.0.255 scope global dynamic wlan0",
                   "3: enP2p33s0    inet 192.168.1.50/24 brd 192.168.1.255 scope global enP2p33s0")
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("wlan0 has 192.168.0.55/24 - the same network as 192.168.0.200/24", out)
        self.assertNothingWritten()
        code, out = self.run_script("--force")
        self.assertEqual(code, 0, out)
        self.assertIn("\naddress1=192.168.0.200/24\n", self.profile())

    def test_ssh_session_is_not_cut_without_now(self):
        (self.stub / "route_dev").write_text("enP3p49s0")
        ssh = "192.168.137.1 50322 192.168.137.108 22"
        code, out = self.run_script(ssh=ssh)
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(self.profile())
        self.assertNotIn("connection up", self.log())
        self.assertIn("this SSH session would be cut by switching enP3p49s0 now", out)
        code, out = self.run_script("--now", ssh=ssh)
        self.assertEqual(code, 0, out)
        self.assertIn(f"nmcli connection up uuid {UUID} ifname enP3p49s0", self.log())

    def test_rerun_keeps_the_active_profile_untouched(self):
        self.devices("enP2p33s0:ethernet:connected:Wired connection 1", "enP3p49s0:ethernet:connected:pyrotech-direct")
        self.addrs("3: enP2p33s0    inet 192.168.1.50/24 brd 192.168.1.255 scope global enP2p33s0",
                   "9: enP3p49s0    inet 192.168.0.200/24 brd 192.168.0.255 scope global noprefixroute enP3p49s0")
        (self.stub / "connections").write_text(f"{UUID}:pyrotech-direct\naaaa-old:pyrotech-direct\n")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertIn("enP3p49s0 already has 192.168.0.200/24", out)
        self.assertNotIn("connection up", self.log())
        self.assertIn("nmcli connection delete uuid aaaa-old", self.log())   # a hand-made duplicate goes
        self.assertNotIn(f"connection delete uuid {UUID}", self.log())

    def test_no_network_installs_services_only(self):
        code, out = self.run_script("--no-network")
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(self.unit(BACKEND))
        self.assertIsNone(self.profile())
        self.assertNotIn("nmcli", self.log())

    def test_backend_not_answering_is_reported_and_installation_kept(self):
        self.http(**{"http://127.0.0.1:5173/": 200, "http://192.168.0.200:5173/": 200})
        code, out = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] backend API does not answer after 3 s", out)
        self.assertIsNotNone(self.unit(FRONTEND))
        self.assertIsNotNone(self.profile())

    def test_active_firewall_gets_exactly_the_web_ui_port(self):
        (self.stub / "ufw_active").write_text("")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertIn("ufw allow 5173/tcp comment PYROTECH VISION web UI", self.log())
        (self.stub / "log").unlink()
        (self.stub / "ufw_rules").write_text("5173/tcp                   ALLOW       Anywhere\n")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertNotIn("ufw allow", self.log())

    def test_foreign_unit_file_is_never_overwritten(self):
        (self.units / FRONTEND).write_text("[Service]\nExecStart=/bin/true\n")
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("was not written by these scripts - not overwritten", out)
        self.assertEqual((self.units / FRONTEND).read_text(), "[Service]\nExecStart=/bin/true\n")
        self.assertIsNone(self.unit(BACKEND))
        self.assertIsNone(self.profile())

    def test_uninstall_removes_only_its_own_files(self):
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        (self.stub / "connections").write_text(f"{UUID}:pyrotech-direct\n")
        (self.units / FRONTEND).write_text("[Service]\nExecStart=/bin/true\n")        # replaced by someone else
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.unit(BACKEND))
        self.assertIsNotNone(self.unit(FRONTEND))
        self.assertIn(f"systemctl disable --now {BACKEND}", self.log())
        self.assertNotIn(f"disable --now {FRONTEND}", self.log())
        self.assertIn(f"nmcli connection delete uuid {UUID}", self.log())

    def test_services_never_run_as_root(self):
        if self.repo.stat().st_uid != 0:
            self.skipTest("needs a project copy owned by root (tests running as root)")
        code, out = self.run_script(user=None)                          # no --user: the folder's owner, root here
        self.assertNotEqual(code, 0)
        self.assertIn("the services must not run as root", out)
        self.assertNothingWritten()

    def test_addresses(self):
        self.http(**{"http://127.0.0.1:5173/": 200, "http://127.0.0.1:5173/api/system/health": 200,
                     "http://10.10.0.200:5173/": 200, "http://172.16.5.1:5173/": 200})
        code, out = self.run_script("--address", "10.10.0.200/24")
        self.assertEqual(code, 0, out)
        self.assertIn("\naddress1=10.10.0.200/24\n", self.profile())
        self.assertIn("IP 10.10.0.10   subnet mask 255.255.255.0", out)
        code, out = self.run_script("--address", "172.16.5.1/30")      # tiny network: the laptop gets the other host
        self.assertEqual(code, 0, out)
        self.assertIn("IP 172.16.5.2   subnet mask 255.255.255.252", out)
        for bad in ("192.168.0.200", "192.168.0.256/24", "192.168.0.200/31", "192.168.0.200/7", "x", "192.168.000.200/24"):
            code, out = self.run_script("--address", bad)
            self.assertNotEqual(code, 0, bad)
            self.assertIn("--address must be an IPv4 address with its prefix", out, bad)
        for bad in ("192.168.0.0/24", "192.168.0.255/24"):
            code, out = self.run_script("--address", bad)
            self.assertIn("is the network or broadcast address", out, bad)
        for bad in ("127.0.0.5/8", "169.254.3.4/16", "224.0.0.9/24"):
            code, out = self.run_script("--address", bad)
            self.assertIn("cannot be used on a cable", out, bad)

    def test_networkmanager_must_run(self):
        (self.stub / "nm_running").unlink()
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("NetworkManager is not running", out)
        self.assertNothingWritten()


class SetupBoxFilesTests(unittest.TestCase):
    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_both_scripts_write_the_same_unit_files(self):
        """./aivision.sh install / update and ./setup-box.sh must never fight over the two units."""
        a, s = AIVISION.read_text(), SCRIPT.read_text()
        for var in ("BACKEND_FILE", "FRONTEND_FILE"):
            self.assertIsNotNone(heredoc(a, var), var)
            self.assertEqual(heredoc(a, var), heredoc(s, var), f"{var}: unit templates differ between aivision.sh and setup-box.sh")
        self.assertIn(f'MARKER="{MARKER}"', a)
        self.assertIn(f'MARKER="{MARKER}"', s)


if __name__ == "__main__":
    unittest.main()
