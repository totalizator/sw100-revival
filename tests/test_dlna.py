"""The DLNA side over real HTTP, like a phone app would use it, against the simulated adapter."""

import os, re, socket, tempfile, time, unittest, urllib.error, urllib.request
from html import unescape

from support import A1, B1, LONG, IDS, Case, free_block
from sw100_revival import dlna as D
from sw100_revival.__main__ import SavedVolume
from sw100_revival.tracks import TrackPlayer
from sw100_revival.webserver import WebServer


class Dlna(Case):
    STATE = None

    async def make(self):
        self.http, self.ssdp = free_block(), free_block()
        self.sp = self.pl = TrackPlayer(*self.basics(), idle=self.IDLE, log=self.note)
        if self.STATE:
            SavedVolume(self.STATE, self.pl)
        self.web = WebServer("127.0.0.1", self.http, self.note)
        self.r = D.Renderer(self.pl, self.web, IDS.renderer, "Test & Co", self.ssdp, self.note)
        await self.web.start()
        await self.r.start()
        return self.pl

    def tearDown(self):
        async def end():
            self.r.stop()
            self.web.stop()

        self.do(end())
        super().tearDown()
        self.assertEqual(self.a.rejected, 0)

    def soap(self, service, action, **args):
        body = (
            f'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><u:{action} xmlns:u="{D.service_type(service)}">'
            + "".join(f"<{k}>{D.escape(str(v))}</{k}>" for k, v in args.items())
            + f"</u:{action}></s:Body></s:Envelope>"
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.http}/{service}/control",
            body.encode(),
            {"SOAPACTION": f'"{D.service_type(service)}#{action}"', "Content-Type": "text/xml"},
        )
        try:
            text = urllib.request.urlopen(req, timeout=10).read().decode()
        except urllib.error.HTTPError as e:
            return int(re.search(r"<errorCode>(\d+)", e.read().decode())[1])
        return {k: unescape(v) for k, v in re.findall(r"<(\w+)>([^<]*)</\1>", text)}

    def avt(self, action, **a):
        return self.soap("AVTransport", action, InstanceID=0, **a)

    def state(self):
        r = self.avt("GetTransportInfo")
        return r["CurrentTransportState"]

    def until_is(self, want, sec=10, what=None):
        end = time.time() + sec
        while time.time() < end:
            if (what or self.state)() == want:
                return
            time.sleep(0.03)
        self.fail(f"never became {want}; is {(what or self.state)()}; log {self.log[-12:]}")

    def load(self, name, meta=""):
        self.assertEqual(self.avt("SetAVTransportURI", CurrentURI=self.url + name, CurrentURIMetaData=meta), {})

    def play(self):
        self.assertEqual(self.avt("Play", Speed=1), {})

    def rel(self):
        return D.to_seconds(self.avt("GetPositionInfo")["RelTime"])


class Playing(Dlna):
    def test_plays_a_track_exactly_and_stops(self):
        self.assertEqual(self.state(), "NO_MEDIA_PRESENT")
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1)
        self.assertEqual(self.a.rejected, 0)
        self.assertTrue(all(0.9 < x < 1.05 for x in self.a.leads), (min(self.a.leads), max(self.a.leads)))

    def test_next_track_follows_without_a_gap(self):
        self.load("/a.wav")
        self.assertEqual(self.avt("SetNextAVTransportURI", NextURI=self.url + "/b.wav", NextURIMetaData=""), {})
        self.play()
        self.until_is(self.url + "/b.wav", what=lambda: self.avt("GetPositionInfo")["TrackURI"])
        self.assertEqual(self.state(), "PLAYING")
        self.assertEqual(self.avt("GetMediaInfo")["NextURI"], "")
        self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1 + B1)
        self.assertEqual([c for c in self.a.commands if c[0] == "a"][0], ("a", "F0"))
        self.assertTrue(min(self.a.leads) > 0.9)

    def test_second_track_reuses_the_connection(self):
        for n in ("/a.wav", "/b.wav"):
            self.load(n)
            self.play()
            self.until_is("PLAYING")
            self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1 + B1)
        self.assertEqual(self.a.joins, 1)

    def test_l16_stream(self):
        meta = f'<DIDL-Lite xmlns="urn:x"><item><res protocolInfo="http-get:*:audio/L16;rate=44100;channels=2:*" duration="0:00:01.000">{self.url}/a.l16</res></item></DIDL-Lite>'
        self.load("/a.l16", meta)
        self.assertEqual(self.avt("GetMediaInfo")["MediaDuration"], "0:00:01")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1)

    def test_unreadable_media_is_reported(self):
        for n in ("/missing.wav", "/junk.wav"):
            self.load(n)
            self.play()
            self.until_is("ERROR_OCCURRED", what=lambda: self.avt("GetTransportInfo")["CurrentTransportStatus"])
            self.assertEqual(self.state(), "STOPPED")
        self.assertEqual(self.a.pcm, {})
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1)


