"""The Lyrion player against a scripted server and the simulated adapter: awkward cases that a healthy server never shows."""

import asyncio, http.server, os, struct, threading, time, unittest, uuid
from unittest import mock

from support import IDS, Case as Base, Simulated, unique
from sw100_revival import output, slimproto as L

LONG, NEXT, TINY = unique(4, 0), unique(2, 1), [unique(0.3, 5 + i) for i in range(4)]


class Station(http.server.BaseHTTPRequestHandler):
    """/<wait seconds>/<name>: a raw PCM file after a pause. "nothing" sends no audio, "endless" hangs before the audio."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        _, wait, name = self.path.split("/")
        time.sleep(float(wait))
        try:
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            self.wfile.write(
                {"long": LONG, "next": NEXT, "nothing": b"", **{f"tiny{i}": x for i, x in enumerate(TINY)}}.get(name, b"")
            )
            if name == "endless":
                self.server.hanging += 1
                time.sleep(8)
        except OSError:
            pass


class Case(Base):
    async def make(self):
        self.web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Station)
        self.web.daemon_threads = True
        self.web.hanging = 0
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.events = []

        def tell(op, data):
            self.events.append(data[:4].decode() if op == "STAT" else op)

        return L.Speaker(*self.basics(), tell=tell, idle=self.IDLE, log=self.note)

    def tearDown(self):
        super().tearDown()
        self.web.shutdown()
        self.web.server_close()

    def cmd(self, op, name=None, wait=0, auto=1, arg=0):
        d = (
            struct.pack(">c", op.encode())
            + str(auto).encode()
            + b"p1321"
            + bytes(7)
            + struct.pack(">IH4s", arg, self.web.server_address[1], bytes([127, 0, 0, 1]))
        )
        self.do(self.sp.strm(d + (f"GET /{wait}/{name} HTTP/1.0\r\n\r\n".encode() if name else b""), "127.0.0.1"))

    def ended(self):
        return self.sp.state == "STOPPED" and not self.sp.running and self.events[-1:] != [] and "STMu" in self.events


class Streams(Case):
    def test_next_stream_is_late(self):
        """A station that answers after the last sound has ended: silence, then music, nothing lost."""
        self.cmd("s", "next")
        self.until(lambda: self.a.pcm)
        self.cmd("s", "long", wait=4)
        self.until(self.ended)
        self.assertTrue(self.heard() == NEXT + LONG)
        self.assertEqual(self.events.count("STMs"), 2)
        self.assertEqual(self.events.count("STMu"), 1)

    def test_next_stream_fails_late(self):
        self.cmd("s", "next")
        self.until(lambda: self.a.pcm)
        self.cmd("s", "nothing", wait=4)
        self.until(self.ended)
        self.assertIn("STMn", self.events)
        self.assertTrue(self.heard() == NEXT)
        self.cmd("s", "long")
        self.until(lambda: len(self.heard()) == len(NEXT + LONG))
        self.until(lambda: self.events.count("STMs") == 2)  # and it works again

    def test_pause_while_the_next_stream_is_late(self):
        self.cmd("s", "next")
        self.until(lambda: self.a.pcm)
        self.cmd("s", "long", wait=4)
        time.sleep(2.8)
        self.cmd("p")
        time.sleep(0.3)
        self.cmd("u")
        self.until(lambda: self.heard().endswith(LONG[-1000:]))
        self.until(self.ended)
        self.assertTrue(self.heard().endswith(LONG))

    def test_very_short_tracks(self):
        """Lyrion sends the next one only after hearing that this one was decoded."""
        for i in range(4):
            self.until(lambda: self.events.count("STMd") >= i)
            self.cmd("s", f"tiny{i}")
            self.until(lambda: self.events.count("STMs") > i)
        self.until(self.ended)
        self.assertTrue(self.heard() == b"".join(TINY))

    def test_redirected_station(self):
        """Lyrion replaces a redirected request with a new one, without a stop in between."""
        self.cmd("s", "endless")
        self.until(lambda: self.web.hanging)
        self.cmd("s", "next")
        self.until(self.ended)
        self.assertTrue(self.heard() == NEXT)
        self.assertEqual(self.events.count("STMs"), 1)

    def test_failed_streams_leave_nothing_behind(self):
        def sockets():
            return len(os.listdir("/proc/self/fd"))

        self.cmd("s", "nothing")
        self.until(lambda: "STMn" in self.events)
        time.sleep(0.3)
        n = sockets()
        for i in range(8):
            self.cmd("s", "nothing")
            self.until(lambda: self.events.count("STMn") == i + 2)
        time.sleep(0.5)
        self.assertLessEqual(sockets(), n + 2)
        self.assertEqual(self.sp.marks, [])


class Muted(Case):
    ADAPTER = {"muted": 1}

    def test_a_muted_adapter_is_unmuted(self):
        self.cmd("s", "next")
        self.until(lambda: self.a.pcm)
        self.assertEqual(self.a.muted, 0)
        self.assertFalse(self.sp.mute)


class Gone(Case):
    ADAPTER = {"lose_after": 1.0}

    def test_nothing_is_lost_in_a_dropout(self):
        """What was sent but not heard comes again; after that everything follows exactly."""
        self.cmd("s", "long")
        self.until(self.ended, 25)
        h = self.heard()
        tail = next(i for i in range(0, len(LONG), 1376) if h.endswith(LONG[i:]))
        self.assertLess(tail, 1.4 * 176400)
        self.assertTrue(h.startswith(LONG[:tail]))


class Unreachable(Case):
    CONNECT = 3
    EXPECTED = ("never connected",)

    def test_lyrion_is_told_to_stop_and_nothing_starts_later(self):
        """No power for minutes: Lyrion's stop must win, also when the adapter is back."""
        self.a.close()
        told = []
        old, L.GIVE_UP = L.GIVE_UP, 3
        self.addCleanup(setattr, L, "GIVE_UP", old)

        def unreachable():
            told.append(1)
            self.loop.create_task(self.sp.strm(b"q0p1321" + bytes(17), "127.0.0.1"))

        self.sp.unreachable = unreachable
        self.cmd("s", "next")
        self.until(lambda: told, 40)
        time.sleep(0.5)
        self.assertIsNone(self.sp.cur)
        self.assertFalse(self.sp.running)
        self.a = Simulated(self.ports, volume=9830)
        self.a.start()
        time.sleep(7)
        self.assertEqual((len(told), self.heard(), self.sp.running), (1, b"", False))  # it may join again, but silently
        self.cmd("s", "next")
        self.until(self.ended)
        self.assertTrue(self.heard() == NEXT)  # and Play works again


