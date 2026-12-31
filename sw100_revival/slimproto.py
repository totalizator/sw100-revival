"""The player for Lyrion Music Server: logs in like a Squeezebox (SlimProto), so Lyrion decides what plays.

GAINS and the way it is used come from Lyrion's Slim/Player/Squeezebox2.pm (GPL version 2):
Logitech Media Server Copyright 2001-2024 Logitech. Lyrion Music Server Copyright 2024 Lyrion Community.
"""

import asyncio
import collections
import json
import struct
import time
import urllib.request

from .audiosync import FLUSH_WAIT, LEAD, RATE
from .output import PAUSED, PLAYING, STOPPED, InUse, Output, PlayError
from .source import CHUNK, Source, Track

CAPS = (
    "Model=squeezelite,ModelName=SW100M,AccuratePlayPoints=1,MaxSampleRate=192000,flc,pcm,mp3,ogg,ops"  # Lyrion converts the rest
)
GIVE_UP = 300  # seconds without the adapter before Lyrion is told to stop
START_DELAY = FLUSH_WAIT + LEAD + 0.1  # seconds from "start" to sound
RATES = dict(
    zip(
        "0123456789:;<=>",
        (11025, 22050, 32000, 44100, 48000, 8000, 12000, 16000, 24000, 96000, 88200, 176400, 192000, 352800, 384000),
    )
)
# Lyrion's volume from 0 to 100 arrives as one of these gains
GAINS = """0 1 1 1 2 2 2 3 3 4 5 5 6 6 7 8 9 9 10 11 12 13 14 15 16 16 17 18 19 20 22 23 24 25 26 27 28 29 30 32 33 34 35
37 38 39 40 42 43 44 46 47 48 50 51 53 54 56 57 59 60 61 63 65 66 68 69 71 72 74 75 77 79 80 82 84 85 87 89 90 92 94 96
97 99 101 103 104 106 108 110 112 113 115 117 119 121 123 125 127 128"""
GAINS = [int(x) for x in GAINS.split()]
BUTTONS = {  # pause also starts and resumes; jump_rew restarts the track after its first 5 seconds
    "A": ("play/pause", ("pause",)),
    "B": ("play/pause", ("pause",)),
    "C": ("next", ("button", "jump_fwd")),
    "D": ("previous", ("button", "jump_rew")),
}


def volume_from_gain(gain):
    return min(range(101), key=lambda v: abs(GAINS[v] - gain))


def jiffies():
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


