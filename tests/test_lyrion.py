"""The Lyrion player with a real Lyrion server and the simulated adapter.

Start the server with tests/lyrion_server.sh; without it these tests are skipped. Each test is a different player."""

import asyncio, dataclasses, http.client, json, os, struct, threading, time, unittest, urllib.request

from support import IDS, Reading, Simulated, free_ports
from sw100_revival import slimproto as L
from sw100_revival.adapter import plain
from sw100_revival.identity import Identity
from sw100_revival.output import Link
from sw100_revival.web import LyrionControl

DIR = os.environ.get("SW100_LMS_DIR", "/tmp/sw100-revival-lms")
try:
    HOST = open(os.path.join(DIR, "ip")).read().strip()
    T = [open(os.path.join(DIR, f"t{i}.raw"), "rb").read() for i in range(3)]
    RADIO = open(os.path.join(DIR, "radio")).read().strip()
except OSError:
    HOST = None


@unittest.skipUnless(HOST, "no test server, see tests/lyrion_server.sh")
class Lyrion(unittest.TestCase):
    ADAPTER = {}
    KW = {}

    def setUp(self):
        self.ports, self.log = free_ports(), []
        self.a = Simulated(self.ports, **{"volume": 9830, **self.ADAPTER})
        self.a.start()
        self.t0 = time.time()
        ids = dataclasses.replace(Identity.new(), group=IDS.group)
        self.id = ids.mac.hex(":")
        reading = Reading(self)
        log = lambda *x: self.log.append((round(time.time() - self.t0, 2),) + x)

        def link():
            return Link(
                "127.0.0.1", ids, reading.clock_locked, ports=self.ports, connect_timeout=15, settle=0.1, log=lambda *x: None
            )

        def speaker(tell):
            return L.Speaker(link, reading, plain(ids.group), tell=tell, idle=60, log=log, **self.KW)

        self.loop = asyncio.new_event_loop()

        async def main():
            self.c = L.Client(HOST, speaker, ids, "Test " + self.id[-5:], log=log)
            self.main = asyncio.current_task()
            await self.c.run()

        def run():
            try:
                self.loop.run_until_complete(main())
            except asyncio.CancelledError:
                pass

        self.th = threading.Thread(target=run, daemon=True)
        self.th.start()
        self.until(lambda: self.rpc("connected", "?").get("_connected"), 1)
        time.sleep(0.5)

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.main.cancel)
        self.th.join(10)
        time.sleep(0.2)
        self.a.close()
        try:
            self.assertEqual(self.a.errors, [])
            self.assertIsNone(self.a.nvs)
            self.assertEqual((self.a.early, self.a.unflushed, self.a.rejected), (0, 0, 0))
        except AssertionError:
            print(*self.log, sep="\n")
            raise

    def rpc(self, *cmd):
        r = urllib.request.Request(
            f"http://{HOST}:9000/jsonrpc.js",
            json.dumps({"id": 1, "method": "slim.request", "params": [self.id, list(cmd)]}).encode(),
            {"Content-Type": "application/json"},
        )
        for again in ([True] * 5 if cmd[-1] == "?" else []) + [
            False
        ]:  # Lyrion sometimes drops a request; only questions are safe to repeat
            try:
                return json.load(urllib.request.urlopen(r, timeout=8))["result"]
            except (http.client.RemoteDisconnected, ConnectionResetError):
                if not again:
                    raise
                time.sleep(0.3)

    def until(self, f, want, sec=15):
        end = time.time() + sec
        while time.time() < end:
            if f() == want:
                return
            time.sleep(0.05)
        print(*self.log, sep="\n")
        self.fail(f"never became {want}, is {f()}; packets {len(self.a.pcm)}")

    def heard(self):
        return b"".join(self.a.pcm.values())

    def where(self):
        """(track, seconds) of the packet sent last"""
        for i, t in enumerate(T):
            p = t.find(self.a.last)
            if p >= 0:
                return i, p / 176400
        return None

    def play(self, index=0):
        self.rpc(
            "playlistcontrol",
            "cmd:load",
            "album_id:" + str(self.rpc("albums", 0, 1)["albums_loop"][0]["id"]),
            f"play_index:{index}",
        )
        self.until(lambda: len(self.a.pcm) > 0, True)

    def goes_on(self, n, track, sent):
        """After a break the music continues exactly with what was sent but not heard yet (about 1 s), with nothing missing."""
        again = b"".join(p for _, p in list(self.a.timeline)[n:])
        first = T[track].find(again[:1376])
        self.assertGreaterEqual(first, 0)
        self.assertTrue(b"".join(T[track:])[first:].startswith(again))
        self.assertTrue(0.8 < sent - first / 176400 < 1.15, (sent, first / 176400))
        return first / 176400