class Holding(Case):
    """The adapter is taken before the first Play and held during a pause."""

    def test_joins_when_switched_on_and_leaves_when_off(self):
        time.sleep(1)
        self.assertEqual(self.a.joins, 0)
        self.do(self.sp.power(1))
        self.until(self.sp.linked)
        self.assertEqual((self.a.joins, self.heard(), self.sp.running), (1, b"", False))
        t = time.time()
        self.cmd("s", "next")
        self.until(lambda: self.a.pcm)
        self.assertLess(time.time() - t, 1.5)
        self.until(self.ended)
        self.assertTrue(self.heard() == NEXT)
        self.do(self.sp.power(0))
        self.until(lambda: self.a.nvs is None)
        time.sleep(3)
        self.assertEqual((self.a.joins, self.sp.linked()), (1, False))
        self.do(self.sp.power(1))
        self.until(self.sp.linked)
        self.assertEqual(self.a.joins, 2)

    def test_switched_off_while_joining(self):
        self.do(self.sp.power(1))
        self.until(lambda: self.sp.connecting)
        self.do(self.sp.power(0))
        time.sleep(3)
        self.assertFalse(self.sp.linked())
        self.assertIsNone(self.sp.connecting)

    def test_buttons_work_before_the_first_play(self):
        got = []
        self.sp.pressed = got.append
        self.do(self.sp.power(1))
        self.until(self.sp.linked)
        self.a.press("B")
        self.until(lambda: got == ["B"])


class LostInPause(Case):
    ADAPTER = {"lose_after": 1.8}

    def test_reconnects_while_paused(self):
        """The connection goes during the pause: it comes back without Play, the button works and nothing is lost."""
        got = []
        self.sp.pressed = got.append
        self.cmd("s", "long")
        self.until(lambda: self.a.pcm)
        time.sleep(0.8)
        self.cmd("p")
        n = len(self.heard())
        self.until(lambda: self.a.lost)
        first = self.sp.srv
        self.until(lambda: self.sp.linked() and self.sp.srv is not first)
        time.sleep(0.5)
        self.assertEqual((len(self.heard()), self.sp.running), (n, False))
        self.assertEqual([c for c, _ in self.a.commands if c in "pu"][-1], "p")  # its light blinks again
        self.a.press("B")
        self.until(lambda: got == ["B"])
        self.cmd("u")
        self.until(self.ended)
        self.assertTrue(self.heard().endswith(LONG[n:]))
        self.assertGreater(len(self.heard()), len(LONG))


