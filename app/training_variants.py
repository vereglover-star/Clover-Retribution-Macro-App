"""Clover Training / Study Again variants.

The wisp offers several training options ("I'd like to research [Clover Training]",
"I need the harder books [Clover Training T2]", ...) and the results screen can show more than one
"Study Again" button. Each option is a *variant*:

    {"id": "training_1", "kind": "training", "name": "Clover Training I", "enabled": True,
     "builtin": True, "priority": 1, "cost": 250, "file": "clover_training.png",
     "ocr_words": [...], "ocr_never": [...]}

Rules every detection path follows (template matching, OCR fallback, Full Auto Setup, tests):

* only **enabled** variants are ever searched for or clicked;
* all enabled variants are matched on the **same** frame; where two variants match the same button,
  the better-matching one wins (that is how "Clover Training" and "Clover Training T2" are told apart);
* among distinct hits the **priority** order decides (1 = first);
* the gold cost recorded is the cost of the variant actually clicked.

Variant I of each kind keeps the old file name (``clover_training.png`` / ``study_again.png``), so
existing captures are used as they are - nothing is moved or rewritten.
"""
from __future__ import annotations

import copy
import os
import re
import threading

import cv2
import numpy as np

from settings import get_base_path

KINDS = ("training", "study_again")
KIND_LABELS = {"training": "Clover Training", "study_again": "Study Again"}
TEMPLATE_DIR = os.path.join(get_base_path(), "library_templates")
DEFAULT_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "default_library_templates")
SETTINGS_KEY = "dialog_variants"
DEFAULT_COST = 250

BUILTINS = {
    "training": [
        {"id": "training_1", "name": "Clover Training I", "enabled": True, "priority": 1, "cost": DEFAULT_COST,
         "file": "clover_training.png", "ocr_words": ["research", "clover training"],
         "ocr_never": ["t2", "harder", "class", "reset", "opportunit"]},
        {"id": "training_2", "name": "Clover Training II", "enabled": False, "priority": 2, "cost": DEFAULT_COST,
         "file": "clover_training_2.png", "ocr_words": ["t2", "harder"],
         "ocr_never": ["class", "reset", "opportunit"]},
        # the same option at the wisp, which words it "I need the harder books"
        {"id": "training_2_wisp", "name": "Clover Training II (wisp)", "enabled": False, "priority": 3,
         "cost": DEFAULT_COST, "file": "clover_training_2_wisp.png", "ocr_words": ["t2", "harder"],
         "ocr_never": ["class", "reset", "opportunit"]},
    ],
    "study_again": [
        {"id": "study_again_1", "name": "Study Again I", "enabled": True, "priority": 1, "cost": DEFAULT_COST,
         "file": "study_again.png", "ocr_words": ["study again"], "ocr_never": ["t2", "ii"]},
        {"id": "study_again_2", "name": "Study Again II", "enabled": False, "priority": 2, "cost": DEFAULT_COST,
         "file": "study_again_2.png", "ocr_words": ["t2", "ii"], "ocr_never": []},
    ],
}


# --------------------------------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------------------------------

def _builtin(vid):
    for kind, items in BUILTINS.items():
        for b in items:
            if b["id"] == vid:
                return kind, b
    return None, None


def ensure(st: dict) -> bool:
    """Create / repair ``dialog_variants`` in a settings dict (used by the settings migration and at
    load). Never removes user data; returns True when something changed."""
    data = st.get(SETTINGS_KEY)
    changed = False
    if not isinstance(data, dict):
        data, changed = {}, True
    for kind in KINDS:
        items = data.get(kind)
        if not isinstance(items, list):
            items, changed = [], True
        ids = {v.get("id") for v in items if isinstance(v, dict)}
        for b in BUILTINS[kind]:
            if b["id"] not in ids:
                new = {**copy.deepcopy(b), "builtin": True}
                # a new wording of an option you already use starts with that option's tick and price
                twin = next((v for v in items if isinstance(v, dict) and f"{v.get('id')}_wisp" == b["id"]), None)
                if twin:
                    new["enabled"], new["cost"] = twin.get("enabled", False), twin.get("cost", DEFAULT_COST)
                items.append(new)
                changed = True
        clean = []
        for v in items:
            if not isinstance(v, dict) or not v.get("id"):
                changed = True
                continue
            _, b = _builtin(v["id"])
            base = {**(b or {}), "builtin": bool(b)}
            for k, val in base.items():
                if k not in v:
                    v[k] = copy.deepcopy(val)
                    changed = True
            if b:   # built-in file names are fixed (compatibility with old captures)
                if v.get("file") != b["file"]:
                    v["file"], changed = b["file"], True
            v.setdefault("name", v["id"])
            v.setdefault("enabled", True)
            v.setdefault("priority", 99)
            v.setdefault("cost", DEFAULT_COST)
            v.setdefault("ocr_words", [w for w in re.findall(r"[a-z0-9]+", v["name"].lower()) if len(w) > 1])
            v.setdefault("ocr_never", [])
            clean.append(v)
        data[kind] = clean
    st[SETTINGS_KEY] = data
    return changed


