"""Turns a link into sound: one ffmpeg per track, which decodes ahead."""

import asyncio
import re
import sys
import urllib.parse
import urllib.request

from .audiosync import FRAMES, LEAD, RATE
from .output import PlayError

CHUNK = FRAMES * 4  # bytes in one packet


class Track:
    def __init__(self, uri="", title="", mime="", duration=0.0, meta=""):
        self.uri, self.title, self.mime, self.duration, self.meta = uri, title, mime, duration, meta
        self.live = False  # a radio station: it has no end and no positions. Known once it has started


def allowed(url):
    try:
        return urllib.parse.urlsplit(url).scheme.lower() in ("http", "https")
    except ValueError:  # http://[
        return False


def stream_url(track):
    """Links to radio stations often lead to a small playlist file: use the first address in it. HLS is left to ffmpeg."""
    kind, path = track.mime.lower(), urllib.parse.urlsplit(track.uri).path.lower()
    if not path.endswith((".m3u", ".pls")) and kind not in ("audio/x-mpegurl", "audio/mpegurl", "audio/x-scpls"):
        return track.uri
    with urllib.request.urlopen(track.uri, timeout=10) as r:
        text = r.read(65536).decode("utf-8", "replace")
    if "#EXT-X-" in text:
        return track.uri
    pls = "[playlist]" in text.lower()
    for line in text.splitlines():
        m = re.match(r"File\d+\s*=\s*(\S.*)" if pls else r"([^#\s].*)", line.strip(), re.I)
        if m:
            url = urllib.parse.urljoin(track.uri, m[1].strip())
            if allowed(url):
                return url
    raise PlayError("the playlist has no usable address")


def seek_kind(url):
    """Can we start in the middle? jump: the server supports it; skip: decode and discard; None: no, or a live stream."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=0-0"}), timeout=10) as r:
            hls = "mpegurl" in r.headers.get_content_type() or urllib.parse.urlsplit(r.url).path.lower().endswith(".m3u8")
            if not hls:
                if any(k.lower().startswith("icy-") for k in r.headers):
                    return None
                return "jump" if r.status == 206 else "skip" if r.headers.get("Content-Length") else None
        for _ in range(2):  # a list of qualities leads to the list of pieces; only a finished one has an end mark
            with urllib.request.urlopen(url, timeout=10) as r:
                text, url = r.read(2**20).decode("utf-8", "replace"), r.url
            if "#EXT-X-STREAM-INF" not in text:
                return "jump" if "#EXT-X-ENDLIST" in text else None
            url = urllib.parse.urljoin(url, next(x.strip() for x in text.splitlines() if x.strip() and x.strip()[0] != "#"))
            if not allowed(url):
                return None
    except Exception:  # ffmpeg understands more servers than Python does, for example old Shoutcast: let it try from the start
        pass
    return None


class Source:
    """Decodes up to about 24 s ahead, so that a slow network doesn't interrupt the music."""

    # Only network protocols: a link must not be able to make ffmpeg read local files.
    NETWORK = "-protocol_whitelist http,https,tcp,tls,crypto -rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5".split()
    OUTPUT = f"-map 0:a:0 -f s16le -ar {RATE} -ac 2 pipe:1".split()

    def __init__(self, track, pos=0.0):
        self.track, self.pos = track, pos
        self.proc, self.head, self.total = None, b"", 0  # head: decoded but not used yet
        self.titles, self.listener = [], None  # [(bytes of sound before it, title)], from radio stations
        self.station = self.endless = False  # does it look like a radio station? Does ffmpeg know no length?

    async def start(self):
        url = await asyncio.to_thread(stream_url, self.track)
        mime, before, after = self.track.mime.lower(), [], []
        if mime.startswith("audio/l16"):  # raw sound without a header
            p = dict(x.strip().split("=", 1) for x in mime.split(";")[1:] if "=" in x)
            before = ["-f", "s16be", "-ar", str(int(p.get("rate", 44100))), "-ac", str(int(p.get("channels", 2)))]
        elif "wav" in mime or url.lower().endswith(".wav"):  # else a live WAV starts 3 s late
            before = ["-analyzeduration", "1000000", "-probesize", "200000"]
        if self.pos:
            kind = await asyncio.to_thread(seek_kind, url)
            if not kind:
                self.pos = 0.0
            else:
                (before if kind == "jump" else after).extend(["-ss", f"{self.pos:.3f}"])
        await self.run([*self.NETWORK, *before, "-i", url, *after])
        return self

    async def run(self, args, stdin=asyncio.subprocess.DEVNULL):
        cmd = ["ffmpeg", "-loglevel", "level+verbose", "-nostats", "-nostdin", *args, *self.OUTPUT]
        pipe = asyncio.subprocess.PIPE
        self.proc = await asyncio.create_subprocess_exec(*cmd, stdin=stdin, stdout=pipe, stderr=pipe, limit=2**21)
        self.listener = asyncio.create_task(self.listen())

    async def listen(self):
        """ffmpeg's messages: titles, the station's own name, and errors for the log."""
        async for line in self.proc.stderr:
            line = line.decode("utf-8", "replace").rstrip()
            if re.match(r"\[info\] +icy-|\[info\] Input #0, hls", line):
                self.station = True
            elif re.match(r"\[info\] +Duration: N/A", line):
                self.endless = not self.track.duration
            if self.station and self.endless:
                self.track.live = True
            m = re.search(r"Metadata update for StreamTitle: (.*)", line)
            if m:
                self.titles.append((self.total + len(self.proc.stdout._buffer), m[1].strip()))
            elif not self.track.title and (m := re.match(r"\[info\] +icy-name *: (.*)", line)):
                self.track.title = m[1].strip()[:100]
            elif "[error]" in line or "[fatal]" in line:
                print(line, file=sys.stderr, flush=True)

    def title(self):
        """The title that can be heard now."""
        heard = self.total - len(self.head) - int(LEAD * RATE) * 4
        while len(self.titles) > 1 and self.titles[1][0] <= heard:
            self.titles.pop(0)
        return self.titles[0][1] if self.titles else ""

    async def _more(self, n):
        try:
            data = await self.proc.stdout.readexactly(n)
        except asyncio.IncompleteReadError as e:
            data = e.partial
        self.total += len(data)
        self.head += data

    async def prime(self, seconds):
        """Collect a reserve before the music starts."""
        await self._more(int(seconds * RATE) * 4)

    async def read(self, n):
        """Exactly n bytes, or fewer at the end of the track."""
        if len(self.head) < n:
            await self._more(n - len(self.head))
        data, self.head = self.head[:n], self.head[n:]
        return data

    def decoded(self):
        """Is the whole track in memory?"""
        return self.proc.returncode is not None

    async def close(self):
        if self.listener:
            self.listener.cancel()
        if self.proc:
            if self.proc.returncode is None:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            self.proc._transport.close()  # drops the unread sound too
            await self.proc.wait()