class Playing(Lyrion):
    def test_album_is_exact_and_gapless(self):
        self.play()
        time.sleep(3)
        st = self.rpc("status", "-", 1)
        self.assertEqual(st["mode"], "play")
        real = len(self.a.pcm) * 344 / 44100 - 1
        self.assertLess(abs(st["time"] - real), 0.5, (st["time"], real))
        self.until(lambda: self.rpc("mode", "?")["_mode"], "stop", 30)
        self.assertEqual(len(self.heard()), sum(map(len, T)))
        self.assertTrue(self.heard() == b"".join(T))
        self.assertEqual([c for c, v in self.a.commands if c == "a"][:1], ["a"])

    def test_pause_resume(self):
        self.play()
        time.sleep(3)
        self.rpc("pause", 1)
        time.sleep(0.4)
        n = len(self.a.timeline)
        _, sent = self.where()
        time.sleep(0.8)
        self.assertEqual(len(self.a.timeline), n)
        at = self.rpc("time", "?")["_time"]
        self.rpc("pause", 0)
        self.until(lambda: len(self.a.timeline) > n + 200, True)
        first = self.goes_on(n, 0, sent)
        self.assertTrue(
            0.2 < first - at < 0.5, (first, at)
        )  # Lyrion notes the time, then fades out for 0.31 s; we go on after the fade

    def test_seek_next_volume_and_power(self):
        self.play()
        time.sleep(1)
        self.rpc("mixer", "volume", 40)
        self.rpc("time", 4)
        self.until(lambda: (self.where() or (0, 0))[1] > 4, True, 5)
        self.assertLess(self.where()[1], 5.2)
        self.assertAlmostEqual(self.a.volume / 65535, 0.40 * 0.55, delta=0.011)
        self.rpc("playlist", "index", "+1")
        self.until(lambda: (self.where() or (0, 0)) > (1, 2), True, 8)
        self.assertIsNotNone(self.a.nvs)
        self.rpc("power", 0)
        self.until(lambda: self.a.nvs, None, 5)  # Spotify gets the adapter back
        time.sleep(1)
        n, (track, sent) = len(self.a.timeline), self.where()
        self.rpc("power", 1)
        self.rpc("play")
        self.until(lambda: len(self.a.timeline) > n + 20, True)
        self.goes_on(n, track, sent)

    def test_start_delay_is_told_once(self):
        self.until(lambda: str(self.rpc("playerpref", "startDelay", "?")["_p2"]), "1400", 6)


class Control(Lyrion):
    def test_a_short_loss_of_the_control_connection_does_not_interrupt(self):
        self.play(1)
        self.until(lambda: (self.where() or (0, 0)) > (1, 2), True)
        self.loop.call_soon_threadsafe(self.c.w.close)
        self.until(lambda: self.rpc("mode", "?")["_mode"], "stop", 30)
        self.assertTrue(self.heard() == T[1] + T[2])
        self.assertEqual(sum("connected to Lyrion" in str(x) for x in self.log), 2)


