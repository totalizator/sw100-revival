"""The saved stations of the standalone player, and which one was played last."""

import json
import os

from .source import Track, allowed

MAX_STATIONS = 200


class NotSaved(Exception):
    """The list could not be written to the disk, so it stays as it was."""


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
            broken = any("\ud800" <= c <= "\udfff" for c in name + url)  # half a character: it can't be saved or sent
            if broken or not name or len(name) > 100 or len(url) > 2000 or not allowed(url):
                raise ValueError("bad station: " + ascii(url if broken else name or url)[:80])
            out.append({"name": name, "url": url})
        if len(out) > MAX_STATIONS or len({x["url"] for x in out}) != len(out):
            raise ValueError(f"more than {MAX_STATIONS} stations, or the same address twice")
        return out

    def replace(self, items):
        items = self.checked(items)
        self.save(items, self.last)
        self.items = items
        self.revision += 1

    def played(self, url):
        if url != self.last:
            self.last = url
            try:
                self.save(self.items, url)
            except NotSaved as e:
                self.log(e)

    def save(self, items, last):
        if not self.path:
            raise NotSaved("the stations can't be saved: their file was unreadable at the start, see the log")
        try:
            with open(self.path + ".new", "w", encoding="utf-8") as f:
                json.dump({"stations": items, "last": last}, f, indent=1, ensure_ascii=False)
            os.replace(self.path + ".new", self.path)
        except OSError as e:
            raise NotSaved(f"the stations can't be saved: {e.strerror or e}")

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
