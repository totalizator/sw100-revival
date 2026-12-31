"""The saved stations of the standalone player, and which one was played last."""

import json
import os

from .source import Track, allowed

MAX_STATIONS = 200


class Stations:
    def __init__(self, path, log=print):
        self.path, self.log = path, log
        self.revision = 0  # counts changes, so that two open pages can't overwrite each other's
        self.items, self.last = [], ""  # items: [{"name": ..., "url": ...}]; last: the address played last
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.items, self.last = self.checked(data["stations"]), str(data.get("last", ""))
        except FileNotFoundError:
            pass
        except (OSError, AttributeError, KeyError, TypeError, ValueError) as e:
            log("cannot read the stations:", repr(e))
            self.path = None  # don't overwrite a file that someone may still want to repair

    @staticmethod
    def checked(items):
        """The list in a clean form, or ValueError."""
        out = []
        for x in items:
            name, url = str(x["name"]).strip(), str(x["url"]).strip()
            if not name or len(name) > 100 or len(url) > 2000 or not allowed(url):
                raise ValueError(f"bad station: {name or url!r}")
            out.append({"name": name, "url": url})
        if len(out) > MAX_STATIONS or len({x["url"] for x in out}) != len(out):
            raise ValueError(f"more than {MAX_STATIONS} stations, or the same address twice")
        return out

    def replace(self, items):
        self.items = self.checked(items)
        self.revision += 1
        self.save()

    def played(self, url):
        if url != self.last:
            self.last = url
            self.save()

    def save(self):
        if not self.path:
            return self.log("stations not saved: the file could not be read at the start")
        try:
            with open(self.path + ".new", "w", encoding="utf-8") as f:
                json.dump({"stations": self.items, "last": self.last}, f, indent=1, ensure_ascii=False)
            os.replace(self.path + ".new", self.path)
        except OSError as e:
            self.log("cannot save the stations:", e)

    def has(self, url):
        return any(x["url"] == url for x in self.items)

    def name(self, url):
        return next((x["name"] for x in self.items if x["url"] == url), "")

    def pick(self, step=0):
        """The station played last (step 0), or the one after (1) or before it (-1). None if there are none."""
        if not self.items:
            return None
        urls = [x["url"] for x in self.items]
        at = (urls.index(self.last) + step) % len(urls) if self.last in urls else -1 if step < 0 else 0
        return Track(urls[at], self.items[at]["name"])
