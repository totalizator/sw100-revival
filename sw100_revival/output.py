"""Holds the adapter: takes it early, keeps it during pauses, takes it back when it was lost, and handles its
volume and buttons. The two players (tracks.py and slimproto.py) build on this and add the music."""

import asyncio
import time

from . import audiosync

FIRST_VOLUME = 15  # percent; the most we start at before anyone has set the volume
RETRY = 10, 120  # seconds between attempts to take the adapter while nothing plays: the first pause, the longest
STOPPED, PLAYING, STARTING, PAUSED, EMPTY = "STOPPED", "PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT"


class PlayError(Exception):
    """Something can't be played; the text is for people."""


class InUse(PlayError):
    """Another program holds the adapter."""


class Link(audiosync.Server):
    """One session, which passes on what happens on the adapter."""

    def on_volume(self):
        pass

    def on_button(self, letter):
        pass

    def reported(self, char, text):
        if char in "VM":
            self.on_volume()
        elif char == "B":
            self.on_button(text)

    def volume_step(self):
        """One press on the adapter's volume buttons, on its scale of 65535."""
        return 65535 / (int(self.client.get("X") or 0) or 51)


class Output:
    """make_link: creates a Link. adapter: an adapter.Adapter. max_volume: percent of the adapter's range at 100."""

    def __init__(self, make_link, adapter, group, idle=999999, max_volume=55, log=print):
        self.make_link, self.adapter, self.group, self.idle, self.max_volume, self.log = (
            make_link,
            adapter,
            group,
            idle,
            max_volume,
            log,
        )
        self.srv = self.connecting = self.idler = self.holder = None
        self.busy = asyncio.Lock()  # one command at a time
        self.listeners = []  # called after every change
        self.state, self.status = EMPTY, "OK"
        self.volume, self.mute = None, False  # percent; None: nobody has set it yet
        self.volume_news, self.volume_sent = False, 0.0
        self.wanted = False  # should we hold the adapter?
        self.pause_time, self.retry_at = RETRY[0], 0.0
        self.problem, self.since = "", 0.0  # why the adapter isn't ours; when the current attempt began

    # --- for the players to fill in
    def needs_link(self):
        """Is the player itself looking after the connection right now?"""
        return False

    async def quiet(self):
        """Stop the sound, but remember the position."""

    def pressed(self, letter):
        """Play/pause (A or B), next (C) or previous (D) was pressed on the adapter."""

    def turned(self, volume):
        """The volume was changed on the adapter."""

    # --- state
    def changed(self):
        for f in self.listeners:
            f()

    def set_state(self, state, status="OK"):
        if (state, status) != (self.state, self.status):
            self.log("state:", state, "" if status == "OK" else status)
        self.state, self.status = state, status
        if self.linked():
            self.srv.pause(state == PAUSED)
        self.keep_or_release()
        self.changed()

    def linked(self):
        return self.srv is not None and not self.srv.gone.is_set()

    def connection(self):
        """(state, reason, seconds): ready, connecting, in use, lost or released."""
        if self.linked():
            return "ready", "", 0
        if self.connecting:
            return "connecting", self.problem, round(time.monotonic() - self.since)
        if self.problem:
            return "in use" if self.problem == IN_USE else "lost", self.problem, 0
        return ("connecting" if self.wanted else "released"), "", 0

    # --- connection
    async def link(self):
        """Return as soon as the adapter is ours and ready. Raises PlayError."""
        if self.linked() and not self.connecting:
            return
        if not self.connecting:
            self.since = time.monotonic()
            self.connecting = asyncio.create_task(self._connect())
            self.connecting.add_done_callback(self._connected)
        await asyncio.shield(self.connecting)  # Stop ends the waiting, not the connecting

    def _connected(self, task):
        self.connecting = None
        if not task.cancelled():
            problem = str(task.exception() or "")
            if problem and problem != self.problem:
                self.log("connection failed:", problem)
            self.problem = problem
        self.keep_or_release()
        self.changed()

    async def _connect(self):
        await self._drop()
        await self._check_free()
        srv = self.make_link()
        srv.on_volume = lambda: self._volume_reported(srv)
        srv.on_button = lambda letter: self.pressed(letter) if srv is self.srv else None
        if self.volume is not None:
            srv.volume_cap = self.level()
        ok = False
        try:
            ok = await srv.connect()
            if not ok:
                raise PlayError(srv.stage)
        except OSError as e:
            raise PlayError(str(e))
        finally:
            if not ok:
                await srv.disconnect()
        self.srv, srv.volume_cap = srv, 65535  # from here on, our volume decides
        if self.volume is None:
            self.volume = min(FIRST_VOLUME, self.percent(srv.client["V"]))
        self.send_volume()
        srv.send("m", int(self.mute))
        srv.pause(self.state == PAUSED)

    async def _check_free(self):
        """Never take an adapter away from another program: it would only take it back."""
        try:
            group = await asyncio.to_thread(self.adapter.group)
        except OSError as e:
            raise PlayError(f"the adapter does not answer ({getattr(e, 'reason', e)})")
        if group and group != self.group:
            raise InUse(IN_USE)

    async def recover(self):
        """After a crash the adapter is still in our group and useless for Spotify Connect: make it leave."""
        try:
            if await asyncio.to_thread(self.adapter.group) != self.group:
                return
            self.log("the adapter is still in our group from an earlier run, making it leave")
            srv = self.make_link()
            try:
                await srv.connect(join=False, ready=False)
            finally:
                await srv.disconnect()
        except OSError as e:
            self.log("could not check for a leftover group:", e)

    async def _drop(self):
        srv, self.srv = self.srv, None
        if srv:
            await srv.disconnect()

    def hold(self):
        """Take the adapter before it is needed, and again if it was lost."""
        if self.linked():
            self.pause_time, self.retry_at = RETRY[0], 0.0
        elif self.wanted and not self.needs_link() and not self.connecting and time.monotonic() >= self.retry_at:
            if not self.holder or self.holder.done():
                self.holder = asyncio.create_task(self._take())

    async def _take(self):
        try:
            await self.link()
        except Exception:  # _connected() has logged it
            self.retry_at = time.monotonic() + self.pause_time
            self.pause_time = min(2 * self.pause_time, RETRY[1])

    def take(self):
        """Hold the adapter from now on."""
        self.wanted, self.retry_at = True, 0.0
        self.changed()

    async def release(self):
        """Give the adapter back, so that Spotify Connect can use it. What was playing stays paused."""
        self.wanted, self.problem = False, ""
        async with self.busy:
            await self.quiet()
            if self.srv or self.connecting:
                self.log("releasing the adapter")
            if self.connecting:
                self.connecting.cancel()
                await asyncio.gather(self.connecting, return_exceptions=True)
            await self._drop()
        self.changed()

    def keep_or_release(self):
        if self.idler:
            self.idler.cancel()
            self.idler = None
        if self.srv and self.state not in (PLAYING, STARTING):
            self.idler = asyncio.create_task(self._idle())

    async def _idle(self):
        await asyncio.sleep(self.idle)
        async with self.busy:
            if self.srv and self.state not in (PLAYING, STARTING):
                self.idler = None
                self.log(f"nothing played for {self.idle:g} s, releasing the adapter")
                self.wanted = False
                await self._drop()
                self.changed()

    async def close(self):
        await self.release()
        if self.idler:
            self.idler.cancel()

    # --- volume
    def level(self):
        """Our volume on the adapter's scale."""
        return self.volume * self.max_volume * 65535 // 10000

    def percent(self, level):
        return min(100, round(int(level) * 10000 / 65535 / self.max_volume))

    def send_volume(self):
        self.volume_news, self.volume_sent = False, time.monotonic()
        self.srv.send("v", self.level())

    def set_volume(self, percent):
        self.volume = percent
        if self.linked():
            self.send_volume()
        self.changed()

    def set_mute(self, on):
        self.mute = on
        if self.linked():
            self.srv.send("m", int(on))
        self.changed()

    def _volume_reported(self, srv):
        if srv is not self.srv:
            return
        limit = self.max_volume * 65535 // 100
        if int(srv.client["V"]) > limit + 0.6 * srv.volume_step():  # its + button knows nothing of our limit
            self.log(f"the adapter went above {self.max_volume}% of its volume, lowering it")
            srv.send("v", limit)
            srv.client["V"] = str(limit)
        self.mute = srv.client.get("M") == "1"
        self.volume_news = True
        self.changed()

    def watch_volume(self):
        """The adapter also reports changes that we sent, rounded and maybe late. So wait until ours are done, and compare."""
        if not self.volume_news or not self.linked() or time.monotonic() - self.volume_sent < 1:
            return
        self.volume_news = False
        level = int(self.srv.client["V"])
        if abs(level - self.level()) > 0.6 * self.srv.volume_step():
            self.volume = self.percent(level)
            self.log("volume changed on the adapter:", self.volume)
            self.turned(self.volume)
            self.changed()

    # --- clockwork
    def tick(self):
        """Call this every 50 ms."""
        self.hold()
        self.watch_volume()


IN_USE = "another program uses the adapter"
