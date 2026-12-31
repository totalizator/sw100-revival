"""The web page's interface over real HTTP, against the simulated adapter."""

import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from support import LONG, ROOT, Case, free_block

from sw100_revival import tracks
from sw100_revival.source import Track
from sw100_revival.stations import Stations
from sw100_revival.tracks import TrackPlayer
from sw100_revival.web import Page, StandaloneControl
from sw100_revival.webserver import WebServer

OURS = {"X-SW100": "1", "Content-Type": "application/json"}


class Web(Case):
    async def make(self):
        self.path, self.http, self.asked = os.path.join(self.dir.name, "stations.json"), free_block(), 0
        player = TrackPlayer(*self.basics(), idle=self.IDLE, log=self.note, stations=Stations(self.path, self.note))
        self.reading.ip = "192.0.2.7"
        self.reading.info = self.info
        self.web = WebServer("127.0.0.1", self.http, self.note)
        Page(self.web, StandaloneControl(player), self.reading, "Test <b>", self.note)
        await self.web.start()
        return player

    def info(self):
        self.asked += 1
        return {"firmware": "1.2.3", "signal": 71}

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.web.stop)
        super().tearDown()

    def call(self, method, path, body=None, headers=OURS):
        data = json.dumps(body or {}).encode() if method != "GET" else None
        request = urllib.request.Request(f"http://127.0.0.1:{self.http}{path}", data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as r:
                text = r.read().decode()
                return r.status, json.loads(text) if "json" in r.headers["Content-Type"] else text
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            return e.code, json.loads(text) if text else None

    def post(self, what, **body):
        return self.call("POST", "/api/" + what, body)

    def state(self):
        return self.call("GET", "/api/state")[1]

    def save(self, *stations):
        items = [{"name": n, "url": self.url + u} for n, u in stations]
        return self.call("PUT", "/api/stations", {"stations": items, "revision": self.state()["revision"]})


class Commands(Web):
    def test_plays_a_link_and_obeys(self):
        s = self.state()
        self.assertEqual((s["playing"], s["title"], s["connection"]["state"], s["volume"]), ("stopped", "", "released", None))
        self.assertEqual(self.post("play"), (409, {"error": "there is nothing to play yet"}))
        code, s = self.post("link", url=self.url + "/long.wav", name="A song")
        self.assertEqual((code, s["title"], s["playing"]), (200, "A song", "starting"))
        self.until(lambda: self.state()["playing"] == "playing")
        self.assertEqual(self.post("volume", percent=40)[1]["volume"], 40)
        self.assertTrue(self.post("mute", on=True)[1]["mute"])
        time.sleep(0.3)
        self.assertEqual((self.a.volume, self.a.muted), (22 * 65535 // 100, 1))
        self.assertEqual(self.post("pause")[1]["playing"], "paused")
        self.assertEqual(self.post("seek", seconds=4)[0], 200)
        n = len(self.a.timeline)
        self.post("play")
        self.until(lambda: len(self.a.timeline) > n + 20)
        self.assertAlmostEqual(LONG.find(self.a.last) / 176400, 4, delta=0.5)
        self.assertEqual(self.post("stop")[1]["playing"], "stopped")

    def test_stations(self):
        code, s = self.save(("One", "/long.wav"), ("Two", "/r/long.wav"))
        self.assertEqual((code, [x["name"] for x in s["stations"]]), (200, ["One", "Two"]))
        self.post("play")  # nothing loaded: the first station
        self.until(lambda: self.state()["playing"] == "playing")
        self.assertEqual(self.post("next")[1]["title"], "Two")
        self.assertEqual(self.post("previous")[1]["title"], "One")
        self.assertEqual(self.post("link", url=self.url + "/r/long.wav")[1]["title"], "Two")  # its saved name
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["stations"]), 2)

    def test_saved_while_playing(self):
        """Next and previous go on from the station that was just saved."""
        self.post("link", url=self.url + "/long.wav")
        self.save(("One", "/a.wav"), ("Two", "/b.wav"), ("Three", "/long.wav"))
        self.assertEqual(self.state()["station"], "Three")
        self.assertEqual(self.post("previous")[1]["title"], "Two")

    def test_next_leaves_a_link_that_is_not_saved(self):
        self.save(("One", "/a.wav"))
        self.post("link", url=self.url + "/long.wav")
        self.assertEqual(self.post("next")[1]["title"], "One")

    def test_half_characters_do_not_break_the_page(self):
        item = {"name": "x\ud83d", "url": self.url + "/a.wav"}
        self.assertEqual(self.call("PUT", "/api/stations", {"stations": [item], "revision": 0})[0], 400)
        self.assertEqual(self.post("link", **item)[0], 200)
        self.assertEqual(self.state()["title"], "x?")

    def test_a_full_disk_is_reported(self):
        self.save(("One", "/a.wav"))
        self.sp.stations.path += "/no/folder"
        code, answer = self.save(("Two", "/a.wav"))
        self.assertEqual((code, self.state()["stations"][0]["name"]), (500, "One"))
        self.assertIn("can't be saved", answer["error"])

    def test_two_pages_do_not_overwrite_each_other(self):
        old = self.state()["revision"]
        self.save(("One", "/a.wav"))
        self.assertEqual(self.call("PUT", "/api/stations", {"stations": [], "revision": old})[0], 409)
        self.assertEqual(len(self.state()["stations"]), 1)

    def test_nonsense_is_refused(self):
        for what, body in (
            ("volume", {}),
            ("volume", {"percent": 101}),
            ("volume", {"percent": "40"}),
            ("volume", {"percent": True}),
            ("volume", {"percent": float("nan")}),
            ("seek", {"seconds": -1}),
            ("link", {"url": "file:///etc/passwd"}),
            ("link", {"url": "concat:a|b"}),
            ("link", {"url": "http://["}),
            ("link", {}),
        ):
            self.assertEqual(self.post(what, **body)[0], 400, (what, body))
        for stations in ([{"name": "x", "url": "file:///x"}], [{"name": "x"}], 5, None, ["x"]):
            self.assertEqual(self.call("PUT", "/api/stations", {"stations": stations, "revision": 0})[0], 400, stations)
        self.assertEqual((self.post("release")[0], self.post("save_stations")[0], self.call("GET", "/../adapter.py")[0]), (404, 404, 404))
        self.assertEqual(self.log, [])

    def test_unreadable_links_are_explained(self):
        self.post("link", url=self.url + "/junk.wav")
        self.until(lambda: self.state()["problem"])
        self.assertIn("no sound", self.state()["problem"])
        self.post("link", url=self.url + "/a.wav")
        self.assertEqual(self.state()["problem"], "")


class Foreign(Web):
    def test_other_websites_cannot_send_commands(self):
        me = f"http://127.0.0.1:{self.http}"
        for headers in (
            {"Content-Type": "application/json"},
            {"X-SW100": "1", "Content-Type": "text/plain"},
            {**OURS, "Origin": "http://evil.example"},
            {**OURS, "Origin": "null"},
            {**OURS, "Host": "evil.example"},
        ):
            self.assertEqual(self.call("POST", "/api/volume", {"percent": 100}, headers)[0], 403, headers)
        self.assertIsNone(self.state()["volume"])
        self.assertEqual(self.call("POST", "/api/volume", {"percent": 30}, {**OURS, "Origin": me})[0], 200)
        self.assertEqual(self.call("GET", "/api/state", headers={"Host": "evil.example"})[0], 403)

    def test_page_loads_only_its_own_files(self):
        for path, word in (("/", "<!DOCTYPE html>"), ("/page.js", "use strict"), ("/page.css", "body"), ("/icon.svg", "<svg")):
            code, text = self.call("GET", path)
            self.assertEqual(code, 200)
            self.assertIn(word, text)
            self.assertNotIn("https://", text.replace('placeholder="https://"', ""))
        with urllib.request.urlopen(f"http://127.0.0.1:{self.http}/", timeout=5) as r:
            self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])

    def test_the_adapter_is_asked_only_while_a_page_is_open(self):
        time.sleep(0.5)
        self.assertEqual(self.asked, 0)
        for _ in range(5):
            self.state()
            time.sleep(0.1)
        self.assertEqual((self.asked, self.state()["adapter"]), (1, {"firmware": "1.2.3", "signal": 71, "address": "192.0.2.7"}))


