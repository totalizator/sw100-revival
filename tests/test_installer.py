"""Runs the installer with a temporary folder as the system and stand-ins for systemd. Changes nothing on this machine."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "installer", "sw100-revival")
STUBS = {
    "systemctl": 'echo "$*" >> "$STUB/calls"; case "$1" in show) cat "$STUB/pid" 2>/dev/null || echo 0;; '
    'is-active) cat "$STUB/active" 2>/dev/null || echo inactive;; esac',
    "journalctl": 'cat "$STUB/journal" 2>/dev/null',
    "ss": 'case "$*" in *":123"*) cat "$STUB/udp123" 2>/dev/null;; *) case "$*" in *":$(cat "$STUB/tcp" 2>/dev/null)") echo LISTEN;; esac;; esac; true',
    "pgrep": 'cat "$STUB/players" 2>/dev/null',
    "timeout": 'echo "timeout $*" >> "$STUB/calls"; [ ! -e "$STUB/offline" ]',
    "ufw": 'cat "$STUB/ufw" 2>/dev/null',
    "sleep": "true",
    "ffmpeg": "true",
    "ed": 'sed -i "s/^MAX_VOLUME=.*/MAX_VOLUME=$NEW/" "$1"',
}
ALONE = "MODE=standalone", "ADAPTER_IP=192.0.2.10"
LYRION = "MODE=lyrion", "ADAPTER_IP=192.0.2.10", "LYRION_HOST=192.0.2.20"


class Installer(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.bin, self.sys, self.data = (self.d + x for x in ("/bin", "/sys", "/data"))
        for x in (self.bin, self.sys, self.data):
            os.mkdir(x)
        for name, body in STUBS.items():
            with open(f"{self.bin}/{name}", "w") as f:
                f.write("#!/bin/bash\n" + body + "\n")
            os.chmod(f"{self.bin}/{name}", 0o755)
        self.put("journal", "SW100M: ready for DLNA apps on 192.0.2.5:49494\nweb page: http://192.0.2.5:49494/\nconnected to Lyrion at 192.0.2.20\n")
        self.app, self.settings = self.sys + "/opt/sw100-revival", self.sys + "/etc/sw100-revival.conf"
        self.installed = self.app + "/installer/sw100-revival"

    def put(self, name, text):
        with open(f"{self.data}/{name}", "w") as f:
            f.write(text)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def run_it(self, *args, ok=True, tool=TOOL, **env):
        env = {**os.environ, "PATH": self.bin + ":" + os.environ["PATH"], "STUB": self.data, "SW100_WAIT": "2", "SW100_ROOT": self.sys, **env}
        r = subprocess.run(["bash", tool, *args], capture_output=True, text=True, cwd=self.d, timeout=30, env=env)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def conf(self):
        return dict(x.split("=", 1) for x in self.read(self.settings).splitlines() if x and x[0] != "#")

    def files(self, folder=None):
        folder = folder or self.sys
        return sorted(os.path.relpath(os.path.join(p, f), folder) for p, _, fs in os.walk(folder) for f in fs)

    def test_install_update_and_remove(self):
        out = self.run_it("install", *ALONE, "WEB=yes")
        self.assertIn("Web page: http://192.0.2.5:49494/", out)
        self.assertEqual(os.readlink(self.sys + "/usr/local/bin/sw100-revival"), "/opt/sw100-revival/installer/sw100-revival")
        program = [f for f in self.files(ROOT + "/sw100_revival") if "__pycache__" not in f]
        self.assertEqual(self.files(self.app + "/sw100_revival"), program)
        for f in program:
            self.assertEqual(self.read(f"{self.app}/sw100_revival/{f}"), self.read(f"{ROOT}/sw100_revival/{f}"))
        open(self.app + "/sw100_revival/old.py", "w").close()  # from an older version
        self.run_it("set", "MAX_VOLUME=40", "NAME=Living Room", tool=self.installed)
        self.run_it("install")  # an update keeps the settings
        c = self.conf()
        self.assertEqual((c["MODE"], c["MAX_VOLUME"], c["NAME"], c["WEB"]), ("standalone", "40", "Living Room", "yes"))
        self.assertNotIn("old.py", self.files(self.app + "/sw100_revival"))
        self.run_it("install", tool=self.installed)
        self.run_it("remove", tool=self.installed)
        self.assertEqual(self.files(), [])
        calls = self.read(self.data + "/calls")
        self.assertIn("disable --now sw100-revival", calls)
        self.assertRegex(calls, r"(?s)disable --now.*free --ours --adapter 192\.0\.2\.10 --state \S+/var/lib/sw100-revival\n")

    def test_remove_says_if_the_adapter_may_be_stuck(self):
        self.run_it("install", *ALONE)
        self.put("offline", "")
        self.assertIn("free 192.0.2.10", self.run_it("remove", tool=self.installed))
        self.assertEqual(self.files(), [])

    def test_mode_and_address_must_be_chosen(self):
        self.assertIn("MODE=standalone", self.run_it("install", ok=False))
        self.assertIn("find", self.run_it("install", "MODE=standalone", ok=False))
        self.assertEqual(self.files(), [])

    def test_lyrion_mode(self):
        self.assertIn("connected to Lyrion", self.run_it("install", *LYRION))
        self.assertEqual((self.conf()["LYRION_HOST"], self.conf()["WEB"]), ("192.0.2.20", "no"))

    def test_switching_to_lyrion_and_back(self):
        self.run_it("install", *ALONE, "WEB=yes")
        for mode, word in (("lyrion", "connected to Lyrion"), ("standalone", "DLNA apps")):
            self.assertIn(word, self.run_it("set", "MODE=" + mode, tool=self.installed))
            self.assertEqual((self.conf()["MODE"], self.conf()["ADAPTER_IP"], self.conf()["WEB"]), (mode, "192.0.2.10", "yes"))

    def test_nothing_is_changed_when_something_is_missing(self):
        for name, text, word in (
            ("players", "4242\n", "another player"),
            ("udp123", "UNCONN 0 0 0.0.0.0:123\n", "UDP port 123"),
            ("tcp", "10003", "TCP port 10003"),
            ("offline", "", "a Lyrion server"),
        ):
            self.put(name, text)
            self.assertIn(word, self.run_it("install", *LYRION, ok=False))
            self.assertEqual(self.files(), [])
            os.remove(f"{self.data}/{name}")
        self.assertNotIn("restart", self.read(self.data + "/calls"))

    def test_the_web_port_only_matters_when_it_is_used(self):
        self.put("tcp", "49494")
        self.run_it("check", *LYRION)
        self.assertIn("TCP port 49494", self.run_it("check", *LYRION, "WEB=yes", ok=False))
        self.assertIn("TCP port 49494", self.run_it("check", *ALONE, ok=False))

    def test_its_own_process_is_not_another_player(self):
        self.put("players", "77\n")
        self.put("pid", "77\n")
        self.assertIn("already installed", self.run_it("check", *ALONE))

    def test_bad_settings_are_refused(self):
        self.run_it("install", *ALONE)
        before = self.conf()
        for x in (
            "MODE=both MODE= ADAPTER_IP=adapter ADAPTER_IP= NAME=x$(id) NAME=a|b NAME=-x WEB=1 WEB_PORT=80 WEB_PORT=10003 WEB_PORT=70000 "
            "LYRION_HOST=-x MAX_VOLUME=0 MAX_VOLUME=101 MAX_VOLUME= IDLE_SECONDS=1 VOLUME=5 MAX_VOLUME"
        ).split():
            self.run_it("set", x, ok=False)
        self.run_it("set", "LYRION_HOST=a b", ok=False)
        self.assertEqual(self.conf(), before)

    def test_editing_the_settings(self):
        self.run_it("install", *ALONE)
        self.run_it("config", EDITOR="ed", NEW="30")
        self.assertEqual(self.conf()["MAX_VOLUME"], "30")
        self.assertIn("1 to 100", self.run_it("config", EDITOR="ed", NEW="300", ok=False))
        self.run_it("config", EDITOR="env NEW=30 ed", NEW="25")  # an editor with arguments
        self.assertEqual(self.conf()["MAX_VOLUME"], "30")

    def test_an_update_brings_new_settings(self):
        self.run_it("install", *ALONE, "MAX_VOLUME=40")
        old = [x for x in self.read(self.settings).splitlines(True) if not x.startswith("IDLE_SECONDS")]
        with open(self.settings, "w") as f:
            f.write("".join(old).rstrip("\n"))
        self.run_it("install")
        self.assertEqual((self.conf()["IDLE_SECONDS"], self.conf()["MAX_VOLUME"], len(self.conf())), ("999999", "40", 8))

    def test_a_damaged_settings_file_can_be_repaired(self):
        self.run_it("install", *ALONE)
        with open(self.settings, "a") as f:
            f.write("MAX_VOLUME=50  \n")
        self.run_it("set", "NAME=Kitchen")
        self.assertEqual(self.conf()["MAX_VOLUME"], "50")  # a stray space does no harm
        with open(self.settings, "a") as f:
            f.write("MAX_VOLUME=loud\n")
        self.run_it("config", EDITOR="ed", NEW="30")
        self.assertEqual(self.conf()["MAX_VOLUME"], "30")

    def test_says_so_when_it_does_not_get_ready(self):
        self.put("journal", "connection to Lyrion: refused\n")
        self.assertIn("not ready", self.run_it("install", *LYRION, ok=False))

    def test_firewall_rules_are_shown(self):
        self.put("ufw", "Status: active\n")
        self.assertIn("from 192.0.2.10 to any port 10003 proto tcp", self.run_it("check", *ALONE))

    def test_free_only_when_stopped(self):
        self.run_it("install", *ALONE)
        self.put("active", "active\n")
        self.assertIn("sudo sw100-revival stop", self.run_it("free", ok=False))

    def test_free_with_an_address_needs_no_installation(self):
        self.assertIn("not installed", self.run_it("free", ok=False))
        self.assertIn("ADAPTER_IP must be", self.run_it("free", "adapter", ok=False))
        self.assertIn("does not answer at 127.0.0.1", self.run_it("free", "127.0.0.1", ok=False))

    def test_help_names_every_command(self):
        text, commands = self.run_it("help"), "find check install remove status logs config set free".split()
        for c in commands:
            self.assertIn(f"\n  {c} ", text)
            self.assertRegex(self.read(TOOL), rf"\n  {c}[ )]")
        self.assertIn("Unknown command", self.run_it("nonsense", ok=False))

    def test_the_service_uses_every_setting(self):
        unit = self.read(ROOT + "/installer/sw100-revival.service")
        self.run_it("install", *ALONE)
        self.assertEqual(sorted(set(re.findall(r"\$\{(\w+)\}", unit))), sorted(self.conf()))

    def test_the_program_accepts_the_line_in_the_service(self):
        """Only up to the first connection: the settings must be understood as they are."""
        self.run_it("install", *ALONE, "NAME=Living Room")
        line = re.search(r"-m (sw100_revival .*)", self.read(ROOT + "/installer/sw100-revival.service"))[1]
        args = [re.sub(r"\$\{(\w+)\}", lambda m: self.conf()[m[1]], x) for x in line.split()[1:]]
        code = "import sys; from sw100_revival import __main__ as m; m.start = lambda a: print(vars(a)); m.asyncio.run = lambda x: x; m.os.makedirs = lambda *a, **k: 0; m.main(sys.argv[1:])"
        r = subprocess.run(["python3", "-B", "-c", code, *args], cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertIn("'name': 'Living Room'", r.stdout, r.stderr)
        self.assertIn("'web': False", r.stdout)


if __name__ == "__main__":
    unittest.main()