class Buttons(Lyrion):
    """The five buttons on the adapter. This one reports every volume change back, rounded to its own steps."""

    ADAPTER = {"echo": True}
    KW = {"max_volume": 55}
    LIMIT = 55 * 65535 // 100

    def index(self):
        return int(self.rpc("playlist", "index", "?")["_index"])

    def mode(self):
        return self.rpc("mode", "?")["_mode"]

    def volume(self):
        return int(self.rpc("mixer", "volume", "?")["_volume"])

    def steps(self):
        return round(self.a.volume / self.a.step)

    def test_play_pause_next_previous(self):
        self.play()
        self.a.press("B")
        self.until(self.mode, "pause")
        time.sleep(0.5)
        n = len(self.a.pcm)
        time.sleep(1)
        self.assertEqual(len(self.a.pcm), n)
        self.a.press("B")
        self.until(self.mode, "play")
        self.until(lambda: len(self.a.pcm) > n, True)
        self.a.press("C")
        self.until(self.index, 1)
        self.until(lambda: (self.where() or (0,))[0], 1)
        self.a.press("D")
        self.until(self.index, 0)
        self.until(lambda: (self.where() or (1,))[0], 0)
        self.a.press("C", "C")
        self.until(self.index, 2)
        time.sleep(1)
        self.assertEqual((self.index(), self.mode()), (2, "play"))  # two fast presses are two tracks

    def test_button_starts_the_music_before_any_play_in_lyrion(self):
        self.until(lambda: bool(self.c.sp.linked()), True)
        self.assertEqual(len(self.a.pcm), 0)
        self.rpc("playlistcontrol", "cmd:add", "album_id:" + str(self.rpc("albums", 0, 1)["albums_loop"][0]["id"]))
        self.a.press("B")
        self.until(self.mode, "play")
        self.until(lambda: len(self.a.pcm) > 0, True)

    def test_volume_buttons_during_a_pause(self):
        """Lyrion fades out for a pause; a press must start from the real volume, not from the faded one."""
        self.play()
        self.rpc("mixer", "volume", "60")
        time.sleep(2)
        self.a.press("B")
        self.until(self.mode, "pause")
        time.sleep(3)
        self.assertEqual(self.volume(), 60)
        self.a.press("-")
        time.sleep(2)
        self.assertAlmostEqual(self.volume(), 56, delta=2)
        self.a.press("+", "+")
        time.sleep(2)
        self.assertAlmostEqual(self.volume(), 63, delta=2)
        n = len(self.a.pcm)
        self.a.press("B")
        self.until(lambda: len(self.a.pcm) > n + 100, True)
        self.assertAlmostEqual(self.a.volume / 65535, self.volume() * 0.55 / 100, delta=0.02)

    def test_play_button_starts_after_the_end(self):
        self.play(2)
        self.rpc("stop")
        self.until(self.mode, "stop")
        n = len(self.a.pcm)
        self.a.press("B")
        self.until(self.mode, "play")
        self.until(lambda: len(self.a.pcm) > n, True)

    def test_volume_buttons_and_limit(self):
        self.play()
        self.rpc("mixer", "volume", "50")
        self.until(self.steps, 14)
        time.sleep(1.5)
        self.assertEqual(self.volume(), 50)  # our own change is no button
        self.a.press(*"-----")
        self.until(lambda: self.volume() < 50, True)
        time.sleep(1.5)
        self.assertEqual(self.steps(), 9)
        self.assertAlmostEqual(self.volume(), 9 / 51 / 0.55 * 100, delta=1)
        self.a.press("+")
        self.until(lambda: self.volume() > 33, True)
        time.sleep(1.5)
        self.assertEqual(self.steps(), 10)
        self.a.press(*"+" * 25)
        self.until(self.volume, 100)
        time.sleep(1.5)
        self.assertLessEqual(self.a.volume, self.LIMIT + 0.6 * self.a.step)
        self.assertEqual((self.steps(), self.volume()), (28, 100))

    def test_moving_the_slider_is_no_button(self):
        self.play()
        for v in list(range(20, 80, 4)) + [31]:
            self.rpc("mixer", "volume", str(v))
            time.sleep(0.05)
        time.sleep(2.5)
        self.assertEqual(self.volume(), 31)
        self.assertEqual([x for x in self.log if "volume changed on the adapter" in str(x)], [])
        self.assertEqual(self.steps(), round(31 * 0.55 * 0.51))

    def test_quiet_steps(self):
        """Lyrion's gains are the same for several low volumes; the buttons must still work one step at a time."""
        self.play()
        self.rpc("mixer", "volume", "15")
        self.until(self.steps, 4)
        time.sleep(1.2)
        for want in (3, 2, 1, 0, 1, 2):
            self.a.press("-" if want < self.steps() else "+")
            time.sleep(1.4)
            self.assertEqual(self.steps(), want, self.volume())


class FullRange(Lyrion):
    """Without a limit the steps are smaller than Lyrion's lowest gains can tell apart."""

    KW = {"max_volume": 100}
    steps = Buttons.steps
    volume = Buttons.volume

    def test_quiet_steps(self):
        self.play()
        self.rpc("mixer", "volume", "8")
        self.until(self.steps, 4)
        time.sleep(1.2)
        for want in (3, 2, 1, 2, 3):
            self.a.press("-" if want < self.steps() else "+")
            time.sleep(1.4)
            self.assertEqual(self.steps(), want, self.volume())


