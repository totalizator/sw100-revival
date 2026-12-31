"""A radio station for the tests: an MP3 in a loop, at normal speed, with a new title every 4 seconds."""

import http.server, sys, time

DATA, EVERY = open(sys.argv[1], "rb").read(), 8000


class Station(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        titles = self.headers.get("Icy-MetaData") == "1"
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("icy-name", "Test Radio")
        self.send_header("icy-br", "128")
        if titles:
            self.send_header("icy-metaint", str(EVERY))
        self.end_headers()
        t0, sent, shown = time.time(), 0, None
        try:
            while True:
                p = sent % (len(DATA) - EVERY)
                self.wfile.write(DATA[p : p + EVERY])
                sent += EVERY
                if titles:
                    title = ("First Song", "Second Song")[int((time.time() - t0) / 4) % 2]
                    m = f"StreamTitle='Tester - {title}';".encode() if title != shown else b""
                    shown = title
                    self.wfile.write(bytes([(len(m) + 15) // 16]) + m.ljust((len(m) + 15) // 16 * 16, b"\0"))
                time.sleep(max(0, t0 + sent / 16000 - 4 - time.time()))  # 4 s in advance, like real stations
        except OSError:
            pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.end_headers()


http.server.ThreadingHTTPServer(("", int(sys.argv[2]) if len(sys.argv) > 2 else 8000), Station).serve_forever()