class Station(Web):
    def setUp(self):
        super().setUp()
        self.mp3, self.port = os.path.join(self.dir.name, "r.mp3"), free_block()
        tone = "-f lavfi -i sine=frequency=440:sample_rate=44100 -t 20 -ac 2 -b:a 128k"
        subprocess.run(["ffmpeg", "-loglevel", "error", *tone.split(), self.mp3], check=True)
        self.send()
        self.post("link", url=f"http://127.0.0.1:{self.port}/")

    def send(self):
        cmd = [sys.executable, os.path.join(ROOT, "tests", "radio.py"), self.mp3, str(self.port)]
        self.radio = radio = subprocess.Popen(cmd, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (radio.kill(), radio.wait()))
        time.sleep(1)

    @mock.patch.object(tracks, "STATION_PAUSES", (0.5, 1, 60))
    def test_comes_back_after_an_interruption(self):
        self.until(lambda: self.state()["playing"] == "playing")
        self.radio.kill()
        self.until(lambda: self.state()["problem"], 40)
        self.assertEqual((self.state()["playing"], self.a.joins), ("starting", 1))
        self.assertIn("trying again", self.state()["problem"])
        self.send()
        self.until(lambda: self.state()["playing"] == "playing")
        self.assertEqual((self.state()["problem"], self.a.joins), ("", 1))
        self.assertEqual(self.post("next")[0], 409)  # there is no station to change to
        self.post("stop")

    @mock.patch.object(tracks, "STATION_PAUSES", (0.2, 0.2, 1))
    def test_gives_up_in_the_end_and_says_why(self):
        self.until(lambda: self.state()["playing"] == "playing")
        self.radio.kill()
        self.until(lambda: self.sp.status == "ERROR_OCCURRED", 40)
        self.assertEqual(self.state()["playing"], "stopped")
        self.assertTrue(self.state()["problem"])

    def test_song_titles_of_a_station(self):
        """The title changes when it can be heard, not when it arrives."""
        self.until(lambda: self.state()["title"] == "Tester - First Song")
        s = self.state()
        self.assertEqual((s["subtitle"], s["station"], s["duration"]), ("Test Radio", "Test Radio", None))  # the name it sends
        self.until(lambda: self.state()["title"] == "Tester - Second Song")
        self.do(self.sp.set_track(Track()))


if __name__ == "__main__":
    unittest.main()
