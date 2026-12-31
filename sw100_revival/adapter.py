"""Finds the adapter, and reads its state over its own web interface (FSAPI). This module never changes anything on it."""

import http.client
import re
import socket
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the adapter is in the local network: no proxy
STATS = "netremote.debug.astclient.debugstats."
INFO = {
    "name": "netRemote.sys.info.friendlyName",
    "model": "netRemote.sys.info.modelName",
    "firmware": "netRemote.sys.info.version",
    "signal": "netRemote.sys.net.wlan.rssi",
    "power": "netRemote.sys.power",
    "volume": "netRemote.sys.audio.volume",
    "clock_locked": "netremote.debug.sntpclient.synchronisedwithmaster",
    "packets_received": STATS + "numrxok",
    "packets_lost": STATS + "numlostpkts",
    "packets_repeated": STATS + "numrepeatrequests",
}


def plain(group_id):
    """Group IDs without dashes and in lower case, so that they can be compared."""
    return re.sub(r"[^0-9a-f]", "", str(group_id or "").lower())


class Adapter:
    """All methods block; call them with asyncio.to_thread. They raise OSError if the adapter doesn't answer."""

    def __init__(self, ip, port=80, pin="1234", timeout=5):
        self.ip, self.port, self.pin, self.timeout = ip, port, pin, timeout

    def get(self, node):
        """The value of a node, or None if the adapter doesn't have it."""
        url = f"http://{self.ip}:{self.port}/fsapi/GET/{node}?{urllib.parse.urlencode({'pin': self.pin})}"
        try:
            with OPENER.open(url, timeout=self.timeout) as r:
                root = ET.fromstring(r.read(65536))
        except (http.client.HTTPException, ET.ParseError) as e:
            raise OSError(f"unreadable answer from the adapter: {e}")
        value = root.find("value")
        if (root.findtext("status") or "").strip() != "FS_OK" or value is None or not len(value):
            return None
        text = (value[0].text or "").strip()
        return int(text) if value[0].tag[0] in "use" and re.fullmatch(r"-?\d+", text) else text

    def group(self):
        """The ID of the group the adapter is in, or an empty string."""
        return plain(self.get("netRemote.multiroom.group.id"))

    def clock_locked(self):
        return self.get(INFO["clock_locked"]) == 1

    def info(self):
        return {name: self.get(node) for name, node in INFO.items()}


def search(seconds=3):
    """The addresses of all devices in this network that have the same kind of module: a question to everybody, three times."""
    question = ["M-SEARCH * HTTP/1.1", "HOST: 239.255.255.250:1900", 'MAN: "ssdp:discover"', "MX: 2", "ST: ssdp:all", "", ""]
    found, start, asked = [], time.monotonic(), 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        while (now := time.monotonic() - start) < seconds:
            if asked < 3 and now >= asked * 0.4:
                s.sendto("\r\n".join(question).encode(), ("239.255.255.250", 1900))
                asked += 1
            s.settimeout(0.1)
            try:
                data, (ip, _) = s.recvfrom(4096)
            except socket.timeout:
                continue
            if b":fs_reference:" in data and ip not in found:
                found.append(ip)
    return found
