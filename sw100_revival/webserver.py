"""A small HTTP server for the home network. It refuses requests that a foreign website sends through a visitor's browser."""

import asyncio
import dataclasses
import functools
import ipaddress
import socket
import urllib.parse

REASONS = {
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found", 409: "Conflict",
    412: "Precondition Failed",
    500: "Internal Server Error",
    503: "Service Unavailable",
}
MAX_BODY = 2**18


@dataclasses.dataclass
class Request:
    method: str
    path: str  # without the query
    headers: dict  # names in lower case
    body: bytes
    peer: str  # address of the sender


@dataclasses.dataclass
class Response:
    code: int = 200
    body: str = ""
    headers: dict = dataclasses.field(default_factory=dict)


def host_name(netloc):
    try:
        return (urllib.parse.urlsplit("//" + netloc).hostname or "").lower()
    except ValueError:
        return ""


@functools.lru_cache
def own_names():
    """Slow if the network's name server is slow, so WebServer.start() calls it first, in a thread."""
    me = socket.gethostname().lower().split(".")[0]
    return {"localhost", me, me + ".local", socket.getfqdn().lower()}


def own_name(name):
    """Is this a name for a machine in the home network?

    A foreign website can point its own name at our address, and the browser then takes us for that website
    ("DNS rebinding"). It can't do that with a plain address, with this machine's name or with localhost."""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return name in own_names()


class WebServer:
    """routes: async functions that take a Request and return a Response, or None if it isn't theirs."""

    def __init__(self, ip, port, log=print):
        self.ip, self.port, self.log, self.routes = ip, port, log, []

    async def start(self):
        await asyncio.to_thread(own_names)
        self.server = await asyncio.start_server(self._connection, self.ip, self.port, limit=2**16)

    def stop(self):
        self.server.close()

    async def _connection(self, reader, writer):
        try:
            await asyncio.wait_for(self._handle(reader, writer), 20)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    async def _handle(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method, target, _ = head[0].split(" ", 2)
        headers = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in head[1:])}
        size = int(headers.get("content-length") or 0)
        if not 0 <= size <= MAX_BODY:
            raise ValueError("body too large")
        body = await reader.readexactly(size)
        request = Request(method, urllib.parse.urlsplit(target).path, headers, body, writer.get_extra_info("peername")[0])
        response = await self.answer(request)
        data = response.body.encode("utf-8", "replace")  # a broken character in a name must not break the page
        head = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "Content-Length": len(data),
            "Connection": "close",
            **response.headers,
        }
        lines = [f"HTTP/1.1 {response.code} {REASONS[response.code]}", *(f"{k}: {v}" for k, v in head.items())]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + (b"" if method == "HEAD" else data))
        await writer.drain()

    async def answer(self, request):
        host, origin = request.headers.get("host"), request.headers.get("origin")
        if host is not None and not own_name(host_name(host)):
            return Response(403)
        if origin is not None and origin != f"http://{host}":
            return Response(403)
        for route in self.routes:
            response = await route(request)
            if response:
                return response
        return Response(404)