class SilentButtons(Buttons):
    """The same with an adapter that only reports its own buttons."""

    ADAPTER = {"echo": False}


class WebPage(Lyrion):
    """The web page passes commands on, and shows what Lyrion says."""

    def page(self, what=None, **body):
        async def go():
            if what:
                await getattr(self.control, what)(body)
            return self.control.state()

        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(10)

    def test_commands(self):
        self.control = LyrionControl(self.c)
        self.play()
        self.until(lambda: self.page()["playing"], "playing")
        s = self.page()
        self.assertEqual((s["title"], s["subtitle"], round(s["duration"])), ("Track 1", "Tester · Test Album", 6))
        self.page("volume", percent=30)
        self.until(lambda: self.page()["volume"], 30)
        self.page("next")
        self.until(lambda: self.page()["title"], "Track 2")
        self.page("mute", on=True)
        self.until(lambda: self.page()["mute"], True)
        self.page("mute", on=False)
        self.until(lambda: (self.page()["mute"], self.page()["volume"]), (False, 30))
        self.page("seek", seconds=3)
        self.until(lambda: self.page()["position"] >= 3, True)
        self.page("pause")
        self.until(lambda: self.page()["playing"], "paused")
        self.page("play")
        self.until(lambda: self.page()["playing"], "playing")
        self.page("link", url=f"http://{RADIO}:8000/live.mp3", name="My station")
        self.until(lambda: "Song" in self.page()["title"], True, 25)
        self.assertIn("My station", self.page()["subtitle"])
        self.page("stop")
        self.until(lambda: self.page()["playing"], "stopped")


class Slow(Lyrion):
    ADAPTER = {"lock_after": 6.0}

    def test_nothing_is_lost_while_the_adapter_gets_ready(self):
        self.play(2)
        self.until(lambda: self.rpc("mode", "?")["_mode"], "stop", 30)
        self.assertTrue(self.heard() == T[2])


class Lost(Lyrion):
    ADAPTER = {"lose_after": 1.8}

    def test_continues_after_a_dropout(self):
        self.play()
        time.sleep(5.5)
        self.assertTrue(any("reconnecting" in str(x) for x in self.log))
        self.until(lambda: self.where()[1] > 4.5, True)


class Radio(Lyrion):
    def test_radio_with_titles(self):
        """A station outside Lyrion: we fetch it ourselves, and Lyrion shows the title hidden in the stream."""
        self.rpc("playlist", "play", f"http://{RADIO}:8000/live.mp3")
        self.until(lambda: len(self.a.pcm) > 300, True, 25)
        self.assertEqual(self.rpc("mode", "?")["_mode"], "play")
        self.until(lambda: "Second Song" in json.dumps(self.rpc("status", "-", 1, "tags:aNt")), True, 12)
        s = struct.unpack("<344h", self.a.last[::1][:688])
        self.assertGreater(max(s), 5000)  # the test tone, not silence or noise
        x = b"".join(p for _, p in list(self.a.timeline)[-200:])
        v = struct.unpack(f"<{len(x) // 2}h", x)[::2]
        crossings = sum(a < 0 <= b for a, b in zip(v, v[1:]))
        self.assertAlmostEqual(crossings / (len(v) / 44100), 440, delta=8)
        self.rpc("stop")
        time.sleep(0.5)
        n = len(self.a.timeline)
        time.sleep(0.5)
        self.assertEqual(len(self.a.timeline), n)


class Rooms(unittest.TestCase):
    def test_two_players_in_sync(self):
        """Two adapters with different clocks, one of them slow to get ready, must play the same sound at the same moment."""
        if not HOST:
            self.skipTest("no test server")
        one, two = Playing(), Playing()
        two.ADAPTER = {"clock_error": -8.1, "lock_after": 3.0}
        one.setUp()
        try:
            two.setUp()
            try:
                time.sleep(2.5)
                one.rpc("sync", two.id)
                one.play()
                two.until(lambda: len(two.a.timeline) > 900, True, 25)
                off = []
                for t in (one, two):
                    due, p = t.a.timeline[-1]
                    at = b"".join(T).find(p) / 176400
                    self.assertGreaterEqual(at, 0)
                    off.append(due - at)
                print(f"difference between the rooms: {1000 * (off[1] - off[0]):.1f} ms")
                self.assertLess(abs(off[1] - off[0]), 0.03)
            finally:
                two.tearDown()
        finally:
            one.tearDown()


if __name__ == "__main__":
    unittest.main()