class Control(Dlna):
    def test_pause_resume_seek_stop(self):
        self.pausing("/r/long.wav")

    def test_pause_resume_seek_stop_without_ranges(self):
        self.pausing("/long.wav")

    def pausing(self, name):
        self.load(name)
        self.play()
        self.until_is("PLAYING")
        time.sleep(2.2)
        self.assertEqual(self.avt("Pause"), {})
        self.assertEqual(self.state(), "PAUSED_PLAYBACK")
        n, at = len(self.a.pcm), self.pl.position()
        self.assertTrue(0.8 < at < 1.8, at)
        self.until(lambda: [c for c, _ in self.a.commands if c in "ap"][-2:] == ["a", "p"])
        time.sleep(0.6)
        self.assertLessEqual(len(self.a.pcm) - n, 1)
        self.assertEqual(self.pl.position(), at)
        self.play()
        self.until_is("PLAYING")
        time.sleep(0.5)
        self.assertGreater(len(self.a.pcm), n + 20)
        found = LONG.find(self.a.last) / 176400
        sent = self.pl.srv.frames / 44100
        self.assertLess(abs(found - at - sent), 0.1)
        self.assertEqual(self.avt("Seek", Unit="REL_TIME", Target="0:00:06"), {})
        self.until_is("PLAYING")
        time.sleep(0.3)
        self.assertTrue(6 <= self.rel() < 7.5)
        self.assertLess(abs(LONG.find(self.a.last) / 176400 - 6 - self.pl.srv.frames / 44100), 0.1)
        self.assertEqual(self.avt("Seek", Unit="REL_TIME", Target="soon"), 711)
        self.assertEqual(self.avt("Stop"), {})
        self.assertEqual((self.state(), self.rel()), ("STOPPED", 0))
        self.assertEqual(self.a.joins, 1)

    def test_volume_and_mute(self):
        vol = lambda v: self.soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=v)
        self.assertEqual(vol(40), {})
        self.assertEqual(vol(101), 402)
        self.load("/long.wav")
        self.play()
        self.until_is("PLAYING")
        time.sleep(0.2)
        self.assertEqual(self.a.volume_at_first_packet, 22 * 65535 // 100)
        vol(100)
        self.soap("RenderingControl", "SetMute", InstanceID=0, Channel="Master", DesiredMute=1)
        time.sleep(0.2)
        self.assertEqual(self.a.volume, 55 * 65535 // 100)
        self.assertEqual([v for c, v in self.a.commands if c == "m"][-1], "1")
        self.assertEqual(self.soap("RenderingControl", "GetVolume", InstanceID=0, Channel="Master")["CurrentVolume"], "100")

    def test_errors(self):
        self.assertEqual(self.avt("Play", Speed=1), 701)
        self.assertEqual(self.avt("Dance"), 401)
        self.assertEqual(
            (self.avt("SetPlayMode", NewPlayMode="NORMAL"), self.avt("SetPlayMode", NewPlayMode="SHUFFLE")), ({}, 712)
        )
        self.assertEqual(self.soap("AVTransport", "Stop", InstanceID=7), 718)
        for bad in ("file:///etc/passwd", "concat:a|b", "-i"):
            self.assertEqual(self.avt("SetAVTransportURI", CurrentURI=bad, CurrentURIMetaData=""), 402)
        self.assertEqual(self.state(), "NO_MEDIA_PRESENT")

    def test_events(self):
        cb = self.url + "/cb"
        sub = lambda **h: urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{self.http}/AVTransport/event", method=h.pop("method", "SUBSCRIBE"), headers=h
            ),
            timeout=5,
        )
        with self.assertRaises(urllib.error.HTTPError):
            sub(CALLBACK="<http://192.0.2.1/x>", NT="upnp:event")  # never call back someone else
        sid = sub(CALLBACK=f"<{cb}>", NT="upnp:event", TIMEOUT="Second-300").headers["SID"]
        self.assertEqual(sub(SID=sid).headers["TIMEOUT"], "Second-1800")
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        time.sleep(0.4)
        ev = self.media.events
        self.assertEqual([s for s, _ in ev], list(range(len(ev))))
        states = re.findall(r'TransportState val="(\w+)"', unescape(" ".join(b for _, b in ev)))
        self.assertEqual(states, ["NO_MEDIA_PRESENT", "STOPPED", "TRANSITIONING", "PLAYING", "STOPPED"])
        sub(method="UNSUBSCRIBE", SID=sid)

    def test_description_and_discovery(self):
        get = lambda p: D.ET.fromstring(urllib.request.urlopen(f"http://127.0.0.1:{self.http}/{p}", timeout=5).read())
        self.assertIn("Test & Co", [e.text for e in get("device.xml").iter()])
        for s, acts in D.SERVICES.items():
            x = get(s + ".xml")
            self.assertEqual(len([e for e in x.iter() if D.tag(e) == "action"]), len(acts))
            have = {e.text for v in x.iter() if D.tag(v) == "stateVariable" for e in v if D.tag(e) == "name"}
            self.assertEqual({e.text for e in x.iter() if D.tag(e) == "relatedStateVariable"} - have, set())
            for a in acts:
                self.assertTrue(hasattr(self.r, "do_" + a), a)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        s.sendto(
            f'M-SEARCH * HTTP/1.1\r\nMAN: "ssdp:discover"\r\nMX: 0\r\nST: {D.DEVICE}\r\n\r\n'.encode(), ("127.0.0.1", self.ssdp)
        )
        t = s.recv(2000).decode()
        s.close()
        self.assertIn(f"LOCATION: http://127.0.0.1:{self.http}/device.xml", t)
        self.assertIn(f"ST: {D.DEVICE}\r\n", t)

    def test_radio_playlists(self):
        for n in ("/radio.pls", "/radio.m3u"):
            self.load(n)
            self.play()
            self.until_is("PLAYING")
            self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1 + B1)
        self.load("/bad.m3u")
        self.play()
        self.until_is("ERROR_OCCURRED", what=lambda: self.avt("GetTransportInfo")["CurrentTransportStatus"])

    def test_slow_source_loses_nothing(self):
        self.load("/slow.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED", 20)
        self.assertEqual(self.in_order(), LONG)
        self.assertEqual(self.a.rejected, 0)
        self.assertTrue(any("too slow" in str(x) for x in self.log))

    def test_foreign_sites_are_refused(self):
        def code(path="/device.xml", data=None, **h):
            try:
                return urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{self.http}{path}", data, h), timeout=5
                ).status
            except urllib.error.HTTPError as e:
                return e.code

        me = f"127.0.0.1:{self.http}"
        self.assertEqual([code(), code(Host="localhost:1"), code(Origin="http://" + me), code("/nothing")], [200, 200, 200, 404])
        self.assertEqual(
            [code(Host="evil.example"), code(Host=""), code(Origin="http://evil.example"), code(Origin="null")], [403] * 4
        )
        self.assertEqual(code("/AVTransport/control", b"<x/>"), 412)


