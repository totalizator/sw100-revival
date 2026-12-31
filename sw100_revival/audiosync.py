"""The leader of an AudioSync group: sends our sound to one adapter, which plays along as a member.

AudioSync is the multiroom protocol of Frontier Silicon. PROTOCOL.md explains it. In short:
we invite the adapter (UDP 10002), it connects to us (TCP 10003) and asks for the time (UDP 123),
and then it plays the packets we send (UDP 10006), each at the moment stamped on it.

The adapter saves the group in its memory, so every session has to end with disconnect().
"""

import asyncio
import collections
import socket
import struct
import time

from .identity import GROUP_NAME

SERVICE = "urn:schemas-frontier-silicon-com:fs_reference:fsaudsync:1"
RATE, CHANNELS, FRAMES = 44100, 2, 344  # 344 stereo frames make a packet of 1400 bytes
HEADER = struct.Struct("<HHIIIII")  # number, type, hours, microseconds, rate, channels, frames
TYPE_PCM = 2
NTP_UNIX = 2208988800  # seconds between 1900 and 1970
STAMP_WRAP = 2**26  # seconds, about 777 days; see packet_time()
LEAD_US = 1_000_000  # a packet is sent this long before it is due
LEAD = LEAD_US / 1e6
FLUSH_WAIT = 0.3  # seconds, so that the flush is handled before the first packet
HEARTBEAT, CLIENT_TIMEOUT = 3.5, 8.0  # seconds
SAFE_VOLUME = 9830  # of 65535; the adapter is lowered to this as soon as it connects

Ports = collections.namedtuple("Ports", "join control audio ntp ssdp client_ssdp")
PORTS = Ports(10002, 10003, 10006, 123, 1900, 1900)


# ---------- messages ----------
def encode_cmd(char, value=None):
    data = b"" if value is None else str(value).encode("ascii")
    if len(char) != 1 or len(data) > 60:
        raise ValueError("bad command")
    return char.encode("ascii") + bytes([0x40 + len(data)]) + data


def decode_cmds(buf):
    """bytearray -> [(letter, text)]. An incomplete message stays in buf."""
    out = []
    while len(buf) >= 2:
        n = buf[1] - 0x40
        if not 0 <= n <= 60:
            raise ValueError(f"bad length byte 0x{buf[1]:02x}")
        if len(buf) < 2 + n:
            break
        out.append((chr(buf[0]), bytes(buf[2 : 2 + n]).decode("latin-1")))
        del buf[: 2 + n]
    return out


def build_join(group):
    if len(group) != 36:
        raise ValueError("bad group")
    return b"J" + group.encode("ascii") + GROUP_NAME.encode("ascii")


def build_packet(seq, play_us, pcm):
    """play_us: packet_time() of the moment at which the first frame should be heard."""
    frames, rest = divmod(len(pcm), 2 * CHANNELS)
    if rest or not 0 < frames <= FRAMES:
        raise ValueError("bad PCM length")
    hours, micros = divmod(play_us, 3_600_000_000)
    return HEADER.pack(seq & 0xFFFF, TYPE_PCM, hours & 0xFFFF, micros, RATE, CHANNELS, frames) + pcm


def packet_time(unix_us):
    """Unix time -> the time stamped on packets.

    The adapter keeps only 16 bits of the hours but compares with its full clock, so real Unix time
    (about 500,000 hours) never fits and every packet would be dropped without an error. Its sum in
    32-bit microseconds doesn't notice when whole steps of 2**26 seconds are missing.
    """
    return unix_us % (STAMP_WRAP * 1_000_000)


_EPOCH = time.time() - time.monotonic()


def clock():
    """The time we serve and stamp with: Unix time that never jumps, even if this machine's clock is set."""
    return _EPOCH + time.monotonic()


def ntp_time(t):
    sec = int(t)
    return struct.pack("!II", (sec + NTP_UNIX) & 0xFFFFFFFF, int((t - sec) * 2**32) & 0xFFFFFFFF)


def ntp_reply(request, received, now):
    if len(request) < 48 or request[0] & 7 != 3:
        return None
    poll = request[2] if request[2] < 128 else 6
    head = struct.pack("!BBbbII4s", (request[0] & 0x38) | 4, 1, poll, -20, 0, 0, b"LOCL")
    return head + ntp_time(received) + request[40:48] + ntp_time(received) + ntp_time(now())


