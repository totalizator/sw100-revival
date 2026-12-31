"""What the tests share: free ports, sounds that can be recognised, a small media server, and the players' surroundings."""

import array
import asyncio
import http.server
import io
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
from simulated_adapter import Adapter as Simulated

from sw100_revival import adapter, audiosync, output
from sw100_revival.identity import Identity

IDS = Identity.new()
_block = 0


def free_block(n=10):
    """n ports for this process alone, below the range the system hands out, so tests can run side by side."""
    global _block
    while True:
        base = 10000 + (os.getpid() * 4 + _block) % 2200 * n
        _block += 1
        try:
            for port in range(base, base + n):
                for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
                    with socket.socket(socket.AF_INET, kind) as s:
                        s.bind(("127.0.0.1", port))
            return base
        except OSError:
            pass


def free_ports():
    b = free_block()
    return audiosync.Ports(*range(b, b + 6))


# ---------- sounds ----------
def tone(sec, hz):
    values = (int(9000 * math.sin(2 * math.pi * hz * i / 44100)) or 1 for i in range(int(sec * 44100)))
    return array.array("h", (v for x in values for v in (x, x))).tobytes()


def unique(sec, k=0):
    """Every frame is different, so that any position can be found."""
    frames = range(int(sec * 44100))
    return b"".join((i % 30000 + 1).to_bytes(2, "little") + (i // 30000 + 1 + 20 * k).to_bytes(2, "little") for i in frames)


def packets(sec):
    data = tone(sec, 440)
    return [data[i : i + 1376] for i in range(0, len(data) // 1376 * 1376, 1376)]


def wav(data):
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(data)
    return f.getvalue()


A1, B1, LONG = tone(1.0, 440), tone(1.0, 700), unique(8)
big_endian = array.array("h", A1)
big_endian.byteswap()
FILES = {
    "/a.wav": wav(A1),
    "/b.wav": wav(B1),
    "/long.wav": wav(LONG),
    "/a.l16": big_endian.tobytes(),
    "/junk.wav": b"not audio" * 50,
    "/radio.pls": b"[playlist]\nNumberOfEntries=1\nTitle1=Test\nFile1=/a.wav\n",
    "/radio.m3u": b"#EXTM3U\n#EXTINF:-1,Test\nb.wav\n",
    "/live.m3u8": b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n",
    "/done.m3u8": b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n",
    "/live-qualities.m3u8": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlive.m3u8\n",
    "/done-qualities.m3u8": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\ndone.m3u8\n",
    "/bad.m3u": b"file:///etc/passwd\n",
}


class Media(http.server.BaseHTTPRequestHandler):
    """/name: the file; /r/name: the same, and ranges work; /slow.wav: stalls for 5 s after 2 s of music."""

    def do_GET(self):
        if self.path == "/slow.wav":
            d = FILES["/long.wav"]
            self.send_response(200)
            self.send_header("Content-Length", str(len(d)))
            self.end_headers()
            try:
                self.wfile.write(d[:352800])
                self.wfile.flush()
                time.sleep(5)
                self.wfile.write(d[352800:])
            except ConnectionError:
                pass
            return
        ranged = self.path.startswith("/r/") and re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        d = FILES.get(self.path.replace("/r/", "/")) or b""
        if ranged and d:
            a, b, total = int(ranged[1]), int(ranged[2] or len(d) - 1), len(d)
            d = d[a : b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{total}")
        else:
            self.send_response(200 if d else 404)
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        try:
            self.wfile.write(d)
        except ConnectionError:
            pass

    def do_NOTIFY(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.server.events.append((int(self.headers["SEQ"]), body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


# ---------- surroundings ----------
class Reading:
    """What adapter.Adapter reads, taken from the simulated adapter."""

    def __init__(self, case):
        self.case, self.down = case, False

    def group(self):
        if self.down:
            raise OSError("no route to host")
        nvs = self.case.a.nvs
        return adapter.plain(nvs[0]) if nvs else ""

    def clock_locked(self):
        return self.case.a.locked


class Case(unittest.TestCase):
    """One simulated adapter and an event loop in a second thread. Subclasses make the player: self.sp."""

    ADAPTER, CONNECT, IDLE, SEQ = {}, 15, 60, 0
    EXPECTED = ()  # failures that belong to the test

    def setUp(self):
        self.ports, self.log, self.bad, self.t0 = free_ports(), [], [], time.time()
        self.a = Simulated(self.ports, **{"volume": 9830, **self.ADAPTER})
        self.a.start()
        self.reading = Reading(self)
        self.dir = tempfile.TemporaryDirectory()
        self.media = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Media)
        self.media.events, self.media.daemon_threads = [], True
        threading.Thread(target=self.media.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.media.server_address[1]}"
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(lambda loop, c: self.bad.append(str(c.get("exception") or c)))
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        self.sp = self.do(self.make())
        self.ticker = asyncio.run_coroutine_threadsafe(self.ticks(), self.loop)

    async def make(self):
        raise NotImplementedError

    async def ticks(self):
        while True:
            self.sp.tick()
            await asyncio.sleep(0.05)

    def note(self, *x):
        self.log.append((round(time.time() - self.t0, 2), *x))

    def make_link(self):
        settings = dict(ports=self.ports, connect_timeout=self.CONNECT, settle=0.1, log=lambda *x: None)
        link = output.Link("127.0.0.1", IDS, self.reading.clock_locked, **settings)
        link.seq = self.SEQ
        return link

    def basics(self):
        """The arguments that both players need."""
        return self.make_link, self.reading, adapter.plain(IDS.group)

    def tearDown(self):
        self.ticker.cancel()
        self.do(self.sp.close())
        time.sleep(0.2)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(5)
        self.a.close()
        self.media.shutdown()
        self.media.server_close()
        self.dir.cleanup()
        try:
            self.assertEqual(self.a.errors, [])
            self.assertTrue(self.a.nvs is None or self.a.nvs[0] != self.group_id(), "the adapter must not stay in our group")
            self.assertEqual((self.a.early, self.a.unflushed), (0, 0))
            failed = [x for x in self.log if "failed" in str(x) and not any(e in str(x) for e in self.EXPECTED)]
            self.assertEqual((failed, self.bad), ([], []))
        except AssertionError:
            print(*self.log, sep="\n")
            raise

    @staticmethod
    def group_id():
        import uuid

        return uuid.UUID(IDS.group)

    def do(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(20)

    def until(self, f, sec=15):
        end = time.time() + sec
        while time.time() < end:
            if f():
                return
            time.sleep(0.03)
        print(*self.log, sep="\n")
        self.fail(f"did not happen; state {self.sp.state}, heard {len(self.a.pcm)} packets")

    def in_order(self):
        """The sound by packet number: for tests without interruptions."""
        return b"".join(self.a.pcm[i] for i in sorted(self.a.pcm))

    def heard(self):
        """Everything received, in the order of arrival."""
        return b"".join(p for _, p in list(self.a.timeline))