def variants(settings, kind):
    """All variants of a kind (enabled or not), sorted by priority."""
    st = getattr(settings, "settings", settings)
    if not isinstance(st.get(SETTINGS_KEY), dict):
        ensure(st)
    items = [v for v in st[SETTINGS_KEY].get(kind, []) if isinstance(v, dict)]
    return sorted(items, key=lambda v: (int(v.get("priority", 99) or 99), v.get("id", "")))


def enabled(settings, kind):
    return [v for v in variants(settings, kind) if v.get("enabled")]


def get(settings, vid):
    for kind in KINDS:
        for v in variants(settings, kind):
            if v["id"] == vid:
                return v
    return None


def add_custom(settings, kind, name):
    st = getattr(settings, "settings", settings)
    ensure(st)
    items = st[SETTINGS_KEY][kind]
    n = 1
    while any(v["id"] == f"{kind}_c{n}" for v in items):
        n += 1
    vid = f"{kind}_c{n}"
    v = {"id": vid, "name": (name or f"Custom {KIND_LABELS[kind]} {n}").strip()[:40], "enabled": True,
         "builtin": False, "priority": max([int(x.get("priority", 0) or 0) for x in items] + [0]) + 1,
         "cost": DEFAULT_COST, "file": f"{vid}.png",
         "ocr_words": [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(w) > 1], "ocr_never": []}
    items.append(v)
    return v


def remove_custom(settings, vid):
    """Remove a custom variant (built-ins can only be disabled). Its picture is kept on disk under a
    ``.removed`` name so nothing is lost by accident."""
    st = getattr(settings, "settings", settings)
    for kind in KINDS:
        items = st.get(SETTINGS_KEY, {}).get(kind, [])
        for v in list(items):
            if v.get("id") == vid and not v.get("builtin"):
                items.remove(v)
                p = template_path(v, fallback=False)
                if os.path.isfile(p):
                    try:
                        os.replace(p, p + ".removed")
                    except OSError:
                        pass
                return True
    return False


def set_field(settings, vid, key, value):
    v = get(settings, vid)
    if v is None:
        return False
    v[key] = value
    return True


def move(settings, vid, delta):
    """Move a variant up (-1) or down (+1) in its kind's priority order."""
    for kind in KINDS:
        items = variants(settings, kind)
        ids = [v["id"] for v in items]
        if vid in ids:
            i = ids.index(vid)
            j = max(0, min(len(items) - 1, i + delta))
            items.insert(j, items.pop(i))
            for k, v in enumerate(items, start=1):
                v["priority"] = k
            return True
    return False


# --------------------------------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------------------------------

def template_path(v, fallback=True):
    own = os.path.join(TEMPLATE_DIR, v["file"])
    if os.path.isfile(own) or not fallback:
        return own
    dflt = os.path.join(DEFAULT_TEMPLATE_DIR, v["file"])
    return dflt if os.path.isfile(dflt) else own


def has_template(v):
    return os.path.isfile(template_path(v))


_CACHE = {}
_CACHE_LOCK = threading.Lock()


def load_template(v):
    p = template_path(v)
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    with _CACHE_LOCK:
        hit = _CACHE.get(p)
        if hit and hit[0] == mt:
            return hit[1]
    img = cv2.imread(p)
    with _CACHE_LOCK:
        _CACHE[p] = (mt, img)
    return img


def save_template(v, img_bgr):
    if img_bgr is None or img_bgr.size == 0 or min(img_bgr.shape[:2]) < 8:
        return False
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    ok = cv2.imwrite(os.path.join(TEMPLATE_DIR, v["file"]), img_bgr)
    with _CACHE_LOCK:
        _CACHE.pop(template_path(v), None)
    return bool(ok)


# --------------------------------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------------------------------

