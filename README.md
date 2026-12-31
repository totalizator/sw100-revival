# sw100-revival

<img src="docs/adapter.svg" alt="Drawing of the SW100M adapter, with sound waves on both sides" width="100%">

The Philips SW100M connects an amplifier to your Wi-Fi, but it was locked to Spotify: it can't play anything else. Since then, Spotify has [ended support for some older devices](https://support.spotify.com/article/connect-no-longer-supported/). If yours has gone silent, even though the app still shows the song playing, the hardware is probably fine. It's just considered obsolete.

This project gets it playing again: your own music and internet radio, either on its own or as a player in Lyrion Music Server. You don't have to open it, and it keeps its original firmware.

> **Version 0.1.0, the first release.** It plays on a real SW100M/10, both on its own and with Lyrion. If something doesn't work on yours, please open an issue.

Play from your phone or computer:

<p>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/web-phone-dark.png"><img src="docs/web-phone.png" alt="The web page on a phone, playing a radio station" width="24%"></picture>
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/web-desktop-dark.png"><img src="docs/web-desktop.png" alt="The web page on a computer" width="72%"></picture>
</p>

Or pick it in Lyrion, like any other player:

<p>
<img src="docs/lyrion-phone.png" alt="Choosing the SW100M in Lyrion on a phone" width="24%">
<img src="docs/lyrion-desktop.png" alt="Choosing the SW100M in Lyrion on a computer" width="72%">
</p>

## Will it work with mine?

| Device | |
|---|---|
| Philips SW100M adapter | Yes. Developed on an SW100M/10 with firmware 2.8.104 |
| Philips SW750M speaker | It should: the firmware speaks the same protocol. Nobody has tried it yet |
| Philips SW700M speaker | Maybe. It's from the same series, but I know nothing about its firmware |
| Other multiroom radios and speakers | No. Most use a newer version of the protocol, with a login |

Got one of the two speakers? Give it a try, and open an issue to say how it went.