class Idle(Case):
    IDLE = 1.5

    def test_stays_away_after_the_idle_time(self):
        self.do(self.sp.power(1))
        self.until(self.sp.linked)
        self.until(lambda: self.a.nvs is None)
        time.sleep(3)
        self.assertEqual((self.a.joins, self.sp.linked()), (1, False))
        self.cmd("s", "next")
        self.until(self.ended)
        self.assertTrue(self.heard() == NEXT)
        self.assertEqual(self.a.joins, 2)  # Play takes it again


class Late(Case):
    CONNECT = 2
    EXPECTED = ("never connected",)

    def test_adapter_gets_power_later(self):
        p = mock.patch.object(output, "RETRY", (0.5, 1))
        p.start()
        self.addCleanup(p.stop)
        self.sp.pause_time = 0.5
        self.a.close()
        self.do(self.sp.power(1))
        self.until(lambda: self.sp.connection()[0] == "lost")
        time.sleep(3)  # at least one more attempt
        self.a = Simulated(self.ports, volume=9830)
        self.a.start()
        self.until(self.sp.linked)
        self.assertEqual(self.heard(), b"")


class OtherProgram(Case):
    """Another player holds the adapter: Lyrion is told to stop, and nothing is taken away."""

    ADAPTER = {"saved_group": (uuid.UUID(int=0x1234), "someone else")}
    EXPECTED = ("another program",)

    def test_lyrion_is_told_to_stop_at_once(self):
        told = []

        def unreachable():
            told.append(1)
            self.loop.create_task(self.sp.strm(b"q0p1321" + bytes(17), "127.0.0.1"))

        self.sp.unreachable = unreachable
        self.cmd("s", "next")
        self.until(lambda: told, 5)
        time.sleep(0.3)
        self.assertEqual((self.sp.running, self.a.joins, self.a.commands, self.sp.connection()[0]), (False, 0, [], "in use"))
        self.assertIsNotNone(self.a.nvs)


def client():
    def make_speaker(tell):
        return L.Speaker(None, None, "", tell=tell, log=lambda *x: None)

    return L.Client("127.0.0.1", make_speaker, IDS, "T", port=1, log=lambda *x: None)


class Restart(unittest.TestCase):
    """What the player does when the connection to Lyrion comes back."""

    def run_it(self, running, *modes):
        modes, done = list(modes), []

        async def go():
            c = client()
            c.sp.running = running

            async def drop():
                done.append(1)

            c.sp.drop_all = drop
            c.ask = lambda *cmd: {"_mode": modes.pop(0) if modes else "stop"} if cmd[0] == "mode" else {"_p2": "1400"}
            await asyncio.wait_for(c.after_login(True), 20)

        asyncio.run(go())
        return bool(done)

    def test_stops_when_lyrion_says_stopped(self):
        self.assertTrue(self.run_it(True, "stop", "stop", "stop"))

    def test_plays_on_when_lyrion_says_play(self):
        self.assertFalse(self.run_it(True, "stop", "play", "play"))


class Presses(unittest.TestCase):
    """Buttons on the adapter while Lyrion answers slowly."""

    def run_it(self, script, slow=0.2):
        asked, set_to = [], []

        async def go():
            c = client()
            c.sp.set_volume = lambda v: (set_to.append(v), setattr(c.sp, "volume", v))
            c.sp.volume = 50
            c.ask = lambda *cmd: (time.sleep(slow), asked.append(" ".join(cmd)))[1]
            await script(c)
            while c.worker and not c.worker.done():
                await asyncio.sleep(0.02)

        asyncio.run(go())
        return asked, set_to

    def test_order_is_kept_and_unknown_letters_are_ignored(self):
        async def script(c):
            [c.pressed(x) for x in "CCDQB"]

        self.assertEqual(self.run_it(script)[0], ["button jump_fwd", "button jump_fwd", "button jump_rew", "pause"])

    def test_old_presses_are_dropped(self):
        async def script(c):
            c.pressed("C")
            await asyncio.sleep(0.05)
            c.pressed("C")
            c.todo = [(t - 10, x) for t, x in c.todo]

        self.assertEqual(self.run_it(script)[0], ["button jump_fwd"])

    def test_late_answers_do_not_turn_the_volume_back(self):
        def gain(v):
            return struct.pack(">IIB", L.GAINS[v], L.GAINS[v], 1)

        async def script(c):
            for v in (46, 43, 39):
                c.sp.volume = v
                c.turned(v)
                await asyncio.sleep(0.1)
                await c.handle(b"audg", gain(46), "")
            await asyncio.sleep(0.25)
            await c.handle(b"audg", gain(39), "")

        asked, set_to = self.run_it(script)
        self.assertEqual((asked[-1], set_to), ("mixer volume 39", []))
        self.assertLess(len(asked), 4)


if __name__ == "__main__":
    unittest.main()