class Hit(dict):
    """{"variant": v, "score": float, "center": (x, y) frame px, "rect": (x1, y1, x2, y2)}"""


def _overlap(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
    return inter / small


def best_match(frame_bgr, tpl, threshold=0.80):
    """(score, (x, y)) of ``tpl`` in the picture, like matchTemplate + minMaxLoc but ~8x faster:
    search a half-size grey copy, then score the best places at full size in colour (so the score
    means the same as before). Small templates are searched at full size."""
    th, tw = tpl.shape[:2]
    H, W = frame_bgr.shape[:2]

    def full(img):
        _, val, _, loc = cv2.minMaxLoc(cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED))
        return (float(val) if np.isfinite(val) else 0.0), loc
    if min(th, tw) < 20 or H < th + 16 or W < tw + 16:
        return full(frame_bgr)

    def half(a):
        return cv2.resize(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    res = cv2.matchTemplate(half(frame_bgr), half(tpl), cv2.TM_CCOEFF_NORMED)
    res[~np.isfinite(res)] = 0.0
    best, best_loc = 0.0, (0, 0)
    for _ in range(3):                      # similar buttons: check the few best places
        _, coarse, _, (cx, cy) = cv2.minMaxLoc(res)
        if coarse < max(0.35, threshold - 0.3):
            if best == 0.0:
                best, best_loc = float(coarse), (cx * 2, cy * 2)
            break
        x0, y0 = max(0, cx * 2 - 6), max(0, cy * 2 - 6)
        win = frame_bgr[y0:y0 + th + 12, x0:x0 + tw + 12]
        if win.shape[0] >= th and win.shape[1] >= tw:
            val, (x, y) = full(win)
            if val > best:
                best, best_loc = val, (x0 + x, y0 + y)
        res[max(0, cy - th // 4):cy + th // 4 + 1, max(0, cx - tw // 4):cx + tw // 4 + 1] = 0.0
    return best, best_loc


def match(frame_bgr, items, threshold=0.80):
    """Match every variant in ``items`` (pass only enabled ones) on one frame.

    Returns (hits sorted by priority, report) - ``report`` lists every variant searched with its best
    score, for the log ("searched: Study Again I 0.62, Study Again II 0.95")."""
    report, raw = [], []
    if frame_bgr is None or not getattr(frame_bgr, "size", 0):
        return [], [(v["name"], None, "no picture") for v in items]
    for v in items:
        if not v.get("enabled"):
            continue    # belt and braces: disabled variants are never matched
        tpl = load_template(v)
        if tpl is None:
            report.append((v["name"], None, "not captured"))
            continue
        if tpl.shape[0] > frame_bgr.shape[0] or tpl.shape[1] > frame_bgr.shape[1]:
            report.append((v["name"], None, "picture bigger than the window"))
            continue
        val, (x, y) = best_match(frame_bgr, tpl, threshold)
        report.append((v["name"], round(val, 3), ""))
        if val >= threshold:
            th, tw = tpl.shape[:2]
            raw.append(Hit(variant=v, score=val, center=(x + tw // 2, y + th // 2), rect=(x, y, x + tw, y + th)))
    # one button can only be one variant: the best match keeps it
    raw.sort(key=lambda h: -h["score"])
    kept = []
    for h in raw:
        if any(_overlap(h["rect"], k["rect"]) > 0.5 for k in kept):
            continue
        kept.append(h)
    kept.sort(key=lambda h: (int(h["variant"].get("priority", 99) or 99), -h["score"]))
    return kept, report


def describe_report(report):
    bits = []
    for name, score, note in report:
        bits.append(f"{name} {score:.2f}" if score is not None else f"{name} ({note})")
    return ", ".join(bits) if bits else "no variant enabled"


def ocr_pick(buttons, items):
    """OCR fallback: ``buttons`` = [(x, y, text)]. Returns (variant, x, y, text) for the highest
    priority *enabled* variant whose words are in a button's text and whose 'never' words aren't."""
    for v in items:
        if not v.get("enabled"):
            continue
        words = [w.lower() for w in v.get("ocr_words") or []]
        never = [w.lower() for w in v.get("ocr_never") or []]
        for x, y, text in buttons:
            t = " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()) + " "
            if not words or not any(f" {w} " in t or (len(w) > 3 and w in t) for w in words):
                continue
            if any(f" {w} " in t or (len(w) > 3 and w in t) for w in never):
                continue
            return v, x, y, text
    return None
