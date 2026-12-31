"""Starts the player.

python3 -m sw100_revival find                                    look for the adapter in this network
python3 -m sw100_revival standalone --adapter YOUR_ADAPTER_IP    play from the web page and from DLNA apps
python3 -m sw100_revival lyrion --adapter YOUR_ADAPTER_IP        be a player in Lyrion Music Server
python3 -m sw100_revival free --adapter YOUR_ADAPTER_IP          end a group that the adapter is stuck in
"""

import argparse
import asyncio
import dataclasses
import json
import os
import signal
import uuid

from . import __version__
from .adapter import Adapter, plain, search
from .audiosync import own_address
from .dlna import Renderer
from .identity import Identity
from .output import Link
from .slimproto import Client, Speaker
from .stations import Stations
from .tracks import TrackPlayer
from .web import LyrionControl, Page, StandaloneControl
from .webserver import WebServer



def log(*x):
    print(*x, flush=True)


class SavedVolume:
    """Remembers the volume of the standalone player."""

    def __init__(self, path, player):
        self.path, self.player = path, player
        try:
            with open(path, encoding="utf-8") as f:
                player.volume = max(0, min(100, int(json.load(f)["volume"])))
        except (OSError, TypeError, ValueError, KeyError):
            pass  # nothing remembered
        self.saved = player.volume
        player.listeners.append(self.save)

    def save(self):
        if self.player.volume in (None, self.saved):
            return
        self.saved = self.player.volume
        try:
            with open(self.path + ".new", "w", encoding="utf-8") as f:
                json.dump({"volume": self.saved}, f)
            os.replace(self.path + ".new", self.path)
        except OSError as e:
            self.player.log("cannot save the volume:", e)


async def ticks(output):
    while True:
        await asyncio.sleep(0.05)
        try:
            output.tick()
        except Exception as e:
            output.log("tick:", repr(e))


async def standalone(a, ids, make_link, adapter):
    stations = Stations(os.path.join(a.state, "stations.json"), log)
    player = TrackPlayer(make_link, adapter, plain(ids.group), idle=a.idle, max_volume=a.max_volume, log=log, stations=stations)
    SavedVolume(os.path.join(a.state, "volume.json"), player)
    web = WebServer(own_address(a.adapter), a.port, log)
    renderer = Renderer(player, web, ids.renderer, a.name, log=log)
    if a.web:
        Page(web, StandaloneControl(player), adapter, a.name, log)
    ticker = None
    try:
        await web.start()
        await renderer.start()
        log(f"{a.name}: ready for DLNA apps on {web.ip}:{web.port}")
        if a.web:
            log(f"web page: http://{web.ip}:{web.port}/")
        player.take()
        ticker = asyncio.create_task(ticks(player))
        await asyncio.Event().wait()
    finally:
        if ticker:
            ticker.cancel()
        renderer.stop()
        await player.close()


async def lyrion(a, ids, make_link, adapter):
    def make_speaker(tell):
        return Speaker(make_link, adapter, plain(ids.group), idle=a.idle, max_volume=a.max_volume, log=log, tell=tell)

    client = Client(a.lyrion, make_speaker, ids, a.name, os.path.join(a.state, "name.json"), log=log)
    if a.web:
        web = WebServer(own_address(a.adapter), a.port, log)
        Page(web, LyrionControl(client), adapter, a.name, log)
        await web.start()
        log(f"web page: http://{web.ip}:{web.port}/")
    await client.run()


async def free(a, adapter):
    """End the group the adapter is in, whoever made it. There is no password on groups."""
    try:
        group = await asyncio.to_thread(adapter.group)
    except OSError as e:
        raise SystemExit(f"The adapter does not answer at {a.adapter}: {getattr(e, 'reason', e)}")
    ids = os.path.join(a.state, "identity.json")
    if a.ours and group and not (os.path.exists(ids) and group == plain(Identity.load(ids).group)):
        return log("The adapter is in another program's group. Left alone.")
    if not group:
        return log("The adapter is in no group.")
    ids = dataclasses.replace(Identity.new(), group=str(uuid.UUID(group)))
    link = Link(a.adapter, ids, adapter.clock_locked, log=log)
    try:
        await link.connect(join=False, ready=False)
    finally:
        await link.disconnect()
    if not link.left:
        raise SystemExit("The adapter did not leave. Unplug it for 10 seconds and try again.")
    log("Done: the adapter is free.")


def find():
    found = search()
    for ip in found:
        try:
            info = Adapter(ip).info()
            log(f"{ip}  {info['name']}, firmware {info['firmware']}")
        except OSError:
            log(f"{ip}  (does not answer questions)")
    if not found:
        raise SystemExit(
            "No adapter answered. Does it have power, and is it in the same network? "
            "A firewall on this machine can also hide it. Your router shows its address too."
        )


async def start(a):
    task = asyncio.current_task()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(s, task.cancel)
    adapter = Adapter(a.adapter)
    try:
        if a.mode == "free":
            return await free(a, adapter)
        ids = Identity.load(os.path.join(a.state, "identity.json"))

        def make_link():
            return Link(a.adapter, ids, adapter.clock_locked, log=lambda *x: log("[adapter]", *x))

        await {"standalone": standalone, "lyrion": lyrion}[a.mode](a, ids, make_link, adapter)
    except asyncio.CancelledError:
        log("stopped")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sw100_revival", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("find", "standalone", "lyrion", "free"))
    ap.add_argument("--adapter", help="IP address of the SW100M; the command find shows it")
    ap.add_argument("--state", default=os.path.expanduser("~/.local/state/sw100-revival"), help="folder for IDs, name and volume")
    ap.add_argument("--name", default="SW100M", help="name shown in Lyrion or in DLNA apps")
    ap.add_argument("--port", type=int, default=49494, help="port of the web page and of DLNA")
    help_web = "serve the web page; it has no password, so use it in a home network only"
    ap.add_argument("--web", nargs="?", choices=("yes", "no"), const="yes", default="no", help=help_web)
    ap.add_argument("--lyrion", default="127.0.0.1", help="address of the Lyrion server")
    help_volume = "percent of the adapter's own volume at 100 (default 55: it crackled above about 60)"
    ap.add_argument("--max-volume", type=int, default=55, choices=range(1, 101), metavar="1-100", help=help_volume)
    help_idle = "seconds without music before the adapter is given back to Spotify Connect (default: practically never)"
    ap.add_argument("--idle", type=float, default=999999, help=help_idle)
    ap.add_argument("--ours", action="store_true", help="only with free: only if the group is the one this program made")
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)
    a.web = a.web == "yes"
    if a.mode == "find":
        return find()
    if not a.adapter:
        ap.error("--adapter is missing: the IP address of the SW100M")
    if a.mode != "free":
        os.makedirs(a.state, mode=0o700, exist_ok=True)
    asyncio.run(start(a))


if __name__ == "__main__":
    main()