class Stream(Source):
    """One track, fetched with the request that Lyrion gives us."""

    def __init__(self, speaker, cmd, ip, port, request):
        super().__init__(Track())
        loop = asyncio.get_running_loop()
        self.sp, self.ip, self.port, self.request = speaker, ip, port, request
        self.auto, self.fmt = cmd[1] - 48, bytes(cmd[2:7]).decode("latin-1")
        self.bytes, self.net, self.moved = 0, None, 0
        self.cont, self.codec = loop.create_future(), loop.create_future()  # Lyrion's answers to our questions
        self.started = self.done_sent = False
        self.announced = asyncio.Event()
        self.feeder = None
        self.opening = asyncio.create_task(self.open())

    def input_args(self):
        kind, size, rate, channels, end = self.fmt
        if kind == "p":
            bits = {"0": "u8", "1": "s16", "2": "s24", "3": "s32"}.get(size, "s16")
            order = "" if bits == "u8" else "be" if end == "0" else "le"
            return ["-f", bits + order, "-ar", str(RATES.get(rate, 44100)), "-ac", channels if channels in "12" else "2"]
        if kind == "f" and size == "o":
            kind = "o"
        return ["-f", {"m": "mp3", "f": "flac", "o": "ogg", "u": "ogg", "a": "aac"}[kind]]

    async def open(self):
        sp = self.sp
        try:
            r, self.net = await asyncio.wait_for(asyncio.open_connection(self.ip, self.port, limit=2**16), 10)
            self.net.write(self.request)
            await self.net.drain()
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
            sp.tell("RESP", head)
            metaint = 0
            if self.auto >= 2:  # a stream from outside: Lyrion reads the headers first
                metaint = await asyncio.wait_for(self.cont, 30)
                self.auto -= 2
            if self.fmt[0] == "?":
                self.fmt = await asyncio.wait_for(self.codec, 30)
            await self.run([*self.input_args(), "-i", "pipe:0"], stdin=asyncio.subprocess.PIPE)
            self.feeder = asyncio.create_task(self.feed(r, metaint))
            await self.prime(1.0)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, KeyError, ValueError) as e:
            sp.log("cannot open the stream:", repr(e))
        if self.total:
            await sp.ready(self)
            self.announced.set()
        else:
            if self.net:
                self.net.close()
            self.announced.set()
            sp.stat("STMn")
            sp.failed(self)

    async def feed(self, r, metaint):
        left, code = metaint, 0
        try:
            while data := await r.read(min(16384, left) if metaint else 16384):
                self.bytes += len(data)
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
                if metaint:
                    left -= len(data)
                    if not left:  # a title sits between the blocks of sound
                        size = (await r.readexactly(1))[0] * 16
                        left = metaint
                        if size:
                            self.sp.tell("META", await r.readexactly(size))
        except (OSError, asyncio.IncompleteReadError):
            code = 1
        finally:
            self.proc.stdin.close()
            self.net.close()
        await self.announced.wait()  # any earlier, and Lyrion would start a short track before the adapter is ready
        self.sp.tell("DSCO", bytes([code]))

    def waiting(self):
        """Bytes of the original stream that are not played yet. Lyrion uses this to show radio titles at the right moment."""
        rest = len(self.proc.stdout._buffer) if self.proc else 0
        return self.bytes * (rest + len(self.head)) // max(1, self.total + rest)

    async def close(self):
        for t in (self.opening, self.feeder):
            if t and t is not asyncio.current_task():
                t.cancel()
        if self.net:
            self.net.close()
        await super().close()


