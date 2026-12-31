"""The web page and the interface behind it (/api). The page itself is in the folder page."""

import asyncio
import json
import os
import time

from . import __version__
from .output import PAUSED, PLAYING, STARTING
from .source import Track, allowed
from .stations import NotSaved
from .tracks import Refused
from .webserver import Response

FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page")
FILES = {
    "/": ("page.html", "text/html"),
    "/page.css": ("page.css", "text/css"),
    "/page.js": ("page.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
SAFE = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
ADAPTER_EVERY, LYRION_EVERY = 10, 1  # seconds between questions, and only while a page is open


class Failed(Exception):
    """The command did not work; the text is shown on the page."""

    def __init__(self, text, code=400):
        super().__init__(text)
        self.code = code


class Fresh:
    """A value that is read again in the background when someone looks at it and it has become old."""

    def __init__(self, read, every):
        self.read, self.every = read, every
        self.value, self.at, self.task = None, 0.0, None

    def get(self):
        if time.monotonic() - self.at > self.every and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self.renew())
        return self.value

    async def renew(self):
        try:
            self.value = await asyncio.to_thread(self.read)
        except Exception:
            self.value = None
        self.at = time.monotonic()


def number(body, key, low, high):
    v = body.get(key)
    if type(v) not in (int, float) or not low <= v <= high:
        raise Failed(f"{key} must be a number from {low} to {high}")
    return v


def link(body):
    url, name = str(body.get("url", "")).strip(), str(body.get("name", "")).strip()[:100]
    if not allowed(url) or len(url) > 2000:
        raise Failed("only links that start with http:// or https:// can be played")
    return url, name


class StandaloneControl:
    mode = "standalone"

    def __init__(self, player):
        self.player, self.stations = player, player.stations

    def state(self):
        p, t = self.player, self.player.track
        song = p.source.title() if p.source else ""
        station = self.stations.name(t.uri) or t.title
        name = station or t.uri
        return {
            "playing": {PLAYING: "playing", STARTING: "starting", PAUSED: "paused"}.get(p.state, "stopped"),
            "title": song or name,
            "subtitle": name if song else "",
            "station": station,
            "url": t.uri,
            "position": round(p.position(), 1) if t.duration else None,
            "duration": t.duration or None,
            "volume": p.volume,
            "mute": p.mute,
            "problem": p.error,
            "stations": self.stations.items,
            "revision": self.stations.revision,
        }

    async def play(self, body):
        p = self.player
        await (p.play() if p.track.uri else p.station())

    async def pause(self, body):
        await self.player.pause()

    async def stop(self, body):
        await self.player.stop()

    async def next(self, body):
        await self.player.go(1)

    async def previous(self, body):
        await self.player.go(-1)

    async def seek(self, body):
        await self.player.seek(float(number(body, "seconds", 0, 10**6)))

    async def volume(self, body):
        self.player.set_volume(int(number(body, "percent", 0, 100)))

    async def mute(self, body):
        self.player.set_mute(body.get("on") is True)

    async def link(self, body):
        url, name = link(body)
        await self.player.switch(Track(url, self.stations.name(url) or name))

    async def save_stations(self, body):
        if body.get("revision") != self.stations.revision:
            raise Failed("the stations were changed on another page; please try again", 409)
        try:
            self.stations.replace(body["stations"])
        except (KeyError, TypeError, AttributeError):
            raise Failed("bad list of stations")
        except ValueError as e:
            raise Failed(str(e))
        except NotSaved as e:
            raise Failed(str(e), 500)
        if self.stations.has(self.player.track.uri):  # saved while it plays: next and previous go on from here
            self.stations.played(self.player.track.uri)


class LyrionControl:
    """Lyrion stays in charge: we show what it says and pass commands on."""

    mode = "lyrion"

    def __init__(self, client):
        self.client = client
        self.status = Fresh(lambda: client.ask("status", "-", 1, "tags:aldNK"), LYRION_EVERY)
        self.count = 0  # of commands

    def state(self):
        s, sp = self.status.get(), self.client.sp
        track = ((s or {}).get("playlist_loop") or [{}])[0]
        song, radio = str(track.get("title") or ""), str(track.get("remote_title") or "")
        volume = float((s or {}).get("mixer volume") or 0)
        playing = {"play": "playing", "pause": "paused"}.get((s or {}).get("mode"), "stopped")
        details = [str(track.get(k) or "") for k in ("artist", "album")] + [radio if radio != song else ""]
        age = time.monotonic() - self.status.at if playing == "playing" else 0
        duration = float((s or {}).get("duration") or 0)
        return {
            "playing": "starting" if playing == "playing" and not sp.sending else playing,
            "title": song or radio,
            "subtitle": " · ".join(x for x in details if x),
            "url": "",
            "position": min(duration, round(float(s.get("time") or 0) + age, 1)) if duration else None,
            "duration": duration or None,
            "volume": abs(round(volume)) if s else None,
            "mute": volume < 0,
            "problem": "" if s or not self.status.at else "Lyrion does not answer",
        }

    async def ask(self, *cmd):
        self.count += 1
        try:
            await asyncio.to_thread(self.client.ask, *map(str, cmd))
        except Exception:
            raise Failed("Lyrion does not answer", 503)
        await self.status.renew()

    async def play(self, body):
        await self.ask("play")

    async def pause(self, body):
        """Lyrion ignores this while it is still starting a track, so repeat it until it works."""
        for _ in range(12):
            await self.ask("pause", 1)
            mine = self.count
            if (self.status.value or {}).get("mode") != "play":
                return
            await asyncio.sleep(0.3)
            if self.count != mine:  # the user wants something else now
                return

    async def stop(self, body):
        await self.ask("stop")

    async def next(self, body):
        await self.ask("button", "jump_fwd")

    async def previous(self, body):
        await self.ask("button", "jump_rew")

    async def seek(self, body):
        await self.ask("time", number(body, "seconds", 0, 10**6))

    async def volume(self, body):
        await self.ask("mixer", "volume", int(number(body, "percent", 0, 100)))

    async def mute(self, body):
        await self.ask("mixer", "muting", int(body.get("on") is True))

    async def link(self, body):
        url, name = link(body)
        await self.ask("playlist", "play", url, *([name] if name else []))


class Page:
    COMMANDS = ("play", "pause", "stop", "next", "previous", "seek", "volume", "mute", "link")

    def __init__(self, web, control, adapter, name, log=print):
        self.control, self.name, self.log = control, name, log
        self.output = control.player if control.mode == "standalone" else control.client.sp
        self.info = Fresh(adapter.info, ADAPTER_EVERY)
        self.address = adapter.ip
        web.routes.append(self.route)

    def state(self):
        state, reason, seconds = self.output.connection()
        return {
            "mode": self.control.mode,
            "name": self.name,
            "version": __version__,
            "connection": {"state": state, "reason": reason, "seconds": seconds},
            "adapter": {**(self.info.get() or {}), "address": self.address},
            **self.control.state(),
        }

    async def route(self, request):
        if request.method in ("GET", "HEAD") and request.path in FILES:
            file, kind = FILES[request.path]
            with open(os.path.join(FOLDER, file), encoding="utf-8") as f:
                return Response(200, f.read(), {**SAFE, "Content-Type": f"{kind}; charset=utf-8"})
        if not request.path.startswith("/api/"):
            return None
        what = request.path.removeprefix("/api/")
        if request.method == "GET" and what == "state":
            return self.json(self.state())
        known = request.method == "POST" and what in self.COMMANDS
        if request.method == "PUT" and what == "stations" and self.control.mode == "standalone":
            what, known = "save_stations", True
        if not known:
            return self.json({"error": "unknown command"}, 404)
        # Another website can't send this header or this type without our permission
        if request.headers.get("x-sw100") != "1" or not request.headers.get("content-type", "").startswith("application/json"):
            return self.json({"error": "refused"}, 403)
        try:
            body = json.loads(request.body or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.json({"error": "unreadable command"}, 400)
        try:
            await getattr(self.control, what)(body)
        except Refused as e:
            return self.json({"error": REFUSED.get(e.reason, e.reason)}, 409)
        except Failed as e:
            return self.json({"error": str(e)}, e.code)
        return self.json(self.state())

    @staticmethod
    def json(data, code=200):
        return Response(code, json.dumps(data, ensure_ascii=False), {**SAFE, "Content-Type": "application/json; charset=utf-8"})


REFUSED = {"nothing loaded": "there is nothing to play yet", "bad position": "this position is outside the track"}
