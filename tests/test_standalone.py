"""The standalone player without any app: holding the adapter, buttons, stations, and other programs."""

import json
import os
import time
import unittest
import uuid
from unittest import mock

from support import A1, B1, LONG, Case, Simulated

from sw100_revival import output
from sw100_revival.source import Track
from sw100_revival.stations import Stations
from sw100_revival.tracks import Refused, TrackPlayer

OTHER = (uuid.UUID(int=0x1234), "someone else")


class Player(Case):
    STATIONS = ()

    async def make(self):
        self.path = os.path.join(self.dir.name, "stations.json")
        self.stations = Stations(self.path, self.note)
        self.stations.replace([{"name": n, "url": self.url + u} for n, u in self.STATIONS])
        return TrackPlayer(*self.basics(), idle=self.IDLE, log=self.note, stations=self.stations)

    async def take(self):
        self.sp.take()

    def ready(self):
        self.do(self.take())
        self.until(self.sp.linked)

    def play(self, name):
        self.do(self.sp.set_track(Track(self.url + name)))
        self.do(self.sp.play())
        self.until(lambda: self.sp.state == "PLAYING")


class Holding(Player):
    def test_taken_before_the_first_play(self):
        time.sleep(0.5)
        self.assertEqual((self.a.joins, self.sp.connection()[0]), (0, "released"))
        self.ready()
        self.assertEqual((self.a.joins, len(self.a.pcm), self.sp.connection()[0]), (1, 0, "ready"))
        start = time.time()
        self.play("/a.wav")
        self.assertLess(time.time() - start, 2.5)
        self.until(lambda: self.sp.state == "STOPPED")
        self.assertEqual((self.in_order(), self.a.joins), (A1, 1))

    def test_released_and_taken_back(self):
        self.ready()
        self.play("/long.wav")
        time.sleep(1.5)
        self.do(self.sp.release())
        self.until(lambda: self.a.nvs is None)
        at = self.sp.position()
        self.assertGreater(at, 0.2)
        time.sleep(1.5)
        self.assertEqual((self.a.joins, self.sp.state, self.sp.connection()[0]), (1, "PAUSED_PLAYBACK", "released"))
        n = len(self.a.timeline)
        self.do(self.sp.play())  # goes on where it was
        self.until(lambda: len(self.a.timeline) > n + 20)
        self.assertAlmostEqual(LONG.find(self.a.timeline[n][1]) / 176400, at, delta=0.05)

    def test_released_while_joining(self):
        self.do(self.take())
        self.until(lambda: self.sp.connecting)
        self.do(self.sp.release())
        time.sleep(2.5)
        self.assertFalse(self.sp.linked() or self.sp.connecting)


class Light(Player):
    def test_blinks_during_a_pause(self):
        """The adapter is told about a pause, and about its end before the next sound."""
        told = lambda: [c for c, _ in self.a.commands if c in "pu"][1:]  # the first u is part of the greeting
        self.play("/long.wav")
        self.assertEqual(told(), [])
        self.do(self.sp.pause())
        self.until(lambda: told() == ["p"])
        self.do(self.sp.play())
        self.until(lambda: told() == ["p", "u"])
        self.do(self.sp.pause())
        self.do(self.sp.stop())
        self.until(lambda: told() == ["p", "u", "p", "u"])


class Queue(Player):
    def test_an_unreadable_next_track_does_not_cut_off_this_one(self):
        self.do(self.sp.set_track(Track(self.url + "/b.wav")))
        self.do(self.sp.set_next(Track(self.url + "/missing.m3u")))
        self.do(self.sp.play())
        self.until(lambda: self.sp.status == "ERROR_OCCURRED")
        self.assertIn("404", self.sp.error)
        time.sleep(0.3)
        self.assertGreater(len(self.in_order()), len(B1) - 1376)
        self.assertTrue(B1.startswith(self.in_order()))


class LostInPause(Player):
    ADAPTER = {"lose_after": 1.8}

    def test_comes_back_without_play_and_the_button_works(self):
        self.ready()
        self.play("/long.wav")
        time.sleep(1.0)
        self.do(self.sp.pause())
        time.sleep(0.1)  # the last packet may still be on its way
        at, n, first = self.sp.position(), len(self.a.timeline), self.sp.srv
        self.until(lambda: self.a.lost)
        self.until(lambda: self.sp.linked() and self.sp.srv is not first)
        time.sleep(0.5)
        self.assertEqual((len(self.a.timeline), self.sp.state), (n, "PAUSED_PLAYBACK"))
        self.a.press("B")
        self.until(lambda: len(self.a.timeline) > n + 20)
        self.assertAlmostEqual(LONG.find(self.a.timeline[n][1]) / 176400, at, delta=0.05)


class Idle(Player):
    IDLE = 1.5

    def test_stays_away_after_the_idle_time(self):
        self.ready()
        self.until(lambda: self.a.nvs is None)
        time.sleep(2)
        self.assertEqual((self.a.joins, self.sp.connection()[0]), (1, "released"))
        self.play("/a.wav")  # Play takes it again
        self.assertEqual(self.a.joins, 2)


