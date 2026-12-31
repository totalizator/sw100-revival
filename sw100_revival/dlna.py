"""Shows the player to DLNA apps such as BubbleUPnP as a UPnP MediaRenderer."""

import asyncio
import random
import re
import socket
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from . import __version__
from .audiosync import Udp
from .output import EMPTY, FIRST_VOLUME, PAUSED, STOPPED
from .source import Track, allowed
from .tracks import Refused
from .webserver import Response

DEVICE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVER = f"Linux UPnP/1.0 sw100-revival/{__version__}"
MIMES = """flac x-flac mpeg mp3 mp4 x-m4a aac x-aac vnd.dlna.adts ogg opus vorbis wav x-wav wave aiff x-aiff x-ms-wma x-ape
x-wavpack L16;rate=44100;channels=2 L16;rate=48000;channels=2"""
SINK = ",".join([f"http-get:*:audio/{m}:*" for m in MIMES.split()] + ["http-get:*:application/ogg:*"])
MAX_SUBSCRIBERS = 32
QUIET = ("GetPositionInfo", "GetTransportInfo", "GetVolume", "GetMute")  # apps ask these all the time: not logged
ERRORS = {
    401: "Invalid Action",
    402: "Invalid Args",
    501: "Action Failed",
    701: "Transition not available",
    710: "Seek mode not supported",
    711: "Illegal seek target",
    712: "Play mode not supported",
    718: "Invalid InstanceID",
}