def ssdp_message(ip, ids, kind):
    """kind: reply, alive or byebye."""
    usn = f"USN: uuid:{ids.device}::{SERVICE}"
    notify = ["NOTIFY * HTTP/1.1", "HOST: 239.255.255.250:1900", f"NTS: ssdp:{kind}", f"NT: {SERVICE}"]
    if kind == "byebye":
        lines = [*notify, usn]
    else:
        lines = ["HTTP/1.1 200 OK", "EXT:", f"ST: {SERVICE}"] if kind == "reply" else notify
        lines += [
            "CACHE-CONTROL: max-age=100",
            f"LOCATION: http://{ip}:80/device",
            "SERVER: FOS/1.0 UPnP/1.0 Jupiter/6.5",
            usn,
            "X-AudioSync-Protocol-ID: 1",
            f"X-AudioSync-Group-UUID: {ids.group}",
            f"X-AudioSync-Group-Name: {GROUP_NAME}",
            "X-AudioSync-Is-Group-Master: strong",
        ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


def is_search(data):
    lines = data.decode("latin-1").split("\r\n")
    fields = [(k.strip().upper(), v.strip()) for k, _, v in (x.partition(":") for x in lines[1:])]
    return lines[0].startswith("M-SEARCH") and ("ST", SERVICE) in fields


# ---------- the leader ----------
class Udp(asyncio.DatagramProtocol):
    def __init__(self, handler):
        self.handler = handler

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.handler(self.transport, data, addr)

    def error_received(self, exc):
        pass


def own_address(target):
    """The address of this machine as the target sees it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((target, 9))
        return s.getsockname()[0]


class Server:
    """One session with one adapter: connect(), then begin() and push() as often as needed, then disconnect()."""

    def __init__(self, target, ids, clock_locked, ports=PORTS, connect_timeout=75, lock_timeout=60, settle=2.0, log=print):
        self.target, self.ids, self.p, self.log = target, ids, ports, log
        self.clock_locked = clock_locked  # blocking call: does the adapter report that its clock is locked?
        self.timeout, self.lock_timeout, self.settle = connect_timeout, lock_timeout, settle
        self.ip = own_address(target)
        self.volume_cap = SAFE_VOLUME
        self.client = {}  # what the adapter reported last, by letter
        self.sent = collections.OrderedDict()  # the last packets, in case the adapter asks for them again
        self.writer = self.announcer = None
        self.closing = self.left = self.paused = False
        self.joined = 0.0  # when it was invited
        self.seq, self.start, self.frames, self.t0 = 0, 0, 0, 0.0
        self.stage = "starting"
        self.connected, self.greeted, self.synced, self.gone = (asyncio.Event() for _ in range(4))
        self._open = []

    def reported(self, char, text):
        """For subclasses: the adapter sent something other than a heartbeat."""

    def step(self, text):
        self.stage = text
        self.log(text)

    # --- requests from the adapter; other machines are ignored
    def on_ssdp(self, transport, data, addr):
        if addr[0] == self.target and is_search(data):
            transport.sendto(ssdp_message(self.ip, self.ids, "reply"), addr)

    def on_ntp(self, transport, data, addr):
        now = clock()
        reply = ntp_reply(data, now, clock) if addr[0] == self.target else None
        if reply:
            transport.sendto(reply, addr)
            self.synced.set()

    # --- control connection
    def send(self, char, value=None):
        if self.writer and not self.writer.is_closing():
            self.writer.write(encode_cmd(char, value))

    async def on_control(self, reader, writer):
        if writer.get_extra_info("peername")[0] != self.target or self.writer or self.closing:
            writer.close()  # closing: it must find our next session, not hang on to this one
            return
        self.writer, buf = writer, bytearray()
        self.connected.set()
        self.step("the adapter is connected")
        for char in "czu":
            self.send(char, 0)
        beat = asyncio.create_task(self.heartbeats())
        try:
            while data := await asyncio.wait_for(reader.read(1024), CLIENT_TIMEOUT):
                buf += data
                for char, text in decode_cmds(buf):
                    self.on_command(char, text)
        except asyncio.TimeoutError:
            self.log("no heartbeat from the adapter for 8 s")
        except (ConnectionError, ValueError) as e:
            self.log("control connection:", e)
        finally:
            beat.cancel()
            writer.close()
            self.writer = None
            self.gone.set()

    async def heartbeats(self):
        while True:
            await asyncio.sleep(HEARTBEAT)
            self.send("h")

    def on_command(self, char, text):
        if char == "H":
            return
        if char == "R":
            return self.resend(int(text) >> 16, int(text) & 0xFFFF)
        self.client[char] = text
        if char == "V":
            if int(text) > self.volume_cap:
                self.send("v", self.volume_cap)
            self.greeted.set()
        self.reported(char, text)

    def resend(self, first, last):
        for i in range(min(((last - first) & 0xFFFF) + 1, 256)):
            packet = self.sent.get((first + i) & 0xFFFF)
            if packet:
                self.audio.sendto(packet, (self.target, self.p.audio))

    # --- sockets
    def _udp(self, host, port, multicast=False):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setblocking(False)
        try:
            if multicast:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            if multicast:
                member = socket.inet_aton("239.255.255.250") + socket.inet_aton(self.ip)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, member)
        except OSError as e:
            s.close()
            raise OSError(f"cannot use UDP port {port}: {e.strerror or e}")
        return s

    async def open(self):
        async def add(sock, handler):
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: Udp(handler), sock=sock)
            self._open.append(transport)
            return transport

        loopback = self.target.startswith("127.")
        try:
            await add(self._udp(self.ip, self.p.ntp), self.on_ntp)
            ssdp = self._udp(self.ip, self.p.ssdp) if loopback else self._udp("", self.p.ssdp, multicast=True)
            self.ssdp = await add(ssdp, self.on_ssdp)
            self.audio = await add(self._udp(self.ip, 0), lambda *a: None)
            self._open.append(await asyncio.start_server(self.on_control, self.ip, self.p.control))
        except BaseException:
            self.close()
            raise

    def close(self):
        for x in self._open:
            x.close()

    def announce(self, kind="alive"):
        self.ssdp.sendto(ssdp_message(self.ip, self.ids, kind), (self.target, self.p.client_ssdp))

    async def keep_announcing(self):
        while True:
            self.announce()
            await asyncio.sleep(30)

    # --- session
    async def wait(self, event, seconds):
        try:
            await asyncio.wait_for(event.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def connect(self, join=True, ready=True):
        """Invite the adapter and wait until it can play. Always call disconnect() afterwards, also after a failure.

        join=False: don't invite it, but wait for an adapter that is still in this group.
        ready=False: don't wait until it can play."""
        await self.open()
        self.announcer = asyncio.create_task(self.keep_announcing())
        if join:
            await asyncio.sleep(1)  # it looks for us as soon as it gets the invitation
            self.audio.sendto(build_join(self.ids.group), (self.target, self.p.join))
            self.joined = time.monotonic()
            self.step("invited the adapter")
        if not await self.wait(self.connected, self.timeout):
            self.step("the adapter never connected")
            return False
        if not ready:
            return True
        if not await self.wait(self.greeted, 5):
            self.step("the adapter reported no volume")
            return False
        if not await self.wait(self.synced, 15):
            self.step("the adapter never asked for the time")
            return False
        if not await self.wait_for_lock():
            return False
        await asyncio.sleep(self.settle)
        return not self.gone.is_set()

    async def wait_for_lock(self):
        """It measures our clock 8 times, once a second, sets its own, and measures 8 more times: about 17 s."""
        self.step("waiting for the adapter's clock")
        end = time.monotonic() + self.lock_timeout
        while time.monotonic() < end and not self.gone.is_set():
            try:
                if await asyncio.to_thread(self.clock_locked):
                    return True
            except OSError as e:
                self.log("cannot read the clock's state:", e)
            await asyncio.sleep(1)
        self.step("the adapter's clock never locked")
        return False

    async def leave(self):
        if not self.writer:
            return
        self.send("s")
        self.send("l")
        self.announce("byebye")
        for _ in range(100):  # the adapter closes the connection when it has left
            if not self.writer:
                self.left = True
                return
            await asyncio.sleep(0.05)

    async def disconnect(self):
        try:
            if self.joined:  # just invited: it will come, and only then can we make it leave
                await self.wait(self.connected, max(0, self.joined + 3 - time.monotonic()))
            self.closing = True
            if self.announcer:
                self.announcer.cancel()
            await self.leave()
        finally:
            self.closing = True
            self.close()
            if self.writer:
                self.writer.close()
            await asyncio.sleep(0.05)  # asyncio frees the ports a moment later; the next session needs them
            if (self.joined or self.connected.is_set()) and not self.left:
                self.log("the adapter did not confirm that it left the group")

    # --- sound: one timeline per stream; the packet numbers go on for the whole session
    async def begin(self):
        """Start a new timeline. The first push() is heard LEAD seconds after this returns."""
        self.pause(False)
        self.silence()
        await asyncio.sleep(FLUSH_WAIT)
        self.start = packet_time(int(clock() * 1e6) + LEAD_US)
        self.t0, self.frames = time.monotonic(), 0

    def silence(self):
        """Drop everything the adapter has not played yet."""
        self.send("a", f"F{self.seq & 0xFFFF}")

    def pause(self, on):
        """Only for the adapter's light, which blinks during a pause. silence() is what stops the sound."""
        if on != self.paused:
            self.paused = on
            self.send(*("p",) if on else ("u", 0))

    def behind(self):
        """Seconds by which the next packet is late; negative: early."""
        return time.monotonic() - self.t0 - self.frames / RATE

    async def push(self, pcm):
        """Send one packet at its time. False once the adapter is gone."""
        delay = -self.behind()
        if delay > 0:
            await asyncio.sleep(delay)
        elif self.seq % 64 == 0:
            await asyncio.sleep(0)  # let others run while catching up
        if self.gone.is_set():
            return False
        packet = build_packet(self.seq, self.start + self.frames * 1_000_000 // RATE, pcm)
        self.audio.sendto(packet, (self.target, self.p.audio))
        self.sent[self.seq & 0xFFFF] = packet
        if len(self.sent) > 512:
            self.sent.popitem(last=False)
        self.seq += 1
        self.frames += len(pcm) // 4
        return True
