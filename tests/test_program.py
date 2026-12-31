"""The whole program as a process, with its real ports, in a private network that has only the simulated adapter in it."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
US, ADAPTER, INSIDE = "10.77.0.1", "10.77.0.2", "SW100_TEST_NETWORK"
os.environ["PATH"] += ":/usr/sbin:/sbin"


def private_network_works():
    tools = shutil.which("ip") and shutil.which("unshare")
    return bool(tools) and subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode == 0


@unittest.skipUnless(INSIDE in os.environ or private_network_works(), "needs unshare and ip, and permission to use them")
class Program(unittest.TestCase):
    def run(self, result=None):
        """Outside: run this same test again, inside a new network."""
        if INSIDE in os.environ or getattr(type(self), "__unittest_skip__", False):
            return super().run(result)
        result = result or self.defaultTestResult()
        result.startTest(self)
        name = f"{type(self).__name__}.{self._testMethodName}"
        cmd = ["unshare", "-rn", sys.executable, os.path.abspath(__file__), name]
        p = subprocess.run(cmd, env={**os.environ, INSIDE: "1"}, capture_output=True, text=True, timeout=80)
        if p.returncode:
            result.addFailure(self, (AssertionError, AssertionError(p.stdout + p.stderr), None))
        else:
            result.addSuccess(self)
        result.stopTest(self)
        return result

    def begin(self, *group):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        waiting = [
            sys.executable,
            "-c",
            "import os,sys; print(1, flush=True); sys.stdin.readline(); os.execv(sys.argv[1], sys.argv[1:])",
        ]
        box = [sys.executable, os.path.join(ROOT, "tests", "adapter_in_a_box.py"), ADAPTER, *group]
        self.box = subprocess.Popen(["unshare", "-n", *waiting, *box], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (self.box.kill(), self.box.wait(), self.box.stdin.close(), self.box.stdout.close()))
        self.box.stdout.readline()
        for c in (
            "ip link set lo up",
            f"ip link add us type veth peer name adapter netns {self.box.pid}",
            f"ip addr add {US}/24 dev us",
            "ip link set us up",
            "ip route add 224.0.0.0/4 dev us",
        ):
            subprocess.run(c.split(), check=True)
        inside = f"ip addr add {ADAPTER}/24 dev adapter; ip link set adapter up; ip link set lo up; ip route add 224.0.0.0/4 dev adapter"
        subprocess.run(["nsenter", "-t", str(self.box.pid), "-n", "sh", "-ec", inside], check=True)
        self.box.stdin.write("\n")
        self.box.stdin.flush()
        self.until(self.adapter)

    def start(self, *args):
        cmd = [
            sys.executable,
            "-u",
            "-m",
            "sw100_revival",
            *args,
            "--adapter",
            ADAPTER,
            "--state",
            os.path.join(self.dir.name, "state"),
        ]
        self.p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.out = []
        t = threading.Thread(target=lambda: self.out.extend(iter(self.p.stdout.readline, "")), daemon=True)
        t.start()
        self.addCleanup(lambda: (self.p.kill(), self.p.wait(), t.join(5), self.p.stdout.close()))

    def stop(self):
        self.p.send_signal(signal.SIGTERM)
        self.assertEqual(self.p.wait(10), 0, "".join(self.out))

    def adapter(self):
        try:
            with urllib.request.urlopen(f"http://{ADAPTER}/test", timeout=2) as r:
                return json.load(r)
        except OSError:
            return None

    def until(self, f, sec=20):
        end = time.time() + sec
        while time.time() < end:
            if f():
                return
            time.sleep(0.1)
        self.fail(f"did not happen: {self.adapter()}\n{''.join(getattr(self, 'out', []))}")

    def soap(self, action, args=""):
        kind = "urn:schemas-upnp-org:service:AVTransport:1"
        body = f'<Envelope><Body><u:{action} xmlns:u="{kind}"><InstanceID>0</InstanceID>{args}</u:{action}></Body></Envelope>'
        head = {"SOAPACTION": f'"{kind}#{action}"'}
        request = urllib.request.Request(f"http://{US}:49494/AVTransport/control", body.encode(), head)
        return urllib.request.urlopen(request, timeout=10).read().decode()

    def test_standalone_takes_plays_and_leaves(self):
        self.begin()
        self.start("standalone")
        self.until(lambda: self.adapter()["group"])
        self.until(lambda: "the adapter is connected" in "".join(self.out))
        import support

        with open(os.path.join(self.dir.name, "a.wav"), "wb") as f:
            f.write(support.FILES["/a.wav"])
        media = subprocess.Popen(
            [sys.executable, "-m", "http.server", "8000", "-b", US, "-d", self.dir.name], stderr=subprocess.DEVNULL
        )
        self.addCleanup(lambda: (media.kill(), media.wait()))
        time.sleep(0.7)
        self.soap("SetAVTransportURI", f"<CurrentURI>http://{US}:8000/a.wav</CurrentURI>")
        self.soap("Play", "<Speed>1</Speed>")
        self.until(lambda: self.adapter()["packets"] >= len(support.A1) // 1376)
        self.until(lambda: ">STOPPED<" in self.soap("GetTransportInfo"))
        self.stop()
        a = self.adapter()
        self.assertEqual((a["group"], a["joins"], a["rejected"], a["early"], a["errors"]), ("", 1, 0, 0, []))

    def test_an_adapter_in_use_is_left_alone(self):
        group = str(uuid.uuid4())
        self.begin(group)
        self.start("standalone")
        self.until(lambda: "another program uses the adapter" in "".join(self.out))
        self.stop()
        self.assertEqual((self.adapter()["group"], self.adapter()["joins"]), (group, 0))

    def test_find_shows_the_address(self):
        self.begin()
        r = subprocess.run([sys.executable, "-m", "sw100_revival", "find"], cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stdout.split()[0], len(r.stdout.splitlines())), (0, ADAPTER, 1), r.stderr)

    def test_free_ends_any_group(self):
        self.begin(str(uuid.uuid4()))
        self.start("free")
        self.assertEqual(self.p.wait(20), 0)
        self.until(lambda: "the adapter is free" in "".join(self.out))
        self.assertEqual(self.adapter()["group"], "")

    def test_removing_the_program_ends_only_its_own_group(self):
        other = str(uuid.uuid4())
        self.begin(other)
        self.start("free", "--ours")
        self.assertEqual((self.p.wait(20), self.adapter()["group"]), (0, other), "".join(self.out))
        self.start("free")
        self.p.wait(20)
        self.start("standalone")
        self.until(lambda: self.adapter()["group"])
        self.p.kill()  # a crash
        self.p.wait()
        self.start("free", "--ours")
        self.assertEqual((self.p.wait(40), self.adapter()["group"]), (0, ""), "".join(self.out))

    def test_lyrion_mode_cleans_up_after_a_crash(self):
        """There is no server here: the adapter must still be given back, and the program must keep trying."""
        self.begin()
        self.start("standalone")
        self.until(lambda: self.adapter()["group"])
        self.p.kill()  # a crash
        self.p.wait()
        self.assertTrue(self.adapter()["group"])
        self.start("lyrion")
        self.until(lambda: not self.adapter()["group"])
        self.until(lambda: "connection to Lyrion" in "".join(self.out))
        self.stop()


if __name__ == "__main__":
    unittest.main()