## What you need
- The adapter, already on your Wi-Fi. This program can't connect it for you.
- A Linux machine with systemd, in the same network and always on. If you use Lyrion, its server is the best place.
- Python 3.10 or newer, and ffmpeg (`sudo apt install ffmpeg`).
- UDP port 123 and TCP port 10003, both free. Time servers such as `chronyd` or `ntpd` take port 123, so if the machine runs one, use a different machine. [Why port 123?](#how-does-it-work)

## Install
Download it, and look for your adapter:

```
git clone https://github.com/totalizator/sw100-revival.git
cd sw100-revival
bash installer/sw100-revival find
```

Now decide where the music comes from. It's one or the other, but you can switch later. Replace `YOUR_ADAPTER_IP` with the address you just found.

**Without Lyrion:** play radio from the web page, or your own music from a DLNA app such as BubbleUPnP.

```
sudo bash installer/sw100-revival install MODE=standalone ADAPTER_IP=YOUR_ADAPTER_IP WEB=yes
```

**With Lyrion Music Server:** the adapter shows up there as a player.

```
sudo bash installer/sw100-revival install MODE=lyrion ADAPTER_IP=YOUR_ADAPTER_IP
```

Is Lyrion on another machine? Add `LYRION_HOST=YOUR_LYRION_IP`. Would you like the web page as a simple remote control for Lyrion? Add `WEB=yes`.

The installer checks everything first. If something is missing, it tells you and changes nothing.

It's worth giving the adapter a fixed address in your router. Otherwise it may come back with a new one after a power cut, and the program won't find it.

To update later, run `git pull` in this folder, then `sudo bash installer/sw100-revival install`. Your settings stay.

## Use
1. **Turn the amplifier down** before the first try.
2. Give it about 20 seconds after the program starts. The adapter has to [set its clock](#how-does-it-work) first.
3. Play something: on the web page (the installer shows you its address), from a DLNA app, or in Lyrion, where the adapter shows up as "SW100M".

Know a good station? Without Lyrion, paste its link into the web page, press Play, then Save. Under "Edit" you can rename, sort and delete your stations, or export and import them as an M3U playlist.

The buttons on the adapter work too: play/pause, previous, next and volume. Without Lyrion, previous and next switch between your stations.

The web page works in browsers from about 2021 on. It has no password, so anyone in your network can use it.

**Does Spotify still work on yours?** You can switch between the two. The program keeps the adapter to itself as long as it runs. `sudo sw100-revival stop` lets it go.

## Settings and everyday commands

| To | Run |
|---|---|
| Change one setting | `sudo sw100-revival set MAX_VOLUME=50` |
| Switch to Lyrion, or back with `MODE=standalone` | `sudo sw100-revival set MODE=lyrion` |
| See and change all settings, with explanations | `sudo sw100-revival config` |
| See what it's doing | `sw100-revival status`, or `sudo sw100-revival logs` |
| See all the other commands | `sw100-revival help` |
| Remove it completely | `sudo sw100-revival remove` |

## If something is wrong

| Problem | What to do |
|---|---|
| "the adapter never connected" | The adapter can't reach this machine, usually because of a firewall. `sudo bash installer/sw100-revival check` shows the rules for ufw. Guest networks often keep devices apart, too. Spotify Connect may not work until this is fixed, because the adapter can be stuck in the group. If you can't fix it, run `free` (next row) on a machine that the adapter can reach |
| "another program uses the adapter" | Stop that program. If there isn't one, the adapter is stuck in an old group: `sudo sw100-revival stop`, then `sudo sw100-revival free`. Not installed? `sudo bash installer/sw100-revival free YOUR_ADAPTER_IP` |
| UDP port 123 is in use | This machine runs a time server. Use another machine |
| A station has stopped | The program keeps trying for 15 minutes. After that, press Play |
| Crackling | Lower `MAX_VOLUME`, and turn up the amplifier instead |
| Out of step with other rooms in Lyrion | Change the audio delay in Lyrion's player settings |
| Still nothing | Unplug the adapter for 10 seconds |

## How does it work?
Spotify wasn't the only thing the SW100M was built for. It can also play in step with other speakers, using a multiroom protocol called AudioSync, made by Frontier Silicon, whose module is inside. One device leads the group and sends the music, and the others play along. This program is the leader, and your adapter is its only follower.

**Why port 123?** To stay in step, the leader and the adapter need exactly the same time. Every piece of music is sent about a second early, stamped with the moment it should be heard. So the adapter asks the leader for the time, just as a computer asks a time server, and that always goes to port 123. The adapter's firmware has no other choice, so the program can't use a different port.

**Why wait 20 seconds?** When the adapter joins the group, it asks for the time about once a second, and trusts its clock only after some 16 answers. Until then it stays silent. This happens once, when the program starts or the adapter reconnects. After that, music starts without this wait.

[PROTOCOL.md](PROTOCOL.md) has all the details.

## What does it do to my adapter?
Very little. It leaves the firmware alone, and changes only the group and the volume.

The adapter remembers its group, so the program ends the group when it stops, or at its next start after a crash. That only works while the adapter can reach this machine.

It doesn't repair Spotify, and it stays away from Spotify's copy protection.

## Trying it out and testing
To run it without installing: `sudo python3 -m sw100_revival --help`.

`bash tests/run_all.sh` runs the tests. They need no adapter and send nothing into your network. For more of them, `bash tests/lyrion_server.sh start` sets up a throwaway Lyrion server in Docker.

## Licence
Made by totalizator, together with [Claude](https://claude.com/claude-code).

Copyright 2026 totalizator. GPL version 2, see `LICENSE`. The volume table in `slimproto.py` comes from Lyrion Music Server: copyright 2001-2024 Logitech, 2024 Lyrion Community. The album covers in the screenshots have their own licences, see [credits](docs/CREDITS.md).

This is an unofficial hobby project, not affiliated with or endorsed by Philips, Frontier Silicon, Spotify or the Lyrion community. Their names are only here to say what it works with.
