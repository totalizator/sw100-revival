"""The player for standalone use: one track or station at a time, plus the next one without a gap."""

import asyncio
import time

from .audiosync import LEAD, RATE
from .output import EMPTY, PAUSED, PLAYING, STARTING, STOPPED, Output, PlayError
from .source import CHUNK, Source, Track


STATION_PAUSES = 1, 30, 900  # seconds between attempts to reach a station again: the first, the longest, all together


class LinkLost(Exception):
    pass


class StationLost(Exception):
    """A radio station stopped sending."""


class Refused(Exception):
    """The command makes no sense now. reason: "nothing loaded" or "bad position"."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class TrackPlayer(Output):
    def __init__(self, *args, stations=None, **kw):
        super().__init__(*args, **kw)
        self.stations = stations
        self.track, self.next = Track(), None
        self.task = self.boundary = None  # boundary: timer for the moment the next track becomes audible
        self.base, self.first, self.sending = 0.0, 0, False  # position at frame number self.first of this timeline
        self.presses = set()
        self.source, self.error = None, ""  # the Source being played; why the last attempt failed

    def playing(self):
        return self.state in (PLAYING, STARTING)

    def needs_link(self):
        return self.playing()

    def position(self):
        """Seconds into the track that can be heard now."""
        if not self.sending:
            return self.base
        heard = time.monotonic() - self.srv.t0 - LEAD - self.first / RATE
        return self.base + max(0.0, min(heard, (self.srv.frames - self.first) / RATE))

    # --- commands
    async def _halt(self):
        """Silence at once. Keeps the position."""
        self.base, self.sending = self.position(), False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.linked():
            self.srv.silence()

    async def quiet(self):
        playing = self.playing()
        await self._halt()
        if playing:
            self.set_state(PAUSED)

    def _start(self, pos):
        self.base, self.error = pos, ""
        self.wanted = True
        self.set_state(STARTING)
        self.task = asyncio.create_task(self._run())

    async def set_track(self, track):
        async with self.busy:
            again = self.playing()
            await self._halt()
            self.track, self.next, self.base = track, None, 0.0
            if again and track.uri:
                self._start(0.0)
            else:
                self.set_state(STOPPED if track.uri else EMPTY)

    async def set_next(self, track):
        async with self.busy:
            self.next = track if track.uri else None
            self.changed()

    async def play(self):
        async with self.busy:
            if not self.track.uri:
                raise Refused("nothing loaded")
            if not self.playing():
                self._start(self.base)  # 0 after Stop, unless seek() moved it

    async def pause(self):
        async with self.busy:
            if self.state == PAUSED:
                return
            if not self.playing():
                raise Refused("nothing loaded")
            await self._halt()
            self.error = ""
            self.set_state(PAUSED)

    async def stop(self):
        async with self.busy:
            if self.track.uri:
                await self._halt()
                self.base, self.error = 0.0, ""
                self.set_state(STOPPED)

    async def seek(self, pos):
        async with self.busy:
            if not self.track.uri:
                raise Refused("nothing loaded")
            if pos is None or self.track.duration and pos > self.track.duration:
                raise Refused("bad position")
            if self.playing():
                await self._halt()
                self._start(pos)
            else:
                self.base = pos
                self.changed()

    async def skip(self):
        async with self.busy:
            if not self.next:
                raise Refused("nothing loaded")
            await self._halt()
            self.track, self.next = self.next, None
            self._start(0.0)

    async def switch(self, track):
        """Play this now, whatever is going on."""
        async with self.busy:
            await self._halt()
            self.track, self.next = track, None
            if self.stations and self.stations.has(track.uri):
                self.stations.played(track.uri)
            self._start(0.0)

    async def station(self, step=0):
        track = self.stations.pick(step) if self.stations else None
        if not track:
            raise Refused("nothing loaded")
        await self.switch(track)

    async def go(self, step):
        """Next (1) or previous (-1): another station, or the track that an app has queued, or this track again."""
        uri = self.track.uri
        radio = not uri or self.track.live or bool(self.stations and self.stations.has(uri))
        if step > 0:  # a link without a length may be anything: then a station is better than nothing
            await (self.station(1) if not self.next and (radio or not self.track.duration) else self.skip())
        else:
            await (self.station(-1) if radio else self.seek(0.0))

    # --- buttons on the adapter
    def pressed(self, letter):
        task = asyncio.create_task(self._press(letter))
        self.presses.add(task)
        task.add_done_callback(self.presses.discard)

    async def _press(self, letter):
        name = {"A": "play/pause", "B": "play/pause", "C": "next", "D": "previous"}.get(letter)
        self.log("button on the adapter:", name or letter)
        try:
            if name == "play/pause":
                await (self.pause() if self.playing() else self.play() if self.track.uri else self.station())
            elif name:
                await self.go(1 if name == "next" else -1)
        except Refused as e:
            self.log("the button does nothing now:", e)

    # --- playing
    async def _run(self):
        lost, pause, silent = 0, STATION_PAUSES[0], None  # silent: since when a station has been gone
        while True:
            began = time.monotonic()
            try:
                await self._feed()
                break
            except LinkLost:
                self.base, self.sending = self.position(), False
                if time.monotonic() - began > 60:  # it has worked well since the last time
                    lost, silent = 0, None
                lost += 1
                if lost > 2:
                    self.error = "the connection to the adapter keeps breaking"
                    return self.set_state(STOPPED, "ERROR_OCCURRED")
                self.log("the adapter disconnected, reconnecting")
                self.set_state(STARTING)
            except Exception as e:  # not CancelledError
                if isinstance(e, StationLost) and (silent is None or time.monotonic() - began > 60):
                    pause, silent = STATION_PAUSES[0], time.monotonic()
                if silent is not None and time.monotonic() - silent < STATION_PAUSES[2]:
                    self.base, self.sending = 0.0, False
                    self.error = "the station stopped sending; trying again"
                    self.log(self.error, "in", pause, "s:", str(e) or type(e).__name__)
                    self.set_state(STARTING)
                    await asyncio.sleep(pause)
                    pause = min(2 * pause, STATION_PAUSES[1])
                    continue
                self.error = str(e) or type(e).__name__
                self.log("cannot play:", self.error)
                self.base, self.sending = 0.0, False
                return self.set_state(STOPPED, "ERROR_OCCURRED")
        self.base, self.sending = 0.0, False
        self.set_state(STOPPED)

    def _advance(self, track, first):
        """The next track becomes audible now."""
        self.track, self.base, self.first, self.boundary = track, 0.0, first, None
        if self.next is track:
            self.next = None
        self.log("next track")
        self.changed()

    async def _feed(self):
        await self.link()
        srv, src = self.srv, Source(self.track, self.base)
        ahead = preparing = None  # the Source of the next track, and the task that starts it

        async def forget():
            nonlocal ahead, preparing
            if ahead:
                preparing.cancel()
                await asyncio.gather(preparing, return_exceptions=True)
                await ahead.close()
            ahead = preparing = None

        def prepare(track):
            nonlocal ahead, preparing
            ahead = Source(track)
            preparing = asyncio.create_task(ahead.start())

        async def new_timeline():  # continues at self.base
            await srv.begin()
            self.first, self.sending = 0, True

        try:
            await src.start()
            self.base = src.pos  # 0 if it can't start in the middle
            await src.prime(1.0)
            buf = await src.read(CHUNK)
            if not buf:
                raise PlayError("no sound could be read from the address")
            await new_timeline()
            self.source, self.error = src, ""
            self.set_state(PLAYING)
            ended = len(buf) < CHUNK
            while True:
                if ended:
                    if self.boundary:  # very short tracks: wait until the last change is audible
                        await asyncio.sleep(self.boundary.when() - asyncio.get_running_loop().time() + 0.01)
                    track = self.next
                    if not track:
                        break
                    if not ahead or ahead.track is not track:
                        await forget()
                        prepare(track)
                    await preparing  # if it can't be played, this is the moment to say so
                    await src.close()
                    self.source = src = ahead
                    ahead = preparing = None  # the same timeline goes on: no gap
                    first = srv.frames + len(buf) // 4
                    due = LEAD + first / RATE + srv.t0 - time.monotonic()
                    self.boundary = asyncio.get_running_loop().call_later(max(0, due), self._advance, track, first)
                    need = CHUNK - len(buf)
                    more = await src.read(need)
                    ended = len(more) < need
                    buf += more
                    if not src.total:
                        raise PlayError("the next track could not be read")
                    continue
                if srv.behind() > 0.9 and not self.boundary:
                    self.log("the source is too slow, collecting a new reserve")
                    self.base += (srv.frames - self.first) / RATE
                    self.sending = False
                    self.set_state(STARTING)
                    await src.prime(2.0)
                    await new_timeline()
                    self.set_state(PLAYING)
                if not await srv.push(buf):
                    raise LinkLost
                buf = await src.read(CHUNK)
                ended = len(buf) < CHUNK
                if self.next and not ahead and src.decoded():
                    prepare(self.next)
            if len(buf) >= 4 and not await srv.push(buf[: len(buf) // 4 * 4]):
                raise LinkLost
            if await srv.wait(srv.gone, max(0, LEAD - srv.behind()) + 0.2):  # let the last second play
                raise LinkLost
            if src.track.live or src.endless and self.stations and self.stations.has(src.track.uri):
                raise StationLost("the stream ended")
        finally:
            self.source = None
            if self.boundary:
                self.boundary.cancel()
                self.boundary = None
            await src.close()
            await forget()