class Speaker(Output):
    """One endless line of sound. Positions are frame numbers on it; self.out is the next one to send."""

    def __init__(self, *args, tell, **kw):
        super().__init__(*args, **kw)
        self.tell = tell  # sends a message to Lyrion
        self.cur = self.nxt = self.playing = self.task = None
        self.out = self.origin = self.tstart = 0  # origin: start of this timeline; tstart: start of this track
        self.skip = self.gap = 0  # frames to leave out, frames of silence to insert
        self.frozen = 0  # the audible position while nothing is sent
        self.hist, self.replay = collections.deque(), b""  # the last 3 s sent; what has to be sent again
        self.marks = []  # (frame, stream): where streams start
        self.running = self.sending = self.cur_started = False
        self.start_at, self.last, self.received = 0, 0.0, 0

    def unreachable(self):
        """The adapter can't be had."""

    def needs_link(self):
        return self.running

    # --- reports to Lyrion
    def stat(self, event, stamp=b"\0\0\0\0"):
        ms, src = self.elapsed(), self.cur
        full = min(src.waiting(), 2**22) if src else 0
        received = src.bytes if src else self.received
        ahead = max(0, self.out - self.heard()) * 8
        body = (event.encode(), 0, 0, 0, 2**22, full, received, 0xFFFF, jiffies(), 2**21, ahead, ms // 1000, 0, ms, stamp, 0)
        self.tell("STAT", struct.pack(">4s3BIIQHIIIIHI4sH", *body))

    def clocked(self):
        """The frame that is audible now. Below self.origin while the first packets are still on their way."""
        if not self.sending:
            return self.frozen
        return min(self.out, self.origin + int((time.monotonic() - self.srv.t0 - LEAD) * RATE))

    def heard(self):
        return max(self.origin, self.clocked()) if self.sending else self.frozen

    def elapsed(self):
        """Milliseconds into the track. From clocked(), because Lyrion compares rooms with this."""
        return max(0, (self.clocked() - self.tstart) * 1000 // RATE) if self.cur_started else 0

    def tick(self):
        """Also tells Lyrion what has just become audible."""
        super().tick()
        heard = self.clocked()
        while self.sending and self.marks and heard >= self.marks[0][0]:
            at, s = self.marks.pop(0)
            self.tstart, self.cur_started, s.started, self.playing = at + s.moved, True, True, s
            self.stat("STMs")
        s = self.playing
        if s and s.started and not s.done_sent and s.decoded():
            s.done_sent = True
            self.stat("STMd")  # Lyrion now sends the next track
        if self.sending and time.monotonic() - self.last > 1:
            self.last = time.monotonic()
            self.stat("STMt")

    # --- streams
    async def ready(self, s):
        if s.auto == 0:  # Lyrion says when to start, for example to match other rooms
            await self.linked_up()
            self.stat("STMl")
        elif not self.running and s is self.cur:
            self.go()

    def failed(self, s):
        self.forget(s)
        if s is self.nxt:
            self.nxt = None
        elif s is self.cur:
            self.cur = None
            if not self.sending:
                if self.task:
                    self.task.cancel()
                self.running = False
                self.set_state(STOPPED)

    def expect(self, s, at):
        self.marks.append((at, s))

    def forget(self, s):
        self.marks = [m for m in self.marks if m[1] is not s]

    async def add(self, s):
        old = self.cur
        if old and not self.sending and not old.opening.done() and not old.total:
            self.cur = s  # a redirected station: Lyrion replaces the request without a stop
            self.forget(old)
            self.expect(s, self.out)
            await old.close()
        elif self.running or self.cur:
            if self.nxt:
                await self.nxt.close()
            self.nxt = s
        else:
            self.cur = s
            self.expect(s, self.out)

    async def linked_up(self):
        """Wait for the adapter for as long as it takes. Lyrion's stop ends this."""
        self.wanted, since = True, time.monotonic()
        while True:
            problem = None
            try:
                return await self.link()
            except PlayError as e:
                problem = e
            if isinstance(problem, InUse) or time.monotonic() - since > GIVE_UP:
                self.log("cannot get the adapter, telling Lyrion to stop")  # else it would start to play hours later
                since = time.monotonic()
                self.unreachable()
            await asyncio.sleep(5)

    # --- start and stop
    def go(self, at=0):
        if not self.sending:
            self.start_at = at
        self.running = True
        self.set_state(PLAYING)
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.pump())
            self.task.add_done_callback(self.pump_ended)

    def pump_ended(self, task):
        if task.cancelled() or not task.exception() or task is not self.task:
            return
        self.log("playback failed:", repr(task.exception()))
        self.frozen = self.heard()
        self.sending = self.running = False
        self.set_state(STOPPED)
        self.stat("STMn")

    async def halt(self):
        """Silence at once. What was sent but not heard yet will be sent again."""
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.rewind()
        self.running = False
        if self.linked():
            self.srv.silence()

    async def quiet(self):
        await self.halt()  # Lyrion pauses too and may go on from here later, so the track stays
        self.set_state(PAUSED if self.cur else STOPPED)

    def rewind(self):
        self.frozen = self.heard()
        n = (self.out - self.frozen) * 4
        if n:
            self.replay = b"".join(self.hist)[-n:] + self.replay
            self.out = self.frozen
            self.hist.clear()
        self.sending = False

    async def drop_all(self):
        await self.halt()
        for s in (self.cur, self.nxt):
            if s:
                self.received = s.bytes
                await s.close()
        self.cur = self.nxt = self.playing = None
        self.replay, self.skip, self.gap, self.cur_started = b"", 0, 0, False
        self.hist.clear()
        self.marks.clear()
        self.set_state(STOPPED)

    async def close(self):
        await self.drop_all()
        await super().close()

    # --- the line of sound
    async def chunk(self):
        buf = bytearray()
        try:
            await self.collect(buf)
        except asyncio.CancelledError:
            self.replay = bytes(buf) + self.replay  # interrupted: nothing may get lost
            raise
        return bytes(buf[: len(buf) // 4 * 4])

    async def collect(self, buf):
        while len(buf) < CHUNK:
            need = CHUNK - len(buf)
            if self.gap:
                n = min(need // 4, self.gap)
                buf += bytes(n * 4)
                self.gap -= n
            elif self.replay:
                data, self.replay = self.replay[:need], self.replay[need:]
                buf += self.cut(data)
            elif self.cur:
                data = await self.cur.read(need)
                buf += self.cut(data)
                if len(data) < need:
                    s, self.cur = self.cur, None
                    self.received = s.bytes
                    await s.close()
            elif self.nxt and self.nxt.opening.done():
                self.cur, self.nxt = self.nxt, None
                self.expect(self.cur, self.out + len(buf) // 4)
            else:
                break

    def cut(self, data):
        n = min(self.skip, len(data) // 4)
        self.skip -= n
        return data[n * 4 :]

    async def begin(self):
        """Start a new timeline, at the moment that Lyrion asked for."""
        srv = self.srv
        await srv.begin()
        at, self.start_at = self.start_at, 0
        if at:  # a value of our own clock, as reported to Lyrion; our start delay comes on top
            ahead = ((at - jiffies() + 2**31) % 2**32 - 2**31) / 1000 + START_DELAY
            late = srv.t0 + LEAD - (time.monotonic() + ahead)
            if late < 0:
                srv.t0 -= late
                srv.start -= int(late * 1e6)
            else:  # leave out the beginning, so that the rooms match
                n = int(late * RATE)
                self.skip += n
                self.tstart -= n
                if self.marks:
                    self.marks[0][1].moved -= n
        self.origin = self.frozen = self.out
        self.sending = True

    async def pump(self):
        while True:
            await self.linked_up()
            srv = self.srv
            if not self.sending:
                while self.cur and not self.cur.opening.done():
                    await asyncio.wait({self.cur.opening})  # it can be replaced meanwhile
                if self.cur:
                    await self.cur.prime(1.0)
                await self.begin()
            buf = await self.chunk()
            if not buf:
                if self.heard() < self.out:
                    await asyncio.sleep(0.01)  # the next track may still arrive in time
                    continue
                self.tick()
                self.frozen, self.sending = self.out, False
                if self.nxt:  # it is late: silence, then go on as soon as it is there
                    self.log("waiting for the next stream")
                    await asyncio.wait({self.nxt.opening})
                    continue
                self.running = False
                self.set_state(STOPPED)
                self.stat("STMu")
                self.cur_started = False
                return
            if srv.behind() > 0.9:
                self.log("the source is too slow, collecting a new reserve")
                self.replay = buf + self.replay
                self.frozen, self.sending = self.out, False
                if self.cur:
                    await self.cur.prime(2.0)
                continue
            self.out += len(buf) // 4  # first, because a pause can interrupt the sending
            self.hist.append(buf)
            if len(self.hist) > 3 * RATE * 4 // CHUNK:
                self.hist.popleft()
            if not await srv.push(buf):
                self.log("the adapter disconnected, reconnecting")
                self.rewind()

    # --- commands from Lyrion
    async def strm(self, d, lyrion_ip):
        op, arg = chr(d[0]), struct.unpack(">I", d[14:18])[0]
        frames = arg * RATE // 1000
        if op == "t":
            return self.stat("STMt", d[14:18])
        async with self.busy:
            if op == "s":
                port, ip = struct.unpack(">H4s", d[18:24])
                self.stat("STMf")
                host = lyrion_ip if ip == b"\0\0\0\0" else ".".join(map(str, ip))
                await self.add(Stream(self, d, host, port, d[24:]))
                self.stat("STMc")
            elif op == "u":
                self.stat("STMr")
                self.go(arg)
            elif op == "p" and arg:  # wait a moment for the other rooms
                self.gap += frames
                self.tstart += frames
            elif op == "p":
                await self.halt()
                self.set_state(PAUSED)
                self.stat("STMp")
            elif op == "a":  # catch up with the other rooms
                self.skip += frames
                self.tstart -= frames
            elif op == "q":
                await self.drop_all()
                self.stat("STMf")
            elif op == "f" and self.nxt:
                s, self.nxt = self.nxt, None
                await s.close()
                self.stat("STMf")

    def audg(self, d):
        left, right, adjust = struct.unpack(">IIB", d[:9])
        v = volume_from_gain(max(left, right)) if adjust else 100
        if self.volume is None or volume_from_gain(GAINS[self.volume]) != v:  # quiet volumes share a gain
            self.set_volume(v)

    async def power(self, on):
        """Lyrion also sends this after every login."""
        if on:
            self.take()
        else:
            await self.release()


class Client:
    """The connection to Lyrion."""

    def __init__(self, host, make_speaker, ids, name, name_file=None, port=3483, http_port=9000, log=print):
        self.host, self.port, self.http_port, self.log = host, port, http_port, log
        self.mac, self.uid, self.name, self.name_file = ids.mac, bytes.fromhex(ids.device.replace("-", "")), name, name_file
        try:
            with open(name_file, encoding="utf-8") as f:
                self.name = str(json.load(f)["name"])[:60]  # renamed in Lyrion
        except (OSError, TypeError, ValueError, KeyError):
            pass
        self.w, self.known, self.tasks = None, False, set()
        self.sp = make_speaker(tell=self.tell)
        self.sp.pressed, self.sp.turned = self.pressed, self.turned
        self.sp.unreachable = lambda: self.keep(asyncio.to_thread(self.ask_quietly, "stop"))
        self.todo, self.worker = [], None  # commands from the buttons
        self.turning, self.held = False, None  # volume buttons: ignore Lyrion's echo meanwhile, but keep the last one

    def keep(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # --- Lyrion's JSON interface
    def ask(self, *cmd):
        """Blocks."""
        body = {"id": 1, "method": "slim.request", "params": [self.mac.hex(":"), list(cmd)]}
        url, head = f"http://{self.host}:{self.http_port}/jsonrpc.js", {"Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), head), timeout=5) as r:
            return json.load(r)["result"]

    def ask_quietly(self, *cmd):
        try:
            return self.ask(*cmd)
        except Exception as e:
            self.log("Lyrion did not answer", cmd[0], repr(e))
            return {}

    # --- buttons on the adapter
    def pressed(self, letter):
        name, cmd = BUTTONS.get(letter, (letter, None))
        self.log("button on the adapter:", name)
        if cmd and len(self.todo) < 8:
            self.todo.append((time.monotonic(), cmd))
            self.work()

    def turned(self, volume):
        self.turning = True
        self.todo = [x for x in self.todo if x[1][0] != "mixer"]  # only the last volume counts
        self.todo.append((time.monotonic(), ("mixer", "volume", str(volume))))
        self.work()

    def work(self):
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self.work_off())

    async def work_off(self):
        """One command after the other, in the order of the presses."""
        while self.todo or self.turning:
            while self.todo:
                t, cmd = self.todo.pop(0)
                if cmd[0] == "mixer":
                    self.held = None
                if time.monotonic() - t < 4:  # nothing old after Lyrion was away
                    await asyncio.to_thread(self.ask_quietly, *cmd)
            if self.turning:  # Lyrion's answers to earlier presses must not turn the volume back
                await asyncio.sleep(0.3)
                if not self.todo:
                    self.turning = False
                    held, self.held = self.held, None
                    if held:
                        self.sp.audg(held)

    # --- connection
    def tell(self, op, data):
        if self.w and not self.w.is_closing():
            self.w.write(op.encode() + struct.pack(">I", len(data)) + data)

    async def run(self):
        await self.sp.recover()
        ticker = asyncio.create_task(self.ticks())
        try:
            while True:
                try:
                    await self.session()
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
                    self.log("connection to Lyrion:", repr(e))
                self.w = None
                await asyncio.sleep(3)
        finally:
            ticker.cancel()
            if self.worker:
                self.worker.cancel()
            await self.sp.close()

    async def ticks(self):
        while True:
            await asyncio.sleep(0.05)
            try:
                self.sp.tick()
            except Exception as e:
                self.log("tick:", repr(e))

    async def session(self):
        r, self.w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        ip = self.w.get_extra_info("peername")[0]
        flags = 0x4000 if self.known else 0  # a reconnect, so that Lyrion does not start the track again
        self.tell("HELO", struct.pack(">BB6s16sHQ2s", 12, 0, self.mac, self.uid, flags, self.sp.received, b"EN") + CAPS.encode())
        self.log(f"connected to Lyrion at {ip}")
        again, self.known = self.known, True
        follow = asyncio.create_task(self.after_login(again))
        try:
            while True:
                n = struct.unpack(">H", await asyncio.wait_for(r.readexactly(2), 35))[0]
                d = await r.readexactly(n)
                try:
                    await self.handle(d[:4], d[4:], ip)
                except Exception as e:
                    self.log("command", d[:4], "failed:", repr(e))
        finally:
            follow.cancel()
            self.w.close()

    async def after_login(self, again):
        await asyncio.sleep(2)
        delay = (await asyncio.to_thread(self.ask_quietly, "playerpref", "startDelay", "?")).get("_p2")
        if str(delay or 0) == "0":  # other rooms must wait for us; tell Lyrion once, unless someone has set it
            await asyncio.to_thread(self.ask_quietly, "playerpref", "startDelay", str(round(START_DELAY * 1000)))
        if not again:
            return
        for _ in range(3):  # a restarted Lyrion doesn't know that we are still playing
            if not self.sp.running or (await asyncio.to_thread(self.ask_quietly, "mode", "?")).get("_mode") != "stop":
                return
            await asyncio.sleep(1)
        self.log("Lyrion says stopped, so stopping")
        async with self.sp.busy:
            await self.sp.drop_all()

    async def unfade(self):
        """Lyrion turns the volume to 0 before a pause. Go back to the real one, or the buttons would count from 0."""
        await asyncio.sleep(0.3)
        v = (await asyncio.to_thread(self.ask_quietly, "mixer", "volume", "?")).get("_volume")
        try:
            v = int(float(v))
        except (TypeError, ValueError):
            return
        if v > 0 and self.sp.state == PAUSED and not self.turning:  # below 0: muted in Lyrion
            self.sp.set_volume(min(100, v))

    async def handle(self, op, d, ip):
        sp = self.sp
        if op == b"strm":
            if d[:1] != b"t":
                self.log(
                    "Lyrion:",
                    {"s": "stream", "u": "start", "p": "pause", "q": "stop", "f": "flush", "a": "skip"}.get(chr(d[0]), d[:1]),
                )
            await sp.strm(d, ip)
            if d[:1] == b"p" and not any(d[14:18]):
                self.keep(self.unfade())
        elif op == b"audg":
            if self.turning:
                self.held = d
            else:
                sp.audg(d)
        elif op == b"aude":
            await sp.power(d[0] or d[1])
        elif op == b"cont":
            self.answer("cont", struct.unpack(">I", d[:4])[0])
        elif op == b"codc":
            self.answer("codec", d[:5].decode("latin-1"))
        elif op == b"setd" and d[:1] == b"\0":
            if len(d) > 1:
                self.rename(d[1:].rstrip(b"\0").decode("utf-8", "replace"))
            self.tell("SETD", b"\0" + self.name.encode() + b"\0")

    def answer(self, what, value):
        for s in (self.sp.nxt, self.sp.cur):
            if s and not getattr(s, what).done():
                return getattr(s, what).set_result(value)

    def rename(self, name):
        self.name = name
        if self.name_file:
            try:
                with open(self.name_file, "w", encoding="utf-8") as f:
                    json.dump({"name": name}, f)
            except OSError as e:
                self.log("cannot save the name:", e)
