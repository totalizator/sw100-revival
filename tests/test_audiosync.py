"""The protocol module against the simulated adapter."""

import asyncio
import time
import unittest
import uuid

from support import IDS, Simulated, free_ports, packets

from sw100_revival import audiosync as A


class Session(unittest.TestCase):
    def play(self, seconds=1.0, sound=True, join=True, ready=True, timeout=5, lock_timeout=30, cap=None, **simulated):
        ports = free_ports()
        self.a = a = Simulated(ports, **simulated)
        a.start()
        self.log, self.want, self.sent = [], packets(seconds), 0
        settings = dict(connect_timeout=timeout, lock_timeout=lock_timeout, settle=0.1, log=lambda *x: self.log.append(x))

        async def go():
            srv = A.Server("127.0.0.1", IDS, lambda: a.locked, ports, **settings)
            if cap:
                srv.volume_cap = cap
            try:
                if await srv.connect(join, ready) and sound:
                    await srv.begin()
                    for p in self.want:
                        if not await srv.push(p):
                            break
                        self.sent += 1
                    await srv.wait(srv.gone, 1.2)
            finally:
                await srv.disconnect()
            return srv

        try:
            return asyncio.run(go())
        finally:
            time.sleep(0.2)
            a.close()

    def assert_heard(self):
        self.assertEqual((self.a.errors, self.a.unflushed, self.a.rejected), ([], 0, 0))
        self.assertEqual([self.a.pcm.get(i) for i in range(len(self.want))], self.want)

    def test_plays_every_sample_on_time_then_leaves(self):
        srv = self.play(1.5)
        self.assert_heard()
        self.assertTrue(srv.left)
        self.assertIsNone(self.a.nvs)
        self.assertEqual(self.a.joins, 1)
        self.assertEqual(self.a.commands[:3], [("c", "0"), ("z", "0"), ("u", "0")])
        self.assertTrue(all(0.85 < x < 1.05 for x in self.a.leads), (min(self.a.leads), max(self.a.leads)))

    def test_lost_packets_are_sent_again(self):
        self.play(1.0, drop=(5, 40, 41, 42))
        self.assert_heard()
        self.assertEqual(self.a.requests, [5 << 16 | 5, 40 << 16 | 42])

    def test_a_loud_volume_is_lowered_before_the_sound(self):
        self.play(0.3, volume=65535)
        self.assertEqual(self.a.volume_at_first_packet, A.SAFE_VOLUME)

    def test_a_safe_volume_is_left_alone(self):
        self.play(0.3, volume=5000)
        self.assertEqual(self.a.volume, 5000)

    def test_connection_survives_past_the_heartbeat_timeout(self):
        srv = self.play(9.5)
        self.assert_heard()
        self.assertTrue(srv.left)
        self.assertGreaterEqual(self.a.commands.count(("h", "")), 2)

    def test_no_sound_without_a_reported_volume(self):
        srv = self.play(0.3, greet=False)
        self.assertEqual((self.sent, srv.left), (0, True))

    def test_clears_a_group_left_by_a_crash(self):
        srv = self.play(sound=False, join=False, ready=False, saved_group=(uuid.UUID(IDS.group), "x"))
        self.assertEqual((srv.joined, srv.left, self.a.nvs), (False, True, None))

    def test_leaves_when_stopped_right_after_the_invitation(self):
        """The adapter has saved the group by then, but it is not connected yet."""
        srv = self.play(sound=False, slow_join=1.2, timeout=0.3)
        self.assertEqual((self.a.joins, srv.left, self.a.nvs), (1, True, None))

    def test_an_unconfirmed_leave_is_reported(self):
        srv = self.play(0.3, ignore_leave=True)
        self.assertFalse(srv.left)
        self.assertIn("did not confirm", str(self.log))

    def test_a_vanishing_adapter_ends_the_stream(self):
        self.play(5, die_after=0.8)
        self.assertLess(self.sent, 200)
        self.assertIn("did not confirm", str(self.log))

    def test_sound_waits_for_the_clock(self):
        self.play(0.5, lock_after=3)
        self.assert_heard()
        self.assertEqual(self.a.early, 0)

    def test_no_sound_if_the_clock_never_locks(self):
        srv = self.play(0.5, lock_after=99, lock_timeout=1.5)
        self.assertEqual((self.sent, srv.left), (0, True))
        self.assertIn("never locked", srv.stage)


class Messages(unittest.TestCase):
    def test_other_machines_are_ignored(self):
        sent = []

        class Transport:
            def sendto(self, *a):
                sent.append(a)

        async def go():
            s = A.Server("127.0.0.1", IDS, lambda: True, free_ports(), log=lambda *a: None)
            search = f"M-SEARCH * HTTP/1.1\r\nST: {A.SERVICE}\r\n\r\n".encode()
            s.on_ssdp(Transport(), search, ("192.0.2.99", 1900))
            s.on_ntp(Transport(), b"\x1b" + bytes(47), ("192.0.2.99", 123))
            s.on_ssdp(Transport(), search.replace(b"fsaudsync", b"other"), ("127.0.0.1", 1900))
            self.assertEqual(sent, [])
            s.on_ssdp(Transport(), search, ("127.0.0.1", 1900))
            self.assertEqual(len(sent), 1)
            self.assertIn(IDS.group.encode(), sent[0][0])

        asyncio.run(go())

    def test_real_greeting(self):
        b = bytearray(b"cA0zA1uA0s@zA1h@")
        self.assertEqual(A.decode_cmds(b), [("c", "0"), ("z", "1"), ("u", "0"), ("s", ""), ("z", "1"), ("h", "")])
        self.assertFalse(b)
        self.assertEqual(b"".join(A.encode_cmd(c, 0) for c in "czu"), b"cA0zA0uA0")

    def test_split_messages(self):
        b = bytearray(b"VE12")
        self.assertEqual(A.decode_cmds(b), [])
        b += b"345H@"
        self.assertEqual(A.decode_cmds(b), [("V", "12345"), ("H", "")])

    def test_packet_time_fits_in_16_bits_of_hours(self):
        for us in (1_798_650_000_123_456, 2_500_000_000_000_000):
            t = A.packet_time(us)
            self.assertLess(t // 3_600_000_000, 65536)
            self.assertEqual((us - t) % (2**26 * 10**6), 0)


if __name__ == "__main__":
    unittest.main()
