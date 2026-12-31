# sw100-revival

Brings a silent Philips SW100M Spotify adapter back to life on its original firmware, without opening it. Plays your own music and internet radio, on its own or with Lyrion Music Server.

> **Not released yet.** It plays on a real SW100M, both on its own and with Lyrion Music Server. The first release follows soon.

**The web page, on a phone and in a browser**

<p>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/web-phone-dark.png"><img src="docs/web-phone.png" alt="The web page in Chrome on Android: a radio station is playing, with song title, saved stations, play buttons and volume" width="24%"></picture>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/web-desktop-dark.png"><img src="docs/web-desktop.png" alt="The same page in a desktop browser" width="72%"></picture>
</p>

**In Lyrion Music Server, choose it from the list of players**

<p>
<img src="docs/lyrion-phone.png" alt="Lyrion's web player on a phone, with the list of players open and SW100M selected" width="24%">
<img src="docs/lyrion-desktop.png" alt="The same list in a desktop browser" width="72%">
</p>

<sub>Real screenshots, taken with the simulated adapter from the tests. The addresses are examples. Lyrion is shown with the [Material Skin](https://github.com/CDrummond/lms-material). [Credits for the album covers](docs/CREDITS.md).</sub>

<!-- A photo of the adapter will come here: docs/adapter.jpg -->

## Which devices?

| Device | Works? |
|---|---|
| Philips SW100M adapter | Yes. Developed with an SW100M/10, firmware 2.8.104 |
| Philips SW750M speaker | Should work: its firmware uses the same protocol. Not tested |
| Philips SW700M speaker | Perhaps: same series, but nothing is known about its firmware |
| Other multiroom radios and speakers | No. Most of them use a newer version of the protocol, with a login |

If you try one of the two speakers, please open an issue and tell how it went.

## What you need
- The adapter, already connected to your Wi-Fi. This program can't set up its Wi-Fi.
- A Linux machine with systemd that is always on, in the same network. If you use Lyrion, its server is the best place.
- Python 3.10 or newer, and ffmpeg (`sudo apt install ffmpeg`).
- UDP port 123 and TCP port 10003 must be free. A time server such as `chronyd` or `ntpd` uses port 123; then take another machine.

## Install
In the folder with this README:

```
bash installer/sw100-revival find        # shows the address of the adapter
```

Then choose where the music comes from. Replace `192.0.2.10` by the address of your adapter:

```
# From the web page and from DLNA apps such as BubbleUPnP
sudo bash installer/sw100-revival install MODE=standalone ADAPTER_IP=192.0.2.10 WEB=yes

# From Lyrion Music Server on this machine (on another one: add LYRION_HOST=address)
sudo bash installer/sw100-revival install MODE=lyrion ADAPTER_IP=192.0.2.10
```

The installer checks everything first and changes nothing if something is missing. To update, get the new version and run `sudo bash installer/sw100-revival install` again; your settings are kept.

Give the adapter a fixed address in your router, so that it is still found after a power cut.

## Use
1. **Turn the amplifier down** before the first try.
2. Wait about 20 seconds. The adapter needs that time after each start, to set its clock.
3. Play something: on the web page (the installer shows its address), in a DLNA app, or in Lyrion, where the adapter appears as the player "SW100M".

To save a station, play its link and press Save. "Edit" lets you rename, sort, delete, export and import stations, as an M3U playlist file.

The buttons on the adapter work too: play/pause, previous, next and volume. Without Lyrion, next and previous change the station.

The web page has no password, so everybody in your network can use it. It works in browsers from about 2021 on.

**Want to use Spotify Connect again?** Stop the program: `sudo sw100-revival stop`. It holds the adapter as long as it runs, and gives it back when it stops.

## Change something

| What | How |
|---|---|
| One setting | `sudo sw100-revival set MAX_VOLUME=50` |
| All settings, with explanations | `sudo sw100-revival config` |
| See what it is doing | `sw100-revival status`, or `sudo sw100-revival logs` |
| Everything else | `sw100-revival help` |
| Remove it completely | `sudo sw100-revival remove` |

## If something is wrong

| Problem | Try |
|---|---|
| "the adapter never connected" | The adapter can't reach this machine. Usually a firewall: `sudo bash installer/sw100-revival check` shows the rules for ufw. Guest networks often keep devices apart. The adapter may have joined the group all the same, and then Spotify Connect doesn't work until you have fixed this, or run `free` as in the next row on a machine that it can reach |
| "another program uses the adapter" | Stop the other program. If there is none, the adapter is stuck in an old group: `sudo sw100-revival stop`, then `sudo sw100-revival free`. Without an installation: `sudo bash installer/sw100-revival free 192.0.2.10`, with the address of your adapter |
| UDP port 123 is in use | A time server runs on this machine. Use another machine |
| A station has stopped | The program tries again for 15 minutes. After that, press Play |
| Crackling | Lower `MAX_VOLUME` and turn the amplifier up instead |
| Out of step with other rooms in Lyrion | Change the audio delay in Lyrion's player settings |
| Still nothing | Unplug the adapter for 10 seconds |

## What it does to the adapter
It uses the adapter's own multiroom function: this program leads a group, and the adapter plays along. The firmware is not changed, and nothing is set up on the adapter except the group and the volume. The group is saved in the adapter, so the program ends it when it stops, or at the next start after a crash. It can't do that while the adapter can't reach this machine. [PROTOCOL.md](PROTOCOL.md) explains the details.

It does not repair Spotify, and it does not touch Spotify's copy protection.

## Tests
`bash tests/run_all.sh` needs no adapter and sends nothing into your network. To run the program without installing it: `sudo python3 -m sw100_revival --help`. `bash tests/lyrion_server.sh start` adds a throwaway Lyrion server in Docker for more tests.

## Licence
Copyright 2026 totalizator. GPL version 2, see `LICENSE`. The volume table in `slimproto.py` comes from Lyrion Music Server: copyright 2001-2024 Logitech, 2024 Lyrion Community.

Unofficial hobby project. Not affiliated with or endorsed by Philips, Frontier Silicon, Spotify or the Lyrion community. Names are used only to say what this works with.