class NoPower(Player):
    CONNECT, EXPECTED = 2, ("never connected", "does not answer")

    def test_adapter_gets_power_later(self):
        with mock.patch.object(output, "RETRY", (0.5, 1)):
            self.sp.pause_time = 0.5
            self.a.close()
            self.reading.down = True
            self.do(self.take())
            self.until(lambda: self.sp.connection()[0] == "lost")
            self.assertIn("does not answer", self.sp.connection()[1])
            self.a = Simulated(self.ports, volume=9830)
            self.a.start()
            self.reading.down = False
            self.until(self.sp.linked)
            self.assertEqual(self.sp.connection(), ("ready", "", 0))


class OtherProgram(Player):
    ADAPTER, EXPECTED = {"saved_group": OTHER}, ("another program",)

    def test_an_adapter_in_use_is_left_alone(self):
        self.do(self.take())
        self.until(lambda: self.sp.connection()[0] == "in use")
        self.do(self.sp.set_track(Track(self.url + "/a.wav")))
        self.do(self.sp.play())
        self.until(lambda: self.sp.status == "ERROR_OCCURRED")
        self.assertEqual((self.a.nvs, self.a.joins, self.a.commands, len(self.a.pcm)), (OTHER, 0, [], 0))

    def test_taken_once_it_is_free(self):
        with mock.patch.object(output, "RETRY", (0.5, 1)):
            self.sp.pause_time = 0.5
            self.do(self.take())
            self.until(lambda: self.sp.connection()[0] == "in use")
            self.a.nvs = None  # the other program has left
            self.until(self.sp.linked)


class Buttons(Player):
    STATIONS = ("One", "/long.wav"), ("Two", "/r/long.wav"), ("Three", "/a.wav")

    def title(self):
        return self.sp.track.title

    def test_stations_without_any_app(self):
        self.ready()
        self.a.press("B")  # nothing loaded: the first station
        self.until(lambda: self.sp.state == "PLAYING")
        self.assertEqual(self.title(), "One")
        self.a.press("B")
        self.until(lambda: self.sp.state == "PAUSED_PLAYBACK")
        self.a.press("B")
        self.until(lambda: self.sp.state == "PLAYING")
        self.a.press("C")
        self.until(lambda: self.title() == "Two" and self.sp.state == "PLAYING")
        self.a.press("D", "D")  # back, and around to the last one
        self.until(lambda: self.title() == "Three" and self.sp.state == "PLAYING")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["last"], self.url + "/a.wav")
        self.assertEqual(self.a.joins, 1)

    def test_starts_with_the_last_station(self):
        self.stations.played(self.url + "/r/long.wav")
        self.assertEqual(Stations(self.path).pick().title, "Two")

    def test_tracks_from_an_app(self):
        self.ready()
        self.play("/b.wav")  # not a station
        self.do(self.sp.set_next(Track(self.url + "/r/long.wav", "queued")))
        self.a.press("C")
        self.until(lambda: self.title() == "queued" and self.sp.state == "PLAYING")

    def test_previous_restarts_a_track(self):
        self.do(self.sp.set_track(Track(self.url + "/r/long.wav#x")))
        self.do(self.sp.seek(4.0))
        self.do(self.sp.play())
        self.until(lambda: self.sp.state == "PLAYING")
        self.a.press("D")
        self.until(lambda: self.sp.position() < 1)
        self.until(lambda: LONG.find(self.a.last) < 2 * 176400)


class NoStations(Player):
    def test_button_with_nothing_to_play(self):
        self.ready()
        self.a.press("B", "C", "D")
        self.until(lambda: str(self.log).count("does nothing now") == 3)
        self.assertEqual(self.sp.state, "NO_MEDIA_PRESENT")
        with self.assertRaises(Refused):
            self.do(self.sp.station())


class Volume(Player):
    ADAPTER = {"echo": True}  # reports every change back, rounded, a little late

    def steps(self):
        return round(self.a.volume / self.a.step)

    async def set_volume(self, v):
        self.sp.set_volume(v)

    def test_buttons_and_limit(self):
        self.ready()
        self.do(self.set_volume(50))
        self.until(lambda: self.steps() == 14)
        time.sleep(1.5)
        self.assertEqual(self.sp.volume, 50)  # our own change is no button
        self.a.press(*"-----")
        self.until(lambda: self.sp.volume < 50)
        time.sleep(1.5)
        self.assertEqual(self.steps(), 9)
        self.assertAlmostEqual(self.sp.volume, 9 / 51 / 0.55 * 100, delta=1)
        self.a.press(*"+" * 25)
        self.until(lambda: self.sp.volume == 100)
        time.sleep(1.5)
        self.assertLessEqual(self.a.volume, 0.55 * 65535 + 0.6 * self.a.step)


class Leftover(Player):
    ADAPTER = {"saved_group": (Case.group_id(), "x")}

    def test_our_own_group_after_a_crash(self):
        self.ready()  # simply goes on with it
        self.play("/b.wav")
        self.until(lambda: self.sp.state == "STOPPED")
        self.assertEqual(self.in_order(), B1)

    def test_leaves_it_when_asked(self):
        self.do(self.sp.recover())
        self.assertIsNone(self.a.nvs)


if __name__ == "__main__":
    unittest.main()
