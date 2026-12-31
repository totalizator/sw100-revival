# The AudioSync protocol, as far as we use it

AudioSync is the multiroom protocol of Frontier Silicon, whose module is inside the SW100M. One device leads a group and sends it the sound; the others play along. This program is a leader with one member: the adapter.

This description was worked out for interoperability, from tests with one SW100M (firmware 2.8.104) and from the firmware of a sister model. It is in our own words and covers protocol ID 1. Other devices may differ.

**Marks:** ✔ seen on the adapter. ○ only read in the sister model's firmware, or a guess where it says so. In a section with ✔, single points can have a ○.

| Channel | Port | Who starts |
|---|---|---|
| Invitation | UDP 10002 | leader → adapter |
| Discovery | UDP 1900 (SSDP) | both |
| Control | TCP 10003 | adapter → leader |
| Clock | UDP 123 (SNTP) | adapter → leader |
| Sound | UDP 10006 | leader → adapter |

All ports are fixed. That is why the leader needs port 123, and why only one leader can run on a machine.

## 1. Joining ✔
1. The leader announces itself by SSDP with the service type `urn:schemas-frontier-silicon-com:fs_reference:fsaudsync:1` and these extra headers: `X-AudioSync-Protocol-ID: 1`, `X-AudioSync-Group-UUID`, `X-AudioSync-Group-Name`, `X-AudioSync-Is-Group-Master: strong`.
2. It sends the invitation: the letter `J`, the group UUID (36 characters) and the group name, with nothing in between.
3. The adapter looks for the leader of that group by SSDP and connects to its port 10003.

There is no password. **The adapter saves the group**, probably also without power ○. Until it leaves, it doesn't work with Spotify Connect. So a leader must always send `l` at the end, and must use the same group UUID again after a crash.

## 2. Control ✔
A message is one letter, one character with the code 64 + length, then the text. Numbers are decimal text: `v` with the value 9830 is `vD9830`.

| Adapter → leader | Leader → adapter | Meaning |
|---|---|---|
| `H` | `h` | Heartbeat, every 4 s and 3.5 s. After 8 s of silence the connection is dropped |
| `N` | | Name |
| `X` | | Number of volume steps |
| `V` | `v` | Volume, 0 to 65535. The adapter reports its volume when it connects and after each change |
| `M` | `m` | Mute, 0 or 1 |
| `Z` ○ | `z` | Standby, 0 or 1 |
| `B` | | A button: `B` play/pause, `C` next, `D` previous; `A` is another kind of play/pause ○. The volume buttons change the volume and are reported with `V` |
| `R` | | Send packets again: first number in the upper 16 bits, last in the lower 16 |
| `D` | | Probably "clock is locked" (guess) |
| | `c` | Number of this member, 0 to 3 ○ |
| | `u`, `p` | Go on, pause. With `p` the adapter's light blinks, until `u`. The sound itself is stopped with `a` |
| | `s` | Stop |
| | `a` | Sound command. `F` and a packet number: forget what was not played yet; the next stream starts with this packet. **Without it, the first stream stays silent** |
| | `l` | Leave the group. The adapter forgets it and closes the connection |

After the connection, the leader sends `c`, `z` and `u`, each with 0.

## 3. Clock ✔
The adapter asks the leader for the time by ordinary SNTP, about once a second. After 8 measurements it sets its clock, and after 8 more it counts as locked ○. That takes about 17 s after each join; we found no way to shorten it. Sound sent before that is not played.

The state can be read from the adapter's web interface (port 80): `netremote.debug.sntpclient.synchronisedwithmaster` is 1 when locked.

## 4. Sound ✔
Each packet has a header of 24 bytes (little-endian) and up to 1400 bytes of samples.

| Offset | Size | Field |
|---|---|---|
| 0 | 2 | Packet number; after 65535 comes 0 |
| 2 | 2 | Format: 2 is PCM |
| 4 | 4 | Time to play, whole hours; only the lower 16 bits count |
| 8 | 4 | Time to play, microseconds within that hour |
| 12 | 4 | Sample rate: 44100 |
| 16 | 4 | Channels: 2 |
| 20 | 4 | Frames in this packet: 344 |

The samples are signed 16-bit little-endian, left and right in turn. 344 frames last 7.8 ms. Send each packet about 1 s before its time.

**The trap with the time:** real Unix time has more than 65535 hours, so it doesn't fit into 16 bits, and the adapter silently drops every packet: they are counted as received, but nothing is heard. We therefore stamp packets with *Unix time modulo 2^26 seconds*, and that plays. The reason it works: the firmware calculates in 32-bit microseconds, so it doesn't notice if whole steps of 2^26 seconds are left out ○. A packet must be due in 0.05 to 5 seconds ○.

## Not known
Other sample rates, a lead shorter than 1 s, and groups with several members were not tried.
