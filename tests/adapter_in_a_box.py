"""The simulated adapter with its real port numbers and its web interface, for test_program.py. Runs in its own network."""

import http.server
import json
import socket
import sys
import threading
import uuid

from support import Simulated

from sw100_revival.audiosync import PORTS

ME, GROUP = sys.argv[1], sys.argv[2:]
adapter = Simulated(
    PORTS, volume=9830, host=ME, search="239.255.255.250", saved_group=(uuid.UUID(GROUP[0]), "x") if GROUP else None
)


class Web(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        group = str(adapter.nvs[0]) if adapter.nvs else ""
        if self.path == "/test":
            a = adapter
            body = json.dumps(
                dict(group=group, joins=a.joins, packets=len(a.pcm), rejected=a.rejected, early=a.early, errors=a.errors)
            )
        else:
            value = f"<c8_array>{group}</c8_array>" if "group.id" in self.path else f"<u8>{int(adapter.locked)}</u8>"
            body = f"<fsapiResponse><status>FS_OK</status><value>{value}</value></fsapiResponse>"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def answer_searches():
    """Like the real one: also answers a search for everything."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("239.255.255.250", 1900))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton("239.255.255.250") + socket.inet_aton(ME))
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        data, asker = s.recvfrom(4096)
        if b"ST: ssdp:all" in data:
            for kind in ("upnp:rootdevice", "urn:schemas-frontier-silicon-com:fs_reference:fsapi:1"):
                out.sendto(f"HTTP/1.1 200 OK\r\nST: {kind}\r\n\r\n".encode(), asker)


threading.Thread(target=answer_searches, daemon=True).start()
adapter.start()
http.server.ThreadingHTTPServer((ME, 80), Web).serve_forever()