class UpnpError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def hms(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def to_seconds(text):
    m = re.fullmatch(r"\+?(\d+):(\d\d?):(\d\d?(?:\.\d+)?)", (text or "").strip())
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def tag(element):
    return element.tag.rpartition("}")[2]


def parse_xml(data):
    if b"<!DOCTYPE" in data.upper():
        raise ValueError("DTD refused")
    return ET.fromstring(data)


def track_from(uri, meta):
    """A Track from an address and its DIDL-Lite description, which is optional."""
    if uri and not allowed(uri):
        raise UpnpError(402)
    track = Track(uri, meta=meta)
    try:
        for e in parse_xml(meta.encode()).iter():
            if tag(e) == "title" and not track.title:
                track.title = (e.text or "").strip()
            if tag(e) == "res" and ((e.text or "").strip() == uri or not track.mime):
                track.mime = ((e.get("protocolInfo") or "").split(":") + [""] * 3)[2]
                track.duration = to_seconds(e.get("duration")) or 0.0
    except (ET.ParseError, ValueError):
        pass
    return track


# ---------- description of the services ----------
# action: (inputs, outputs), each "Argument=StateVariable"
AVT = {
    "SetAVTransportURI": (
        "InstanceID=A_ARG_TYPE_InstanceID CurrentURI=AVTransportURI CurrentURIMetaData=AVTransportURIMetaData",
        "",
    ),
    "SetNextAVTransportURI": (
        "InstanceID=A_ARG_TYPE_InstanceID NextURI=NextAVTransportURI NextURIMetaData=NextAVTransportURIMetaData",
        "",
    ),
    "GetMediaInfo": (
        "InstanceID=A_ARG_TYPE_InstanceID",
        "NrTracks=NumberOfTracks MediaDuration=CurrentMediaDuration CurrentURI=AVTransportURI CurrentURIMetaData=AVTransportURIMetaData "
        "NextURI=NextAVTransportURI NextURIMetaData=NextAVTransportURIMetaData PlayMedium=PlaybackStorageMedium RecordMedium=RecordStorageMedium WriteStatus=RecordMediumWriteStatus",
    ),
    "GetTransportInfo": (
        "InstanceID=A_ARG_TYPE_InstanceID",
        "CurrentTransportState=TransportState CurrentTransportStatus=TransportStatus CurrentSpeed=TransportPlaySpeed",
    ),
    "GetPositionInfo": (
        "InstanceID=A_ARG_TYPE_InstanceID",
        "Track=CurrentTrack TrackDuration=CurrentTrackDuration TrackMetaData=CurrentTrackMetaData TrackURI=CurrentTrackURI "
        "RelTime=RelativeTimePosition AbsTime=AbsoluteTimePosition RelCount=RelativeCounterPosition AbsCount=AbsoluteCounterPosition",
    ),
    "GetDeviceCapabilities": (
        "InstanceID=A_ARG_TYPE_InstanceID",
        "PlayMedia=PossiblePlaybackStorageMedia RecMedia=PossibleRecordStorageMedia RecQualityModes=PossibleRecordQualityModes",
    ),
    "GetTransportSettings": (
        "InstanceID=A_ARG_TYPE_InstanceID",
        "PlayMode=CurrentPlayMode RecQualityMode=CurrentRecordQualityMode",
    ),
    "SetPlayMode": ("InstanceID=A_ARG_TYPE_InstanceID NewPlayMode=CurrentPlayMode", ""),  # Lyrion's UPnP bridge sends it
    "GetCurrentTransportActions": ("InstanceID=A_ARG_TYPE_InstanceID", "Actions=CurrentTransportActions"),
    "Play": ("InstanceID=A_ARG_TYPE_InstanceID Speed=TransportPlaySpeed", ""),
    "Pause": ("InstanceID=A_ARG_TYPE_InstanceID", ""),
    "Stop": ("InstanceID=A_ARG_TYPE_InstanceID", ""),
    "Seek": ("InstanceID=A_ARG_TYPE_InstanceID Unit=A_ARG_TYPE_SeekMode Target=A_ARG_TYPE_SeekTarget", ""),
    "Next": ("InstanceID=A_ARG_TYPE_InstanceID", ""),
    "Previous": ("InstanceID=A_ARG_TYPE_InstanceID", ""),
}
RCS = {
    "ListPresets": ("InstanceID=A_ARG_TYPE_InstanceID", "CurrentPresetNameList=PresetNameList"),
    "SelectPreset": ("InstanceID=A_ARG_TYPE_InstanceID PresetName=A_ARG_TYPE_PresetName", ""),
    "GetVolume": ("InstanceID=A_ARG_TYPE_InstanceID Channel=A_ARG_TYPE_Channel", "CurrentVolume=Volume"),
    "SetVolume": ("InstanceID=A_ARG_TYPE_InstanceID Channel=A_ARG_TYPE_Channel DesiredVolume=Volume", ""),
    "GetMute": ("InstanceID=A_ARG_TYPE_InstanceID Channel=A_ARG_TYPE_Channel", "CurrentMute=Mute"),
    "SetMute": ("InstanceID=A_ARG_TYPE_InstanceID Channel=A_ARG_TYPE_Channel DesiredMute=Mute", ""),
}
CMS = {
    "GetProtocolInfo": ("", "Source=SourceProtocolInfo Sink=SinkProtocolInfo"),
    "GetCurrentConnectionIDs": ("", "ConnectionIDs=CurrentConnectionIDs"),
    "GetCurrentConnectionInfo": (
        "ConnectionID=A_ARG_TYPE_ConnectionID",
        "RcsID=A_ARG_TYPE_RcsID AVTransportID=A_ARG_TYPE_AVTransportID ProtocolInfo=A_ARG_TYPE_ProtocolInfo "
        "PeerConnectionManager=A_ARG_TYPE_ConnectionManager PeerConnectionID=A_ARG_TYPE_ConnectionID Direction=A_ARG_TYPE_Direction Status=A_ARG_TYPE_ConnectionStatus",
    ),
}
SERVICES = {"AVTransport": AVT, "RenderingControl": RCS, "ConnectionManager": CMS}
TYPES = {
    "A_ARG_TYPE_InstanceID": "ui4",
    "NumberOfTracks": "ui4",
    "CurrentTrack": "ui4",
    "RelativeCounterPosition": "i4",
    "AbsoluteCounterPosition": "i4",
    "Volume": "ui2",
    "Mute": "boolean",
    "A_ARG_TYPE_ConnectionID": "i4",
    "A_ARG_TYPE_RcsID": "i4",
    "A_ARG_TYPE_AVTransportID": "i4",
}
ALLOWED = {
    "TransportState": "STOPPED PLAYING TRANSITIONING PAUSED_PLAYBACK NO_MEDIA_PRESENT",
    "TransportStatus": "OK ERROR_OCCURRED",
    "TransportPlaySpeed": "1",
    "CurrentPlayMode": "NORMAL",
    "A_ARG_TYPE_SeekMode": "REL_TIME ABS_TIME TRACK_NR",
    "A_ARG_TYPE_Channel": "Master",
    "A_ARG_TYPE_PresetName": "FactoryDefaults",
    "A_ARG_TYPE_Direction": "Input Output",
    "A_ARG_TYPE_ConnectionStatus": "OK ContentFormatMismatch InsufficientBandwidth UnreliableChannel Unknown",
}
EVENTED = {"SourceProtocolInfo", "SinkProtocolInfo", "CurrentConnectionIDs", "LastChange"}


def service_type(name):
    return f"urn:schemas-upnp-org:service:{name}:1"


def pairs(text):
    return [p.split("=") for p in text.split()]


def scpd(name):
    """The description of one service."""
    actions, used = [], [] if name == "ConnectionManager" else ["LastChange"]
    for action, (ins, outs) in SERVICES[name].items():
        args = ""
        for direction, spec in (("in", ins), ("out", outs)):
            for arg, var in pairs(spec):
                used.append(var)
                args += f"<argument><name>{arg}</name><direction>{direction}</direction>"
                args += f"<relatedStateVariable>{var}</relatedStateVariable></argument>"
        actions.append(f"<action><name>{action}</name><argumentList>{args}</argumentList></action>")
    table = ""
    for v in dict.fromkeys(used):
        extra = ""
        if v in ALLOWED:
            values = "".join(f"<allowedValue>{x}</allowedValue>" for x in ALLOWED[v].split())
            extra = f"<allowedValueList>{values}</allowedValueList>"
        if v == "Volume":
            extra = "<allowedValueRange><minimum>0</minimum><maximum>100</maximum><step>1</step></allowedValueRange>"
        events = "yes" if v in EVENTED else "no"
        table += f'<stateVariable sendEvents="{events}"><name>{v}</name>'
        table += f'<dataType>{TYPES.get(v, "string")}</dataType>{extra}</stateVariable>'
    return (
        '<?xml version="1.0" encoding="utf-8"?><scpd xmlns="urn:schemas-upnp-org:service-1-0">'
        "<specVersion><major>1</major><minor>0</minor></specVersion>"
        f'<actionList>{"".join(actions)}</actionList><serviceStateTable>{table}</serviceStateTable></scpd>'
    )


def description(name, device_id):
    services = "".join(
        f"<service><serviceType>{service_type(s)}</serviceType><serviceId>urn:upnp-org:serviceId:{s}</serviceId>"
        f"<SCPDURL>/{s}.xml</SCPDURL><controlURL>/{s}/control</controlURL><eventSubURL>/{s}/event</eventSubURL></service>"
        for s in SERVICES
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?><root xmlns="urn:schemas-upnp-org:device-1-0" '
        'xmlns:dlna="urn:schemas-dlna-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>'
        f"<device><deviceType>{DEVICE}</deviceType><friendlyName>{escape(name)}</friendlyName>"
        "<manufacturer>sw100-revival</manufacturer><modelName>sw100-revival</modelName>"
        f"<UDN>uuid:{device_id}</UDN><dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC><serviceList>{services}</serviceList></device></root>"
    )


def envelope(body):
    return (
        '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>{body}</s:Body></s:Envelope>'
    )


def fault(code):
    return Response(
        500,
        envelope(
            "<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>"
            f'<UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>{code}</errorCode>'
            f"<errorDescription>{ERRORS[code]}</errorDescription></UPnPError></detail></s:Fault>"
        ),
    )


# ---------- the renderer ----------
class Renderer:
    def __init__(self, player, web, device_id, name, ssdp_port=1900, log=print):
        self.player, self.web, self.id, self.name, self.ssdp_port, self.log = player, web, device_id, name, ssdp_port, log
        self.subscribers, self.last, self.ssdp, self.tasks = {}, {}, None, set()
        player.listeners.append(self.on_change)
        web.routes.append(self.route)

    async def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setblocking(False)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", self.ssdp_port))
        me = socket.inet_aton(self.web.ip)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton("239.255.255.250") + me)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, me)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        self.ssdp, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: Udp(self.on_search), sock=s)
        self.keep(self.advertise())

    def stop(self):
        if self.ssdp:
            self.notify("byebye")
            self.ssdp.close()
        for t in list(self.tasks):
            t.cancel()

    def keep(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    # --- discovery
    def targets(self):
        return ["upnp:rootdevice", f"uuid:{self.id}", DEVICE] + [service_type(s) for s in SERVICES]

    def ssdp_lines(self, target):
        usn = f"uuid:{self.id}" + ("" if target.startswith("uuid:") else f"::{target}")
        location = f"http://{self.web.ip}:{self.web.port}/device.xml"
        return [f"USN: {usn}", "CACHE-CONTROL: max-age=1800", f"LOCATION: {location}", f"SERVER: {SERVER}"]

    def ssdp_send(self, lines, addr):
        if not self.ssdp.is_closing():
            self.ssdp.sendto(("\r\n".join(lines) + "\r\n\r\n").encode(), addr)

    def notify(self, kind):
        for t in self.targets():
            lines = ["NOTIFY * HTTP/1.1", "HOST: 239.255.255.250:1900", f"NT: {t}", f"NTS: ssdp:{kind}", *self.ssdp_lines(t)]
            self.ssdp_send(lines, ("239.255.255.250", self.ssdp_port))

    async def advertise(self):
        for wait in (0.2, 1, 3):
            self.notify("alive")
            await asyncio.sleep(wait)
        while True:
            await asyncio.sleep(600)
            self.notify("alive")

    def on_search(self, transport, data, addr):
        lines = data.decode("latin-1").split("\r\n")
        if not lines[0].startswith("M-SEARCH"):
            return
        h = {k.strip().upper(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
        hits = [t for t in self.targets() if h.get("ST") in (t, "ssdp:all")]
        if hits and "ssdp:discover" in h.get("MAN", ""):
            delay = random.uniform(0, min(1.0, float(h["MX"]))) if h.get("MX", "").isdigit() else 0
            asyncio.get_running_loop().call_later(delay, self.answer_search, hits, addr)

    def answer_search(self, hits, addr):
        for t in hits:
            self.ssdp_send(["HTTP/1.1 200 OK", "EXT:", f"ST: {t}", *self.ssdp_lines(t)], addr)

    # --- requests
    async def route(self, request):
        service, _, what = request.path.strip("/").partition("/")
        if request.method in ("GET", "HEAD"):
            if service == "device.xml":
                return Response(200, description(self.name, self.id))
            if service.endswith(".xml") and service[:-4] in SERVICES:
                return Response(200, scpd(service[:-4]))
        elif service in SERVICES and what == "control" and request.method == "POST":
            return await self.control(service, request)
        elif service in SERVICES and what == "event" and request.method in ("SUBSCRIBE", "UNSUBSCRIBE"):
            return self.subscribe(service, request)

    async def control(self, service, request):
        if "soapaction" not in request.headers:  # a website can't add this header without our permission
            return Response(412)
        action = request.headers["soapaction"].strip('"').rpartition("#")[2]
        try:
            if action not in SERVICES[service]:
                raise UpnpError(401)
            try:
                call = next(e for e in parse_xml(request.body).iter() if tag(e) == action)
            except (ET.ParseError, ValueError, StopIteration):
                raise UpnpError(402)
            args = {tag(e): (e.text or "") for e in call}
            ins, outs = SERVICES[service][action]
            if any(k not in args for k, _ in pairs(ins) if not k.endswith("MetaData")):
                raise UpnpError(402)
            if args.get("InstanceID", "0").strip() != "0":
                raise UpnpError(718)
            if action not in QUIET:
                self.log(request.peer, action, args.get("CurrentURI") or args.get("Target") or args.get("DesiredVolume") or "")
            values = await getattr(self, "do_" + action)(args) or []
            out = "".join(f"<{k}>{escape(str(v))}</{k}>" for (k, _), v in zip(pairs(outs), values, strict=True))
            return Response(200, envelope(f'<u:{action}Response xmlns:u="{service_type(service)}">{out}</u:{action}Response>'))
        except UpnpError as e:
            return fault(e.code)
        except Refused as e:
            return fault(711 if e.reason == "bad position" else 701)
        except Exception as e:
            self.log(action, "failed:", repr(e))
            return fault(501)

    # --- actions
    async def do_SetAVTransportURI(self, a):
        await self.player.set_track(track_from(a["CurrentURI"].strip(), a.get("CurrentURIMetaData", "")))

    async def do_SetNextAVTransportURI(self, a):
        await self.player.set_next(track_from(a["NextURI"].strip(), a.get("NextURIMetaData", "")))

    async def do_Play(self, a):
        await self.player.play()

    async def do_Pause(self, a):
        await self.player.pause()

    async def do_Stop(self, a):
        await self.player.stop()

    async def do_Next(self, a):
        await self.player.skip()

    async def do_Previous(self, a):
        await self.player.seek(0.0)

    async def do_Seek(self, a):
        if a["Unit"] == "TRACK_NR":
            await self.player.seek(0.0)
        elif a["Unit"] in ("REL_TIME", "ABS_TIME"):
            await self.player.seek(to_seconds(a["Target"]))
        else:
            raise UpnpError(710)

    async def do_GetMediaInfo(self, a):
        t, n = self.player.track, self.player.next or Track()
        medium = "NETWORK" if t.uri else "NONE"
        return [int(bool(t.uri)), hms(t.duration), t.uri, t.meta, n.uri, n.meta, medium, "NOT_IMPLEMENTED", "NOT_IMPLEMENTED"]

    async def do_GetTransportInfo(self, a):
        return [self.player.state, self.player.status, "1"]

    async def do_GetPositionInfo(self, a):
        t, at = self.player.track, hms(self.player.position())
        return [int(bool(t.uri)), hms(t.duration), t.meta, t.uri, at, at, 2**31 - 1, 2**31 - 1]

    async def do_GetDeviceCapabilities(self, a):
        return ["NETWORK", "NOT_IMPLEMENTED", "NOT_IMPLEMENTED"]

    async def do_GetTransportSettings(self, a):
        return ["NORMAL", "NOT_IMPLEMENTED"]

    async def do_SetPlayMode(self, a):
        if a["NewPlayMode"] != "NORMAL":
            raise UpnpError(712)

    async def do_GetCurrentTransportActions(self, a):
        return [self.actions()]

    async def do_ListPresets(self, a):
        return ["FactoryDefaults"]

    async def do_SelectPreset(self, a):
        pass

    async def do_GetVolume(self, a):
        return [self.volume()]

    async def do_SetVolume(self, a):
        v = a["DesiredVolume"].strip()
        if not v.isdigit() or int(v) > 100:
            raise UpnpError(402)
        self.player.set_volume(int(v))

    async def do_GetMute(self, a):
        return [int(self.player.mute)]

    async def do_SetMute(self, a):
        self.player.set_mute(a["DesiredMute"].strip().lower() in ("1", "true", "yes"))

    async def do_GetProtocolInfo(self, a):
        return ["", SINK]

    async def do_GetCurrentConnectionIDs(self, a):
        return ["0"]

    async def do_GetCurrentConnectionInfo(self, a):
        return [0, 0, "", "", -1, "Input", "OK"]

    def volume(self):
        return FIRST_VOLUME if self.player.volume is None else self.player.volume

    def actions(self):
        known = {EMPTY: "", STOPPED: "Play,Seek", PAUSED: "Play,Stop,Seek"}
        return known.get(self.player.state, "Pause,Stop,Seek") + (",Next" if self.player.next else "")

    # --- events
    def variables(self, service):
        if service == "RenderingControl":
            return {"Volume": self.volume(), "Mute": int(self.player.mute)}
        t, n = self.player.track, self.player.next or Track()
        return {
            "TransportState": self.player.state,
            "TransportStatus": self.player.status,
            "TransportPlaySpeed": 1,
            "CurrentPlayMode": "NORMAL",
            "NumberOfTracks": int(bool(t.uri)),
            "CurrentTrack": int(bool(t.uri)),
            "CurrentTrackDuration": hms(t.duration),
            "CurrentMediaDuration": hms(t.duration),
            "AVTransportURI": t.uri,
            "AVTransportURIMetaData": t.meta,
            "CurrentTrackURI": t.uri,
            "CurrentTrackMetaData": t.meta,
            "NextAVTransportURI": n.uri,
            "NextAVTransportURIMetaData": n.meta,
            "CurrentTransportActions": self.actions(),
        }

    def properties(self, service, only=None):
        if service == "ConnectionManager":
            props = {"SourceProtocolInfo": "", "SinkProtocolInfo": SINK, "CurrentConnectionIDs": "0"}
        else:
            values = ""
            for k, v in (self.variables(service) if only is None else only).items():
                channel = ' channel="Master"' if k in ("Volume", "Mute") else ""
                values += f'<{k}{channel} val="{escape(str(v), {chr(34): "&quot;"})}"/>'
            kind = "RCS" if service == "RenderingControl" else "AVT"
            space = f"urn:schemas-upnp-org:metadata-1-0/{kind}/"
            props = {"LastChange": f'<Event xmlns="{space}"><InstanceID val="0">{values}</InstanceID></Event>'}
        body = "".join(f"<e:property><{k}>{escape(v)}</{k}></e:property>" for k, v in props.items())
        return f'<?xml version="1.0" encoding="utf-8"?><e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">{body}</e:propertyset>'

    def on_change(self):
        for service in ("AVTransport", "RenderingControl"):
            now, before = self.variables(service), self.last.get(service, {})
            self.last[service] = now
            new = {k: v for k, v in now.items() if before.get(k) != v}
            for sub in self.subscribers.values():
                if new and sub["service"] == service and not sub["queue"].full():
                    sub["queue"].put_nowait(self.properties(service, new))

    def subscribe(self, service, request):
        h, sid = request.headers, request.headers.get("sid")
        if request.method == "UNSUBSCRIBE":
            sub = self.subscribers.pop(sid, None)
            if sub:
                sub["task"].cancel()
            return Response(200 if sub else 412)
        m = re.fullmatch(r"(?i)second-(\d+)", h.get("timeout", ""))
        life = min(max(int(m[1]) if m else 1800, 60), 1800)
        until = time.monotonic() + life
        if sid:
            if sid not in self.subscribers:
                return Response(412)
            self.subscribers[sid]["until"] = until
            return Response(headers={"SID": sid, "TIMEOUT": f"Second-{life}"})
        urls = [urllib.parse.urlsplit(u) for u in re.findall(r"<([^>]+)>", h.get("callback", ""))]
        url = next((u for u in urls if u.scheme == "http" and u.hostname == request.peer), None)  # only call back who asked
        if not url or h.get("nt") != "upnp:event":
            return Response(412)
        for k in [k for k, s in self.subscribers.items() if s["until"] < time.monotonic()]:
            self.subscribers.pop(k)["task"].cancel()
        if len(self.subscribers) >= MAX_SUBSCRIBERS:
            return Response(503)
        sid, queue = f"uuid:{uuid.uuid4()}", asyncio.Queue(64)
        queue.put_nowait(self.properties(service))
        task = self.keep(self.deliver(sid, url, queue))
        self.subscribers[sid] = {"service": service, "queue": queue, "until": until, "task": task}
        return Response(headers={"SID": sid, "TIMEOUT": f"Second-{life}"})

    async def deliver(self, sid, url, queue):
        number = fails = 0
        await asyncio.sleep(0.1)  # let our answer to SUBSCRIBE arrive first
        while fails < 3:
            body = (await queue.get()).encode()
            if self.subscribers[sid]["until"] < time.monotonic():
                break
            try:
                await asyncio.wait_for(self.post_event(sid, url, number, body), 5)
                fails = 0
            except (OSError, asyncio.TimeoutError):
                fails += 1
            number = number + 1 if number < 2**32 - 1 else 1
        self.subscribers.pop(sid, None)

    async def post_event(self, sid, url, number, body):
        r, w = await asyncio.open_connection(url.hostname, url.port or 80)
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        head = [
            f"NOTIFY {path} HTTP/1.1",
            f"HOST: {url.netloc}",
            'CONTENT-TYPE: text/xml; charset="utf-8"',
            f"CONTENT-LENGTH: {len(body)}",
            "NT: upnp:event",
            "NTS: upnp:propchange",
            f"SID: {sid}",
            f"SEQ: {number}",
            "Connection: close",
        ]
        try:
            w.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
            await w.drain()
            await r.readline()
        finally:
            w.close()
