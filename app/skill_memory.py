"""What the Library macro was doing, kept between restarts (data/progress.json): the spell name seen
for each move, the move last finished, and a round that was paid for but not yet counted."""
from __future__ import annotations

import difflib
import json
import os
import re
import time

from settings import get_base_path

PATH = None                 # tests point this somewhere else
PENDING_MAX_AGE = 180.0     # a round and its results screen are over well within this


def base_name(text):
    """'Arcane Door I (Lv 4, 75%)' -> 'Arcane Door I'."""
    return re.split(r"\s*[\(\[]|\s+lv(?![a-z])", str(text or "").strip(), flags=re.I)[0].strip(" .:-")


def _parts(text):
    """(words, numeral). OCR reads the numeral I as l, 1 or |."""
    words = re.findall(r"[a-z0-9|]+", base_name(text).lower())
    numeral = ""
    if len(words) > 1 and re.fullmatch(r"[il1|v]{1,4}", words[-1]):
        numeral = re.sub(r"[l1|]", "i", words.pop())
    return "".join(words), numeral


def match_spell(read, names):
    """``names``: {move index: spell name}. The one move ``read`` names, else None."""
    word, numeral = _parts(read)
    if len(word) < 4:
        return None
    scores = []
    for i, name in names.items():
        w, n = _parts(name)
        rw, rn = word, numeral
        if n and not rn:                      # read without spaces: "ArcaneDoorII"
            m = re.fullmatch(r"(.{4,}?)([il1|]+|i?v)", rw)
            if m:
                rw, rn = m.group(1), re.sub(r"[l1|]", "i", m.group(2))
        if len(w) >= 4 and n == rn:
            r = difflib.SequenceMatcher(None, rw, w).ratio()
            if r >= 0.85:
                scores.append((r, i))
    scores.sort(reverse=True)
    if not scores or (len(scores) > 1 and scores[0][0] == scores[1][0]):
        return None
    return scores[0][1]


class Memory:
    def __init__(self, path=None):
        self.path = path or PATH or os.path.join(get_base_path(), "progress.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        self.data = data if isinstance(data, dict) else {}

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            pass            # memory is a convenience; never stop a run over it

    # ---- spell names -------------------------------------------------------------------------
    def names(self, saved):
        """{move index: name}: the settings' names, replaced by what was read in the game."""
        out = {i: base_name(n) for i, n in enumerate(saved or []) if base_name(n)}
        for k, v in (self.data.get("names") or {}).items():
            out[int(k)] = v
        return out

    def learn(self, move, spell):
        name = base_name(spell)
        if len(_parts(name)[0]) < 4:
            return
        names = self.data.setdefault("names", {})
        for k, v in list(names.items()):
            if _parts(v) == _parts(name):
                del names[k]
        names[str(move)] = name
        self._save()

    # ---- maxed skills (shown on the Home page between runs; a run always checks the game again) ----
    def maxed_names(self):
        return list(self.data.get("maxed") or [])

    def set_maxed(self, names):
        names = sorted(n for n in names if n)
        if names != self.maxed_names():
            self.data["maxed"] = names
            self._save()

    # ---- progress ----------------------------------------------------------------------------
    @property
    def last_done(self):
        v = self.data.get("last_done")
        return v if isinstance(v, int) else -1

    def done(self, move):
        self.data["last_done"] = int(move)
        self._save()

    def set_pending(self, move, cost):
        self.data["pending"] = {"move": int(move), "cost": int(cost), "time": time.time()}
        self._save()

    def pending(self):
        p = self.data.get("pending")
        if not isinstance(p, dict) or not 0 <= time.time() - p.get("time", 0) <= PENDING_MAX_AGE:
            return None
        return p

    def clear_pending(self):
        if self.data.pop("pending", None) is not None:
            self._save()
