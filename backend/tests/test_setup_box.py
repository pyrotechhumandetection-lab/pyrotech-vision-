"""./setup-box.sh - the backend and web UI services, nothing else.

The script runs for real in a throw-away copy of the project, against stand-ins for systemctl, nmcli, ip, ss,
curl, ufw, sudo, runuser, install, node and the backend Python (AIV_UNIT_DIR): nothing on this machine is
changed. Every command the script runs is logged, so the tests can prove it never touches the network.
Linux with bash only.

Background (18 Dec 2026): the first version of the script also wrote a NetworkManager profile for the box's
LAN0, which already carried 192.168.0.200 together with the camera-switch address 192.168.192.216. At the next
boot that profile replaced LAN0's own profile and the camera address was gone - the cameras stopped.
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
OLD_UUID = "638040cb-8aad-48d4-a215-1e08aa65948b"
MARKER = "# Managed by PYROTECH VISION scripts/debian/install-services.sh"
BACKEND, FRONTEND = "pyrotech-vision-backend.service", "pyrotech-vision-frontend.service"

STUBS = {
    "nmcli": r'''#!/usr/bin/env bash
echo "nmcli $*" >> "$STUB_LOG"
case "$*" in
  "-t -f DEVICE,TYPE,STATE,CONNECTION device status") cat "$STUB_DIR/devices" ;;
  "-t -f UUID,NAME connection show") cat "$STUB_DIR/connections" ;;
  "-t -f UUID connection show") cut -d: -f1 "$STUB_DIR/connections" ;;
esac
exit 0
''',
    "ip": r'''#!/usr/bin/env bash
echo "ip $*" >> "$STUB_LOG"
if [[ "$1 $2 $3 $4" == "-4 -o addr show" ]]; then
  if [[ "${5:-}" == "dev" ]]; then grep -E "^[0-9]+: $6 " "$STUB_DIR/addrs" || true; else cat "$STUB_DIR/addrs"; fi
elif [[ "$1 $2" == "route get" ]]; then
  echo "$3 dev wlan0 src 192.168.137.108 uid 1000"
fi
''',
    "systemctl": r'''#!/usr/bin/env bash
echo "systemctl $*" >> "$STUB_LOG"
case "$1" in
  is-active) if [[ "$*" == *NetworkManager* ]]; then exit 0; else echo active; fi ;;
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
    script = SCRIPT            # the regression check below runs the same tests against another version

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aiv-setup-box-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.bin, self.stub, self.units = self.tmp / "repo", self.tmp / "bin", self.tmp / "stub", self.tmp / "units"
        for d in (self.bin, self.stub, self.units, self.repo / "backend" / ".venv" / "bin"):
            d.mkdir(parents=True)
        for f in ("backend/main.py", "server.js", "index.html"):
            (self.repo / f).write_text("")
        self.exe(self.repo / "backend/.venv/bin/python", '#!/bin/sh\n[ "$1" = "-V" ] && echo "Python 3.13.1"\nexit 0\n')
        shutil.copy(self.script, self.repo / "setup-box.sh")
        for name, body in STUBS.items():
            self.exe(self.bin / name, body)
        # the AI box as it is: LAN0 carries 192.168.0.200 AND the camera-switch address from its own profile
        (self.stub / "devices").write_text("enP2p33s0:ethernet:connected:Ethernet connection 1\n"
                                           "enP3p49s0:ethernet:connected:Ethernet connection 2\nwlan0:wifi:connected:Hotspot\n")
        (self.stub / "connections").write_text("11111111-aaaa-4bbb-8ccc-000000000001:Ethernet connection 1\n"
                                               "22222222-aaaa-4bbb-8ccc-000000000002:Ethernet connection 2\n"
                                               "33333333-aaaa-4bbb-8ccc-000000000003:Hotspot\n")
        (self.stub / "addrs").write_text(
            "2: enP2p33s0    inet 192.168.0.200/24 brd 192.168.0.255 scope global noprefixroute enP2p33s0\n"
            "2: enP2p33s0    inet 192.168.192.216/24 brd 192.168.192.255 scope global noprefixroute enP2p33s0\n"
            "3: enP3p49s0    inet 192.168.150.1/24 brd 192.168.150.255 scope global noprefixroute enP3p49s0\n"
            "4: wlan0    inet 192.168.137.108/24 brd 192.168.137.255 scope global dynamic wlan0\n"
            "5: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n")
        self.http(**{"http://127.0.0.1:5173/": 200, "http://127.0.0.1:5173/api/system/health": 200,
                     "http://192.168.0.200:5173/": 200})
        # only the first version reads these two (fake /sys/class/net and NetworkManager profile folder)
        self.nm, self.net = self.tmp / "nm", self.tmp / "net"
        self.nm.mkdir()
        for port in ("enP2p33s0", "enP3p49s0"):
            (self.net / port / "device").mkdir(parents=True)
            (self.net / port / "carrier").write_text("1\n")

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def exe(path, body):
        path.write_text(body)
        path.chmod(0o755)

    def http(self, **codes):
        (self.stub / "http").write_text("".join(f"{u} {c}\n" for u, c in codes.items()))

    def run_script(self, *args, user="nobody"):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", STUB_DIR=str(self.stub),
                   STUB_LOG=str(self.stub / "log"), AIV_UNIT_DIR=str(self.units),
                   AIV_NM_DIR=str(self.nm), AIV_SYSFS_NET=str(self.net))   # only the first version used these
        for k in ("SSH_CONNECTION", "AIV_RKNN_SOC", "PORT", "AIV_PORT", "AIV_PYTHON"):
            env.pop(k, None)
        cmd = ["bash", str(self.repo / "setup-box.sh"), *args, "--wait", "3"] + (["--user", user] if user else [])
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, re.sub(r"\x1b\[[0-9;]*m", "", r.stdout + r.stderr)

    def log(self):
        p = self.stub / "log"
        return p.read_text() if p.exists() else ""

    def unit(self, name):
        p = self.units / name
        return p.read_text() if p.exists() else None

    def assertNetworkUntouched(self):
        """Only these read-only commands may touch network tools; files are written to the unit folder only."""
        allowed = {"nmcli -t -f UUID connection show", "ip -4 -o addr show", "ufw status"}
        for line in self.log().splitlines():
            tool = line.split(" ", 1)[0]
            if tool in ("nmcli", "ip", "ufw"):
                self.assertIn(line, allowed, "network command run by the script")
            if tool == "install":
                self.assertTrue(line.split()[-1].startswith(str(self.units) + "/"), line)
        self.assertEqual(list(self.nm.iterdir()), [], "a network profile was written")

    # ---------------------------------------------------------------- tests
    def test_services_installed_and_network_left_alone(self):
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertNetworkUntouched()
        back, front = self.unit(BACKEND), self.unit(FRONTEND)
        for text in (back, front):
            self.assertIn(MARKER, text)
            for line in ("User=nobody", "After=network-online.target", "Wants=network-online.target",
                         "Restart=always", "StartLimitIntervalSec=0", "WantedBy=multi-user.target"):
                self.assertIn(f"\n{line}\n", text)
        self.assertIn(f'ExecStart="{self.repo}/backend/.venv/bin/python" "{self.repo}/backend/main.py"', back)
        self.assertIn("\nEnvironment=AIV_HOST=127.0.0.1\n", back)
        for line in ("Environment=HOST=0.0.0.0", "Environment=PORT=5173", "Environment=BACKEND_URL=http://127.0.0.1:8000/api",
                     "Environment=NODE_ENV=production"):
            self.assertIn(f"\n{line}\n", front)
        for name in (BACKEND, FRONTEND):
            self.assertEqual(stat.S_IMODE((self.units / name).stat().st_mode), 0o644)
        log = self.log()
        self.assertIn(f"systemctl enable {BACKEND} {FRONTEND}", log)
        self.assertLess(log.index(f"systemctl restart {BACKEND}"), log.index(f"systemctl restart {FRONTEND}"))
        self.assertIn("the network was not changed", out)
        self.assertIn("http://192.168.0.200:5173", out)                  # LAN0's own address, as before
        self.assertIn("http://192.168.192.216:5173", out)
        self.assertNotIn("172.17.0.1", out)                               # Docker's bridge is not offered
        self.assertNotIn("is on two ports", out)

    def test_profile_of_the_first_version_is_reported_not_changed(self):
        with open(self.stub / "connections", "a") as f:
            f.write(f"{OLD_UUID}:pyrotech-direct\n")
        code, out = self.run_script()
        self.assertEqual(code, 1, out)                                    # the cameras would stop at the next boot
        self.assertNetworkUntouched()
        self.assertIn("'pyrotech-direct' from the first version of this script is still installed", out)
        self.assertIn(f"sudo sh -c 'nmcli connection delete uuid {OLD_UUID}; reboot'", out)
        self.assertIsNotNone(self.unit(BACKEND))                          # the services are set up all the same

    def test_same_address_on_two_ports_is_reported_not_changed(self):
        # 18 Dec 2026 on the AI box: cameras on LAN1, but the camera address also on LAN0 -> route via LAN0
        (self.stub / "addrs").write_text(
            "2: enP2p33s0    inet 192.168.0.200/24 brd 192.168.0.255 scope global noprefixroute enP2p33s0\n"
            "2: enP2p33s0    inet 192.168.192.216/24 brd 192.168.192.255 scope global noprefixroute enP2p33s0\n"
            "3: enP3p49s0    inet 192.168.192.216/24 brd 192.168.192.255 scope global noprefixroute enP3p49s0\n")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertNetworkUntouched()
        self.assertIn("192.168.192.216 is on two ports, enP2p33s0 and enP3p49s0", out)
        self.assertEqual(out.count("is on two ports"), 1)

    def test_firewall_is_only_reported(self):
        (self.stub / "ufw_active").write_text("")
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertNetworkUntouched()
        self.assertIn("ufw is active and does not allow port 5173", out)
        (self.stub / "ufw_rules").write_text("5173/tcp                   ALLOW       Anywhere\n")
        code, out = self.run_script()
        self.assertNotIn("does not allow port 5173", out)

    def test_backend_not_answering_is_reported(self):
        self.http(**{"http://127.0.0.1:5173/": 200})
        code, out = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] backend API does not answer after 3 s", out)
        self.assertIsNotNone(self.unit(FRONTEND))
        self.assertNetworkUntouched()

    def test_foreign_unit_file_is_never_overwritten(self):
        (self.units / FRONTEND).write_text("[Service]\nExecStart=/bin/true\n")
        code, out = self.run_script()
        self.assertNotEqual(code, 0)
        self.assertIn("was not written by these scripts - not overwritten", out)
        self.assertEqual((self.units / FRONTEND).read_text(), "[Service]\nExecStart=/bin/true\n")
        self.assertIsNone(self.unit(BACKEND))

    def test_services_never_run_as_root(self):
        if self.repo.stat().st_uid != 0:
            self.skipTest("needs a project copy owned by root (tests running as root)")
        code, out = self.run_script(user=None)                          # no --user: the folder's owner, root here
        self.assertNotEqual(code, 0)
        self.assertIn("the services must not run as root", out)
        self.assertIsNone(self.unit(BACKEND))

    def test_uninstall_removes_only_the_two_services(self):
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        (self.units / FRONTEND).write_text("[Service]\nExecStart=/bin/true\n")        # replaced by someone else
        with open(self.stub / "connections", "a") as f:
            f.write(f"{OLD_UUID}:pyrotech-direct\n")
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.unit(BACKEND))
        self.assertIsNotNone(self.unit(FRONTEND))
        self.assertIn(f"systemctl disable --now {BACKEND}", self.log())
        self.assertNotIn(f"disable --now {FRONTEND}", self.log())
        self.assertNetworkUntouched()
        self.assertIn(f"nmcli connection delete uuid {OLD_UUID}", out)    # told how, not done


class FirstVersionRegression(unittest.TestCase):
    """The incident test must fail on the first version (commit 341a6c0) - it touched LAN0."""

    def test_first_version_took_over_lan0_and_this_one_does_not(self):
        try:
            old = subprocess.run(["git", "-C", str(REPO), "show", "341a6c0:setup-box.sh"], capture_output=True, text=True, timeout=30)
        except OSError:
            self.skipTest("git not available")
        if old.returncode != 0:
            self.skipTest("commit 341a6c0 not in this clone")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "setup-box.sh"
            path.write_text(old.stdout)
            t = type("Old", (SetupBoxTests,), {"script": path})("test_services_installed_and_network_left_alone")
            t.setUp()
            try:
                code, out = t.run_script()
                # the incident: LAN0 already had 192.168.0.200, so the first version took it as "its" port and
                # wrote a profile for it with ONLY 192.168.0.200 and a higher priority - no camera address
                self.assertIn("keeping the existing pyrotech-direct profile on enP2p33s0", out)
                prof = (t.nm / "pyrotech-direct.nmconnection").read_text()
                self.assertIn("\ninterface-name=enP2p33s0\n", prof)
                self.assertIn("\naddress1=192.168.0.200/24\n", prof)
                self.assertIn("\nautoconnect-priority=100\n", prof)
                self.assertNotIn("192.168.192.216", prof.split("[connection]")[1])
                self.assertIn("nmcli connection reload", t.log())
            finally:
                t.doCleanups()
        new = SetupBoxTests("test_services_installed_and_network_left_alone")
        new.setUp()
        try:
            code, out = new.run_script()
            self.assertEqual(code, 0, out)
            new.assertNetworkUntouched()
        finally:
            new.doCleanups()


class SetupBoxFilesTests(unittest.TestCase):
    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_script_contains_no_network_command(self):
        text = "\n".join(l for l in SCRIPT.read_text().splitlines() if not l.lstrip().startswith("#"))
        text = text.replace("sudo sh -c 'nmcli connection delete uuid $OLD_PROFILE_UUID; reboot'", "")    # printed advice
        text = text.replace("Run: sudo ufw allow $UI_PORT/tcp", "")
        for pat in (r"nmcli\s+(c|con|connection)\s+(up|down|add|mod|modify|delete|reload|import|load)\b",
                    r"nmcli\s+(d|dev|device)\s+(connect|disconnect|set|modify|reapply)\b",
                    r"\bip\s+(addr|address|link|route|rule)\s+(add|del|delete|set|change|replace|flush)\b",
                    r"\bufw\"?\s+(allow|deny|delete|enable|disable|reset)\b", r"system-connections", r"/etc/network",
                    r"\bnetplan\b", r"\bifup\b", r"\bifdown\b", r"\bdhclient\b", r"\biptables\b", r"\bnft\b"):
            self.assertIsNone(re.search(pat, text), pat)

    def test_both_scripts_write_the_same_unit_files(self):
        """./aivision.sh install / update and ./setup-box.sh must never fight over the two units."""
        a, s = AIVISION.read_text(), SCRIPT.read_text()
        for var in ("BACKEND_FILE", "FRONTEND_FILE"):
            self.assertIsNotNone(heredoc(a, var), var)
            self.assertEqual(heredoc(a, var), heredoc(s, var), f"{var}: unit templates differ between aivision.sh and setup-box.sh")
            self.assertIn("After=network-online.target\nWants=network-online.target", heredoc(s, var))
        self.assertIn(f'MARKER="{MARKER}"', a)
        self.assertIn(f'MARKER="{MARKER}"', s)


if __name__ == "__main__":
    unittest.main()
