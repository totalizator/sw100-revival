"""The small parts: IDs, reading the adapter, stations, settings."""

import asyncio
import contextlib
import http.server
import io
import os
import socket
import stat
import tempfile
import threading
import unittest

from support import Media

from sw100_revival import __main__ as main
from sw100_revival.adapter import Adapter, plain
from sw100_revival.identity import Identity
from sw100_revival.source import Source, Track, allowed, seek_kind
from sw100_revival.stations import NotSaved, Stations
from sw100_revival.webserver import own_name

NODES = {
    "netRemote.sys.info.friendlyName": "<c8_array>Living room</c8_array>",
    "netRemote.sys.net.wlan.rssi": "<u8>71</u8>",
    "netRemote.multiroom.group.id": "<c8_array>ABCDEF01-0000-0000-0000-000000000001</c8_array>",
    "netremote.debug.sntpclient.synchronisedwithmaster": "<u8>1</u8>",
}


class Fsapi(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        value = NODES.get(self.path.split("?")[0].removeprefix("/fsapi/GET/"))
        status = "FS_OK" if value else "FS_NODE_DOES_NOT_EXIST"
        body = f"<fsapiResponse><status>{status}</status>{f'<value>{value}</value>' if value else ''}</fsapiResponse>"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def raw_server(case, answer):
    """The address of a server that always sends these bytes."""
    s = socket.create_server(("127.0.0.1", 0))
    case.addCleanup(s.close)

    def serve():
        with contextlib.suppress(OSError):
            while True:
                c, _ = s.accept()
                with c:
                    c.recv(4096)
                    c.sendall(answer)

    threading.Thread(target=serve, daemon=True).start()
    return s.getsockname()[1]


class Streams(unittest.TestCase):
    def test_where_a_stream_can_go_on_after_a_pause(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Media)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for path, kind in {
            "/a.wav": "skip",
            "/r/a.wav": "jump",
            "/live.m3u8": None,
            "/r/live.m3u8": None,
            "/live-qualities.m3u8": None,
            "/done.m3u8": "jump",
            "/done-qualities.m3u8": "jump",
            "/missing.wav": None,
        }.items():
            self.assertEqual(seek_kind(f"http://127.0.0.1:{server.server_address[1]}{path}"), kind, path)

    def test_stations_are_never_searched_for_a_position(self):
        for head in (b"ICY 200 OK\r\nicy-name:Old\r\n\r\n", b"HTTP/1.0 200 OK\r\nicy-name:x\r\nContent-Length: 99999999\r\n\r\n"):
            self.assertIsNone(seek_kind(f"http://127.0.0.1:{raw_server(self, head)}/"), head)

    def test_an_empty_line_in_a_title_ends_nothing(self):
        async def go():
            s = Source(Track())
            s.proc = type("", (), {"stderr": asyncio.StreamReader(), "stdout": type("", (), {"_buffer": b""})})
            s.proc.stderr.feed_data(b"[verbose] Metadata update for StreamTitle: a\n\nb\n[verbose] Metadata update for StreamTitle: c\n")
            s.proc.stderr.feed_eof()
            await s.listen()
            return [t for _, t in s.titles]

        self.assertEqual(asyncio.run(go()), ["a", "c"])

    def test_links(self):
        self.assertTrue(allowed("HTTP://radio.example/"))
        self.assertFalse(any(map(allowed, ("http://[", "file:///etc/passwd", "", "concat:a"))))


class Reading(unittest.TestCase):
    def test_information(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fsapi)
        server.asked = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            a = Adapter("127.0.0.1", server.server_address[1])
            info = a.info()
            self.assertEqual((info["name"], info["signal"], info["firmware"]), ("Living room", 71, None))
            self.assertEqual((a.group(), a.clock_locked()), ("abcdef01" + "0" * 23 + "1", True))
            self.assertTrue(all(x.startswith("/fsapi/GET/") for x in server.asked), "it must only read")
        finally:
            server.shutdown()
            server.server_close()
        with self.assertRaises(OSError):
            a.group()

    def test_an_unreadable_answer_counts_as_none(self):
        for answer in (b"", b"nonsense\r\n\r\n", b"HTTP/1.0 200 OK\r\n\r\n<oops"):
            with self.assertRaises(OSError):
                Adapter("127.0.0.1", raw_server(self, answer)).group()

    def test_group_ids_compare(self):
        self.assertEqual(plain("AB-c\n"), plain("abC"))
        self.assertEqual(plain(None), "")


class Files(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "x.json")

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_ids_are_kept_and_differ_between_installations(self):
        a = Identity.load(self.path)
        self.assertEqual(Identity.load(self.path), a)
        os.remove(self.path)
        b = Identity.load(self.path)
        self.assertFalse({a.group, a.device, a.renderer, a.player} & {b.group, b.device, b.renderer, b.player})
        self.assertEqual((len(a.mac), a.mac[0]), (6, 2))

    def test_damaged_ids_are_not_replaced_silently(self):
        for text in ("", "{}", "[]", '{"group": 1, "device": 2, "renderer": 3, "player": 4}'):
            self.write(text)
            with self.assertRaises(SystemExit):
                Identity.load(self.path)

    def test_stations(self):
        s = Stations(self.path)
        self.assertIsNone(s.pick())
        a, b = {"name": "A", "url": "http://a/"}, {"name": "Ż", "url": "https://b/"}
        s.replace([a, b])
        self.assertEqual([s.pick(x).title for x in (0, 1, -1)], ["A", "A", "Ż"])
        s.played("https://b/")
        s = Stations(self.path)
        self.assertEqual([s.pick(x).title for x in (0, 1, -1)], ["Ż", "A", "A"])
        for bad in ([a, a], [{"name": "", "url": "http://a/"}], [{"name": "x", "url": "file:///etc/passwd"}], [{}], [{"name": "x\ud83d", "url": "http://a/"}]):
            with self.assertRaises((ValueError, KeyError)):
                s.replace(bad)
        self.assertEqual(s.items, [a, b])

    def test_a_list_that_cannot_be_saved_stays_as_it_was(self):
        s = Stations(self.path)
        s.replace([{"name": "A", "url": "http://a/"}])
        s.path += "/no/folder"
        with self.assertRaises(NotSaved):
            s.replace([])
        self.assertEqual((len(s.items), s.revision), (1, 1))

    def test_a_damaged_station_file_is_left_alone(self):
        self.write("{oops")
        s = Stations(self.path, log=lambda *x: None)
        with self.assertRaises(NotSaved):
            s.replace([{"name": "A", "url": "http://a/"}])
        s.played("http://a/")  # only logged
        with open(self.path) as f:
            self.assertEqual(f.read(), "{oops")


class Start(unittest.TestCase):
    def test_adapter_address_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            main.main(["standalone"])
        self.assertIn("--adapter", err.getvalue())

    def test_names_of_this_house(self):
        self.assertTrue(all(map(own_name, ("192.0.2.1", "localhost", "::1"))))
        self.assertFalse(any(map(own_name, ("evil.example", "", "192.0.2.1.evil.example"))))

    def test_free_needs_no_state_folder(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "new")
            with self.assertRaisesRegex(SystemExit, "does not answer"):  # nobody listens there
                main.main(["free", "--adapter", "127.0.0.1", "--state", path])
            self.assertFalse(os.path.exists(path))
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                os.mkdir(path, 0o700)
                with open(os.path.join(path, "identity.json"), "w"):
                    pass
                main.main(["standalone", "--adapter", "127.0.0.1", "--state", path])
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