class LongPlay(Dlna):
    SEQ = 65536 - 200  # a real session gets here after 8.5 minutes

    def test_packet_numbers_wrap(self):
        self.load("/long.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED", 20)
        self.assertEqual(b"".join(self.a.pcm.values()), LONG)
        self.assertEqual((self.a.rejected, self.a.requests), (0, []))
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        flushes = [v for c, v in self.a.commands if c == "a"]
        self.assertEqual(flushes[0], "F65336")
        self.assertLess(int(flushes[-1][1:]), 2000)


class Lost(Dlna):
    ADAPTER, CONNECT = {"lose_after": 1.8}, 15  # it may need 8 s to let go of the old connection

    def test_continues_after_the_adapter_drops_out(self):
        self.load("/long.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("TRANSITIONING")
        at = self.pl.base
        self.assertTrue(0.5 < at < 3.5, at)
        self.until_is("PLAYING")
        time.sleep(0.4)
        self.assertLess(abs(LONG.find(self.a.last) / 176400 - at - self.pl.srv.frames / 44100), 0.1)
        self.avt("Stop")


class Remembered(Dlna):
    STATE = os.path.join(tempfile.gettempdir(), f"sw100-test-{os.getpid()}.json")

    def setUp(self):
        with open(self.STATE, "w") as f:
            f.write('{"volume": 95}')
        super().setUp()
        self.addCleanup(lambda: os.path.exists(self.STATE) and os.remove(self.STATE))

    def test_volume_is_remembered(self):
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        time.sleep(0.2)
        self.assertEqual(self.a.volume_at_first_packet, 95 * 55 * 65535 // 10000)
        self.soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=22)
        with open(self.STATE) as f:
            self.assertEqual(f.read(), '{"volume": 22}')


class Idle(Dlna):
    IDLE = 0.5

    def test_leaves_when_idle_and_comes_back(self):
        self.load("/a.wav")
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.until_is(None, what=lambda: self.a.nvs)
        self.play()
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.assertEqual(self.a.joins, 2)
        self.assertEqual(self.in_order(), A1)  # numbering restarts with a new connection


class SlowLock(Dlna):
    ADAPTER = {"lock_after": 2.0, "volume": 60000}

    def test_waits_for_the_clock_and_never_starts_loud(self):
        self.load("/a.wav")
        self.play()
        time.sleep(0.5)
        self.assertEqual(self.state(), "TRANSITIONING")
        self.until_is("PLAYING")
        self.until_is("STOPPED")
        self.assertEqual(self.in_order(), A1)
        self.assertLessEqual(self.a.volume_at_first_packet, 9830)

    def test_stop_while_connecting(self):
        self.load("/a.wav")
        self.play()
        time.sleep(0.3)
        self.avt("Stop")
        self.assertEqual(self.state(), "STOPPED")
        time.sleep(3)
        self.assertEqual(self.a.pcm, {})


if __name__ == "__main__":
    unittest.main()
