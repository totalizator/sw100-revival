"""The IDs of this installation: made once, then kept.

The adapter remembers which group it is in, even without power. So after a crash we must be the same
group again, and two installations in one network must never be the same group.
"""

import dataclasses
import json
import os
import secrets
import uuid

GROUP_NAME = "sw100-revival"


@dataclasses.dataclass(frozen=True)
class Identity:
    group: str  # AudioSync group
    device: str  # AudioSync leader
    renderer: str  # DLNA device
    player: str  # Lyrion player: 12 hex digits, like a MAC address

    @classmethod
    def new(cls):
        mac = bytes([0x02]) + secrets.token_bytes(5)  # 02: "locally administered", so no real device has it
        return cls(str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), mac.hex())

    @property
    def mac(self):
        return bytes.fromhex(self.player)

    @classmethod
    def load(cls, path):
        """Read the IDs, or make and store them. Fails if they can't be stored: never play with IDs that get lost."""
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            ids = cls(**{x.name: data[x.name] for x in dataclasses.fields(cls)})
            for x in (ids.group, ids.device, ids.renderer):
                uuid.UUID(x)
            if len(ids.mac) != 6:
                raise ValueError("player")
            return ids
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise SystemExit(f"{path} is damaged ({e!r}). Delete it to get new IDs.")
        ids = cls.new()
        with open(path + ".new", "w", encoding="utf-8") as f:
            json.dump(dataclasses.asdict(ids), f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".new", path)
        return ids
