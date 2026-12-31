"""The small parts: IDs, reading the adapter, stations, settings."""

import contextlib
import http.server
import io
import os
import stat
import tempfile
import threading
import unittest

from support import ROOT  # noqa: F401  (sets the path)

from sw100_revival import __main__ as main
from sw100_revival.adapter import Adapter, plain
from sw100_revival.identity import Identity
from sw100_revival.stations import Stations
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
        for bad in ([a, a], [{"name": "", "url": "http://a/"}], [{"name": "x", "url": "file:///etc/passwd"}], [{}]):
            with self.assertRaises((ValueError, KeyError)):
                s.replace(bad)
        self.assertEqual(s.items, [a, b])

    def test_a_damaged_station_file_is_left_alone(self):
        self.write("{oops")
        s = Stations(self.path, log=lambda *x: None)
        s.replace([{"name": "A", "url": "http://a/"}])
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
            with self.assertRaises(OSError):  # nobody listens there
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
