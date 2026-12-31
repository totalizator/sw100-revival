"""A simulated adapter, which behaves like the real one as described in PROTOCOL.md. Loopback only.

Deliberately shares no code with sw100_revival/audiosync.py, so that a mistake there can't cancel itself out.
"""

import re, socket, struct, threading, time, uuid

SERVICE = "urn:schemas-frontier-silicon-com:fs_reference:fsaudsync:1"
# from the leader: type or highest value
COMMANDS = {
    "h": None,
    "l": None,
    "v": 65535,
    "m": 1,
    "p": None,
    "u": 2**32 - 1,
    "s": None,
    "z": 1,
    "a": str,
    "y": 2**32 - 1,
    "c": 3,
    "f": None,
}


class Adapter(threading.Thread):
    def __init__(
        self,
        ports,
        volume=20000,
        clock_error=3.7,
        drop=(),
        greet=True,
        saved_group=None,
        ignore_leave=False,
        die_after=None,
        lock_after=0,
        lose_after=None,
        muted=0,
        echo=False,
        steps=51,
        host="127.0.0.1",
        search="127.0.0.1",
        slow_join=0,
    ):
        super().__init__(daemon=True)
        self.slow_join = slow_join  # seconds between the invitation and the connection
        self.host, self.search = host, search  # its own address, and where it looks for a leader
        self.p, self.volume, self.clock_error, self.drop = ports, volume, clock_error, set(drop)
        self.greet, self.nvs, self.ignore_leave, self.die_after = greet, saved_group, ignore_leave, die_after
        self.echo, self.step, self.presses = echo, 65535 / steps, []
        self.steps = steps  # echo: report volumes set by the server, rounded, like the real one after joining
        self.muted = muted
        self.rejected = 0
        self.lost = False
        self.first_audio = None
        self.lose_after = lose_after  # lose_after: Wi-Fi drops once, this long after the first audio; group stays saved
        self.lock_after, self.locked, self.early, self.flushed, self.unflushed = (
            lock_after,
            False,
            0,
            set(),
            0,
        )  # the real one needs about 17 s
        self.timeline = []
        self.pcm, self.leads, self.commands, self.requests, self.errors = {}, [], [], [], []
        self.offset = None
        self.joins = 0
        self.volume_at_first_packet = None
        self.stop = threading.Event()
        self.join_s, self.audio_s, self.ssdp_s = (self._udp(x) for x in (ports.join, ports.audio, ports.client_ssdp))

    def _udp(self, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((self.host, port))
        s.settimeout(0.05)
        return s

    def clock(self):
        return time.time() + self.clock_error  # an unsynchronised device

    def server_time(self):
        return self.clock() + self.offset

    def press(self, *buttons):
        self.presses.extend(buttons)  # "B", "C", "D", "+" or "-"

    def close(self):
        self.stop.set()
        self.join(5)
        for s in (self.join_s, self.audio_s, self.ssdp_s):
            s.close()

    def run(self):
        try:
            while not self.stop.is_set():
                if not self.nvs:
                    self.wait_for_join()
                else:
                    ip = self.find_master()
                    if ip and self.sync_clock(ip):
                        self.session(ip)
        except Exception as e:
            self.errors.append(repr(e))
            raise

    def wait_for_join(self):
        try:
            d = self.join_s.recv(2048)
        except socket.timeout:
            return
        if d[:1] != b"J" or not 0x26 <= len(d) <= 0x26 + 0xFE:
            self.errors.append("bad join")
            return
        self.nvs = (uuid.UUID(d[1:37].decode()), d[37:].decode())
        self.joins += 1  # saved, also without power
        time.sleep(self.slow_join)

    def find_master(self):
        self.ssdp_s.sendto(
            f'M-SEARCH * HTTP/1.1\r\nMX: 3\r\nST: {SERVICE}\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n\r\n'.encode(),
            (self.search, self.p.ssdp),
        )
        end = time.time() + 0.5
        while time.time() < end and not self.stop.is_set():
            try:
                d, a = self.ssdp_s.recvfrom(4096)
            except (socket.timeout, ConnectionError):
                continue
            t = d.decode()
            if "ssdp:byebye" in t or not re.search(r"\r\n(ST|NT): *" + re.escape(SERVICE) + "\r\n", t):
                continue
            if not re.search(r"\r\nUSN: *uuid:[0-9a-fA-F-]{36}::", t) or "\r\nLOCATION:" not in t:
                self.errors.append("bad SSDP")
                continue
            extra = dict((k.strip(), v.strip()) for k, v in re.findall(r"\r\nX-([^:\r]+):([^\r]*)", t))
            if extra.get("AudioSync-Group-UUID", "").lower() == str(self.nvs[0]) and "AudioSync-Is-Group-Master" in extra:
                return a[0]

    def sync_clock(self, ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)

        def enc(t):
            return struct.pack("!II", int(t) + 0x83AA7E80, int(t % 1 * 2**32))

        def dec(b):
            a, f = struct.unpack("!II", b)
            return a - 0x83AA7E80 + f / 2**32

        try:
            t1 = self.clock()
            s.sendto(b"\x1b" + bytes(39) + enc(t1), (ip, self.p.ntp))
            d = s.recv(256)
            t4 = self.clock()
        except (socket.timeout, ConnectionError):
            return False
        finally:
            s.close()
        if len(d) < 48 or d[0] & 7 != 4 or d[0] >> 6 == 3:
            self.errors.append("bad NTP reply")
            return False
        if d[24:32] != enc(t1):
            self.errors.append("NTP originate not echoed")
            return False
        self.offset = ((dec(d[32:40]) - t1) + (dec(d[40:48]) - t4)) / 2
        return True

    def session(self, ip):
        try:
            c = socket.create_connection((ip, self.p.control), 2)
            c.settimeout(0.005)
        except ConnectionRefusedError:
            if not self.lost:
                raise
            return  # the old server is just closing: search again
        say = lambda ch, v="": c.sendall(ch.encode() + bytes([0x40 + len(str(v))]) + str(v).encode())
        echoes = []
        buf, heard, beat, expect, born = b"", time.time(), time.time(), None, time.time()
        self.audio_s.setblocking(False)
        try:
            while self.audio_s.recv(2048):  # sent to the session before, just as it ended
                pass
        except OSError:
            pass
        self.audio_s.settimeout(0.005)
        try:
            if self.greet:
                say("N", "Simulated")
                say("X", self.steps)
                say("V", self.volume)
                say("M", self.muted)
            while not self.stop.is_set():
                now = time.time()
                self.locked = now - born >= self.lock_after
                if self.die_after and now - born > self.die_after:
                    self.stop.set()
                    return
                if self.lose_after and self.first_audio and now - self.first_audio > self.lose_after:
                    self.lose_after = None
                    self.lost = True
                    return
                if now - heard > 8.0:
                    self.lost or self.errors.append("server heartbeat timed out")
                    return
                if now - beat > 4.0:
                    say("H")
                    beat = now
                while echoes and now >= echoes[0][0]:
                    say("V", echoes.pop(0)[1])  # a little late, as over Wi-Fi
                if self.presses:
                    b = self.presses.pop(0)
                    if b in "+-":
                        self.volume = min(
                            65535, max(0, int((round(self.volume / self.step) + (1 if b == "+" else -1)) * self.step))
                        )
                        say("V", self.volume)
                    else:
                        say("B", b)
                try:  # a repeated join while in the group changes nothing
                    self.join_s.setblocking(False)
                    self.join_s.recv(2048)
                except OSError:
                    pass
                finally:
                    self.join_s.settimeout(0.05)
                try:
                    d = c.recv(1024)
                    if not d:
                        return
                    buf += d
                    heard = now
                except socket.timeout:
                    pass
                while len(buf) >= 2 and len(buf) >= buf[1] - 0x3E:
                    ch, n, body = chr(buf[0]), buf[1] - 0x40, buf[2 : buf[1] - 0x3E].decode()
                    buf = buf[2 + n :]
                    lim = COMMANDS.get(ch, "unknown")
                    if lim == "unknown" or (lim is None) != (body == "") or (isinstance(lim, int) and not 0 <= int(body) <= lim):
                        self.errors.append(f"bad command {ch}{body}")
                        continue
                    self.commands.append((ch, body))
                    if ch == "v":
                        self.volume = int(body)
                        if self.echo:
                            self.volume = int(round(self.volume / self.step) * self.step)
                            echoes.append((time.time() + 0.3, self.volume))
                    if ch == "m":
                        self.muted = int(body)
                    if ch == "a":  # letter, then a decimal number
                        if re.fullmatch(r"[FA]\d{1,5}", body):
                            self.flushed.add(int(body[1:]))
                        else:
                            self.errors.append(f"bad audio command {body}")
                    if ch in "lf" and not self.ignore_leave:
                        self.nvs = None
                        return
                for _ in range(40):
                    try:
                        pkt = self.audio_s.recv(2048)
                    except socket.timeout:
                        break
                    expect = self.on_audio(pkt, expect, say)
        except ConnectionError:
            pass
        finally:
            c.close()

    def on_audio(self, d, expect, say):
        seq, kind = struct.unpack_from("<HH", d)
        hours, micros, rate, ch, frames = struct.unpack_from("<5I", d, 4)
        if seq in self.drop:
            self.drop.discard(seq)
            return expect  # simulated Wi-Fi loss
        if self.volume_at_first_packet is None:
            self.volume_at_first_packet = self.volume
        if kind != 2 or not ch or (len(d) - 24) // (2 * ch) != frames or len(d) > 1400:
            self.errors.append("bad audio packet")
            return expect
        if not self.pcm and seq not in self.flushed:  # all of them: the next one may already be here, if we are slow
            self.unflushed += 1  # no new-stream marker for the output
        if not self.locked:
            self.early += 1  # received, but it would stay silent
        now = self.server_time()
        sec = int(now)  # the driver's 32-bit sum
        delta = (micros % 10**6 - int(now % 1 * 1e6) + (hours * 3600 + micros // 10**6 - sec) * 10**6) & 0xFFFFFFFF
        delta -= (delta >> 31) << 32
        due = now + delta / 1e6
        if not 50_000 <= delta <= 5_000_000:
            self.rejected += 1  # the driver drops it silently
        self.first_audio = self.first_audio or time.time()
        self.pcm[seq] = self.last = d[24:]
        self.timeline.append((due, d[24:]))
        if expect is None:
            self.leads.append(due - now)
            return (seq + 1) & 0xFFFF
        gap = (seq - expect + 0x8000) % 0x10000 - 0x8000
        if gap < 0:
            return expect  # a resent packet
        self.leads.append(due - now)
        if gap:
            value = expect << 16 | (seq - 1) & 0xFFFF
            self.requests.append(value)
            say("R", value)
        return (seq + 1) & 0xFFFF
