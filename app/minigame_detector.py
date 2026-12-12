"""Library clover-minigame detector.

Pure image analysis: it takes a BGR picture of the Roblox *client area* (no title bar) and returns a
structured :class:`DetectionResult`. Nothing in here captures the screen, reads settings or sends input,
so it can be tested with recorded screenshots.

Signals (all positions are relative to the client size, so any resolution / DPI works):

* ``letterbox``      black bars at the top and bottom (measured left/right of the centre so the
                     "Close the book" button and notifications don't break it)
* ``panel``          the dark spell/progress panel at the top centre, with its progress bar
* ``close_button``   the "Close the book" button centred in the bottom bar (shape only)
* ``score_ocr``      a numeric score such as ``11 / 100`` read in the panel
* ``countdown_ocr``  a countdown such as ``30s`` read in the panel
* ``close_ocr``      the words "Close the book"
* ``spell_ocr``      a spell title on the left of the panel
* ``legacy_score``   the old "SCORE" label (older game versions)

:class:`MinigameTracker` adds temporal confirmation: a round is *confirmed* after consecutive active
frames, stays confirmed through brief OCR failures / notifications / invalid frames, and only *ends*
on reliable evidence (results screen, or several seconds of frames with no minigame at all).
"""
from __future__ import annotations

import difflib
import re
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

# --------------------------------------------------------------------------------------------------
# result types
# --------------------------------------------------------------------------------------------------

STATE_INVALID = "invalid"        # the picture itself can't be trusted (black, white, too small...)
STATE_NONE = "none"              # a valid picture with no minigame
STATE_UNCERTAIN = "uncertain"    # some minigame evidence, not enough to act on
STATE_ACTIVE = "active"          # minigame visibly running
STATE_RESULTS = "results"        # results / Study again screen

FAMILIES = {
    "letterbox": "frame",
    "panel": "panel", "score_ocr": "panel", "countdown_ocr": "panel", "legacy_score": "panel",
    "spell_ocr": "panel",
    "close_button": "close", "close_ocr": "close",
}

# how much each signal on its own is trusted (combined with a noisy-OR)
RELIABILITY = {
    "letterbox": 0.55, "panel": 0.60, "close_button": 0.45,
    "score_ocr": 0.80, "countdown_ocr": 0.45, "close_ocr": 0.75,
    "spell_ocr": 0.15, "legacy_score": 0.60,
}


@dataclass
class Signal:
    name: str
    present: bool
    confidence: float = 0.0
    detail: str = ""
    region: tuple | None = None          # (x1, y1, x2, y2) in client pixels


@dataclass
class DetectionResult:
    state: str
    confidence: float
    signals: dict = field(default_factory=dict)
    regions: dict = field(default_factory=dict)
    reason: str = ""
    score: tuple | None = None           # (points, target)
    seconds_left: int | None = None
    spell: str | None = None
    frame_size: tuple = (0, 0)
    timestamp: float = 0.0
    families: int = 0
    ocr_used: bool = False

    @property
    def active(self):
        return self.state == STATE_ACTIVE

    @property
    def valid(self):
        return self.state != STATE_INVALID

    def present(self, name):
        s = self.signals.get(name)
        return bool(s and s.present)

    def summary(self):
        on = [n for n, s in self.signals.items() if s.present]
        bits = [f"{self.state} ({self.confidence:.2f})"]
        if on:
            bits.append("seen: " + ", ".join(on))
        if self.score:
            bits.append(f"score {self.score[0]}/{self.score[1]}")
        if self.seconds_left is not None:
            bits.append(f"{self.seconds_left}s left")
        if self.reason:
            bits.append(self.reason)
        return " | ".join(bits)


# --------------------------------------------------------------------------------------------------
# frame validation
# --------------------------------------------------------------------------------------------------

MIN_SIDE = 120


def validate_frame(img):
    """(ok, reason). Rejects pictures that cannot be minigame evidence at all."""
    if img is None or not isinstance(img, np.ndarray) or img.ndim < 2 or img.size == 0:
        return False, "no picture"
    h, w = img.shape[:2]
    if min(h, w) < MIN_SIDE:
        return False, f"picture too small ({w}x{h})"
    s = max(4, min(h, w) // 100)
    sample = np.ascontiguousarray(img[::s, ::s, :3] if img.ndim == 3 else img[::s, ::s])
    mx = channel_max(sample)
    mn = sample if sample.ndim == 2 else cv2.min(cv2.min(sample[:, :, 0], sample[:, :, 1]), sample[:, :, 2])
    if float((mx < 12).mean()) > 0.985:
        return False, "picture is completely black (capture failed, window minimised or loading screen)"
    if float((mn > 243).mean()) > 0.985:
        return False, "picture is completely white (capture glitch)"
    if float(sample.std()) < 2.0:
        return False, "picture is one flat colour"
    return True, ""


# --------------------------------------------------------------------------------------------------
# letterbox
# --------------------------------------------------------------------------------------------------

DARK = 15


def channel_max(img):
    """max(B, G, R) per pixel - with OpenCV, which is much faster than numpy's max(axis=2)."""
    if img.ndim == 2:
        return img
    b, g, r = cv2.split(img[:, :, :3]) if img.shape[2] > 3 else cv2.split(img)
    return cv2.max(cv2.max(b, g), r)


def dark_mask(img, cols=None, level=DARK):
    if cols and img.shape[1] > cols:
        img = cv2.resize(img, (cols, img.shape[0]), interpolation=cv2.INTER_NEAREST)
    return channel_max(img) < level


def _run_from_edge(fracs, need):
    n = 0
    for f in fracs:
        if f < need:
            break
        n += 1
    return n


def measure_letterbox(img, need=0.90):
    """Measure the black bars. The bottom bar is probed left and right of the centre (the "Close the
    book" button sits in the middle) and away from the bottom-right corner (notifications); the top bar
    away from the Roblox buttons in the top-left and the top-right corner."""
    h, w = img.shape[:2]
    dark = dark_mask(img, cols=400)  # every few columns is plenty for a solid bar
    sw = dark.shape[1]

    def frac(a, b):
        return dark[:, int(sw * a):max(int(sw * a) + 1, int(sw * b))].mean(axis=1)
    b_left, b_right = frac(0.02, 0.36), frac(0.64, 0.84)
    t_mid, t_right = frac(0.20, 0.80), frac(0.84, 0.97)
    bl = _run_from_edge(b_left[::-1], need)
    br = _run_from_edge(b_right[::-1], need)
    tm = _run_from_edge(t_mid, need)
    tr = _run_from_edge(t_right, need)
    bottom = max(bl, br)
    top = max(tm, tr)
    min_bar = max(4, int(h * 0.05))
    max_bar = int(h * 0.30)
    reasons = []
    ok_bottom = min_bar <= bottom <= max_bar and min(bl, br) >= bottom * 0.5
    ok_top = min_bar <= top <= max_bar + int(h * 0.10)
    if not ok_bottom:
        reasons.append(f"bottom bar {bottom}px (L {bl}, R {br}) - need {min_bar}-{max_bar}px on both sides")
    if not ok_top:
        reasons.append(f"top bar {top}px - need at least {min_bar}px")
    # the picture between the bars must be real game content, and the bar edge sharp
    if ok_top and ok_bottom:
        mid = img[top:h - bottom]
        if mid.size == 0 or float(mid[::3, ::3, :3].mean()) < 22:
            reasons.append("the area between the bars is dark too")
            ok_top = ok_bottom = False
        else:
            edge = (b_left[h - bottom - 3:h - bottom].mean() if bottom + 3 < h else 1.0)
            if edge > 0.8:
                reasons.append("bottom bar edge isn't sharp")
                ok_bottom = False
    present = ok_top and ok_bottom
    conf = 0.0
    if present:
        conf = min(1.0, 0.6 + 0.4 * min(bl, br) / max(1, bottom))
    return {"present": present, "top": top, "bottom": bottom, "bottom_left": bl, "bottom_right": br,
            "top_mid": tm, "confidence": conf, "reason": "; ".join(reasons)}


# --------------------------------------------------------------------------------------------------
# progress panel + close button (visual, no OCR)
# --------------------------------------------------------------------------------------------------

def panel_search_rect(w, h, lb=None):
    top = lb["top"] if lb and lb.get("present") else int(h * 0.05)
    return (int(w * 0.12), max(0, top - int(h * 0.02)), int(w * 0.88), min(h, top + int(h * 0.26)))


def close_search_rect(w, h, lb=None):
    bottom = lb["bottom"] if lb and lb.get("present") else int(h * 0.15)
    return (int(w * 0.28), max(0, h - bottom - int(h * 0.02)), int(w * 0.72), h)


def find_progress_panel(img, lb=None):
    h, w = img.shape[:2]
    x1, y1, x2, y2 = panel_search_rect(w, h, lb)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return Signal("panel", False, detail="no search area")
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    m = ((gray < 52) & (gray >= 3) & (hsv[:, :, 1] < 110)).astype(np.uint8) * 255
    k = max(3, int(h * 0.006)) | 1
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(m)
    best, why = None, "no dark panel at the top centre"
    for i in range(1, n):
        x, y, cw, ch, a = st[i]
        if cw < w * 0.22:
            continue
        if not (w * 0.22 <= cw <= w * 0.66):
            why = f"dark area {cw}px wide - not panel-sized"
            continue
        if not (h * 0.06 <= ch <= h * 0.24):
            why = f"dark area {ch}px tall - not panel-sized"
            continue
        cx = x1 + x + cw / 2
        if abs(cx - w / 2) > w * 0.07:
            why = "dark area isn't centred"
            continue
        fill = a / float(cw * ch)
        if fill < 0.5:
            why = f"dark area only {fill:.0%} filled"
            continue
        score = fill * min(1.0, cw / (w * 0.35))
        if best is None or score > best[0]:
            best = (score, (x1 + x, y1 + y, x1 + x + cw, y1 + y + ch), fill)
    if best is None:
        return Signal("panel", False, detail=why)
    _, rect, fill = best
    bar = _progress_bar(img, rect)
    conf = min(1.0, 0.55 + 0.25 * fill + (0.2 if bar else 0.0))
    return Signal("panel", True, conf, f"panel {rect[2] - rect[0]}x{rect[3] - rect[1]}"
                  + (", progress bar seen" if bar else ", no progress bar"), rect)


def _progress_bar(img, rect):
    """A long horizontal run of gold fill and/or very dark track inside the panel's lower half."""
    x1, y1, x2, y2 = rect
    pw = x2 - x1
    sub = img[y1 + (y2 - y1) // 3:y2, x1:x2]
    if sub.size == 0:
        return False
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    gold = (hsv[:, :, 0] >= 8) & (hsv[:, :, 0] <= 35) & (hsv[:, :, 1] >= 50) & (hsv[:, :, 2] >= 70)
    track = g < 20
    on = (gold | track).astype(np.uint8)
    for row in on:
        if not row.any():
            continue
        d = np.diff(np.concatenate([[0], row, [0]]))
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        if len(starts) and int((ends - starts).max()) >= pw * 0.45:
            return True
    return False


def find_close_button(img, lb=None):
    h, w = img.shape[:2]
    x1, y1, x2, y2 = close_search_rect(w, h, lb)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return Signal("close_button", False, detail="no search area")
    bright = (channel_max(roi) > 45).astype(np.uint8) * 255
    k = max(3, int(h * 0.008)) | 1
    bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(bright)
    why = "no button in the bottom centre"
    for i in range(1, n):
        x, y, cw, ch, a = st[i]
        if a < 30:
            continue
        if not (w * 0.06 <= cw <= w * 0.18 and h * 0.025 <= ch <= h * 0.08):
            why = f"bottom-centre shape {cw}x{ch} isn't button-sized"
            continue
        cx = x1 + x + cw / 2
        if abs(cx - w / 2) > w * 0.05:
            why = "bottom shape isn't centred"
            continue
        if not (1.8 <= cw / max(1, ch) <= 8.0):
            continue
        rect = (x1 + x, y1 + y, x1 + x + cw, y1 + y + ch)
        inner = img[rect[1]:rect[3], rect[0]:rect[2]]
        g = cv2.cvtColor(inner, cv2.COLOR_BGR2GRAY)
        text = float((g > 150).mean())
        if text < 0.01:
            why = "button shape without text"
            continue
        return Signal("close_button", True, 0.8, f"button {cw}x{ch}", rect)
    return Signal("close_button", False, detail=why)


# --------------------------------------------------------------------------------------------------
# OCR interpretation
# --------------------------------------------------------------------------------------------------

_DIGITISH = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1",
                           "!": "1", "L": "1", "Z": "2", "z": "2", "B": "8", "S": "5", "G": "6", "g": "9"})
_SCORE_STRICT = re.compile(r"(?<![\d./\\-])(\d{1,3})\s*/\s*(\d{2,3})(?![\d/\\-])")
_SCORE_LOOSE = re.compile(r"(?<![A-Za-z0-9/\\-])([0-9OoIl|!iDQ]{1,3})\s*[/\\]\s*([0-9OoIl|!iDQ]{2,3})(?![A-Za-z0-9/\\-])")
_SCORE_PIPE = re.compile(r"(?<![\d])(\d{1,3})\s+[|]\s+(\d{2,3})(?!\d)")
_COUNTDOWN = re.compile(r"(?<![\d/A-Za-z])([0-9Oo]{1,3})\s?[sS](?![A-Za-z])")


def _valid_score(a, b):
    try:
        a, b = int(a), int(b)
    except ValueError:
        return None
    if 10 <= b <= 999 and 0 <= a <= b * 2:
        return a, b
    return None


def parse_score(text):
    """'11 / 100', '7 /100', 'll / IOO' -> (11, 100). None when there is no score."""
    t = (text or "").strip()
    if not t:
        return None
    for rx, fix in ((_SCORE_STRICT, False), (_SCORE_PIPE, False), (_SCORE_LOOSE, True)):
        for m in rx.finditer(t):
            a, b = m.group(1), m.group(2)
            if fix:
                a, b = a.translate(_DIGITISH), b.translate(_DIGITISH)
                if not (a.isdigit() and b.isdigit()):
                    continue
            got = _valid_score(a, b)
            if got:
                return got
    return None


def parse_countdown(text):
    """'30s', '44 s', '3Os' -> seconds. None otherwise."""
    t = (text or "").strip()
    if not t or "/" in t:
        return None
    for m in _COUNTDOWN.finditer(t):
        v = m.group(1).translate(_DIGITISH)
        if v.isdigit() and 0 <= int(v) <= 600:
            return int(v)
    return None


def _letters(t):
    return "".join(ch for ch in (t or "").lower() if ch.isalpha())


def is_close_book(text):
    t = _letters(text)
    if not t:
        return False
    if "close" in t and "book" in t:
        return True
    return len(t) >= 8 and difflib.SequenceMatcher(None, t, "closethebook").ratio() >= 0.72


def is_score_word(text):
    return any(w in ("score", "scores") for w in re.findall(r"[a-z0-9]+", (text or "").lower().replace("0", "o")))


RESULT_WORDS = ("study again", "studyagain", "study finished", "studyfinished", "leave", "max level", "maxlevel")


def is_results_text(text):
    t = " ".join((text or "").lower().split())
    return any(w in t for w in ("study again", "study finished", "max level")) or \
        _letters(t) in ("studyagain", "studyfinished", "maxlevel")


def _join_line_texts(lines):
    rows = []
    for box, text, conf in sorted(lines, key=lambda r: (min(p[1] for p in r[0]), min(p[0] for p in r[0]))):
        cy = sum(p[1] for p in box) / len(box)
        hh = max(1.0, max(p[1] for p in box) - min(p[1] for p in box))
        if rows and abs(cy - rows[-1][0]) <= hh * 0.6:
            rows[-1][1].append((min(p[0] for p in box), text))
        else:
            rows.append([cy, [(min(p[0] for p in box), text)]])
    return [" ".join(t for _, t in sorted(r[1])) for r in rows]


def interpret_ocr(regions_lines, offsets=None):
    """``regions_lines``: {"panel": [(box, text, conf), ...], "close": [...], "full": [...]} with boxes
    in client pixels. Returns a dict of :class:`Signal` plus the parsed score / time / spell."""
    out = {}
    score = secs = spell = None
    panel = list(regions_lines.get("panel") or [])
    close = list(regions_lines.get("close") or [])
    full = list(regions_lines.get("full") or [])
    texts = [(t, c, b) for b, t, c in panel + full]
    joined = _join_line_texts(panel + full)
    for t, c, b in texts:
        if score is None:
            score = parse_score(t)
            if score:
                out["score_ocr"] = Signal("score_ocr", True, min(1.0, 0.6 + 0.4 * float(c)),
                                          f"read '{t.strip()}'", _box_rect(b))
        if secs is None:
            v = parse_countdown(t)
            if v is not None:
                secs = v
                out["countdown_ocr"] = Signal("countdown_ocr", True, min(1.0, 0.5 + 0.5 * float(c)),
                                              f"read '{t.strip()}'", _box_rect(b))
        if is_score_word(t) and "legacy_score" not in out:
            out["legacy_score"] = Signal("legacy_score", True, 0.8, f"read '{t.strip()}'", _box_rect(b))
    if score is None:
        for t in joined:
            score = parse_score(t)
            if score:
                out["score_ocr"] = Signal("score_ocr", True, 0.7, f"read '{t.strip()}' (joined)")
                break
    for b, t, c in panel:
        if spell is None and re.search(r"[A-Za-z]{3,}", t or "") and not parse_score(t) \
                and parse_countdown(t) is None and not is_close_book(t) and not is_score_word(t) \
                and "streak" not in (t or "").lower():
            spell = t.strip()
            out["spell_ocr"] = Signal("spell_ocr", True, 0.6, f"read '{spell}'", _box_rect(b))
    for b, t, c in close + full:
        if is_close_book(t):
            out["close_ocr"] = Signal("close_ocr", True, min(1.0, 0.6 + 0.4 * float(c)), f"read '{t.strip()}'",
                                      _box_rect(b))
            break
    results = [t for b, t, c in full + close + panel if is_results_text(t)]
    return out, score, secs, spell, results


def _box_rect(box):
    try:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        return (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
    except Exception:
        return None


def ocr_crop(reader, img, rect, min_text_px=40):
    """Run an OCR reader (RapidOCR-style callable) on one rectangle. Small text is upscaled so the
    letters are ~min_text_px tall. Boxes are returned in client pixels."""
    x1, y1, x2, y2 = (int(v) for v in rect)
    crop = img[max(0, y1):y2, max(0, x1):x2]
    if crop.size == 0 or reader is None:
        return []
    h = crop.shape[0]
    up = 1.0
    if h < min_text_px * 3:
        up = min(4.0, (min_text_px * 3) / max(1, h))
    if up > 1.01:
        crop = cv2.resize(crop, None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC)
    pad = 16
    crop = cv2.copyMakeBorder(crop, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    try:
        res, _ = reader(crop)
    except Exception:
        return []
    out = []
    for r in res or []:
        try:
            box, text, conf = r[0], r[1], float(r[2])
        except Exception:
            continue
        pts = [[x1 + (p[0] - pad) / up, y1 + (p[1] - pad) / up] for p in box]
        out.append((pts, str(text), conf))
    return out


def ocr_rects(img, lb=None):
    h, w = img.shape[:2]
    lb = lb or measure_letterbox(img)
    return {"panel": panel_search_rect(w, h, lb), "close": close_search_rect(w, h, lb)}


def read_minigame_text(reader, img, lb=None, panel_rect=None, close_rect=None):
    """OCR only the two small areas that matter (panel + bottom centre). When the panel / button were
    already found visually, only their tight boxes are read (about 3x faster)."""
    rects = ocr_rects(img, lb)
    h, w = img.shape[:2]
    if panel_rect:
        x1, y1, x2, y2 = panel_rect
        rects["panel"] = (x1, y1, x2, min(y2, y1 + int(h * 0.14)))
    if close_rect:
        x1, y1, x2, y2 = close_rect
        p = max(4, int(h * 0.01))
        rects["close"] = (max(0, x1 - p), max(0, y1 - p), min(w, x2 + p), min(h, y2 + p))
    return {name: ocr_crop(reader, img, r) for name, r in rects.items()}


# --------------------------------------------------------------------------------------------------
# combination
# --------------------------------------------------------------------------------------------------

def _combine(signals):
    p_not = 1.0
    fams = set()
    for name, s in signals.items():
        if not s.present:
            continue
        rel = RELIABILITY.get(name, 0.3)
        p_not *= 1.0 - rel * max(0.0, min(1.0, s.confidence or 1.0))
        fam = FAMILIES.get(name)
        if fam and name not in ("spell_ocr",):
            fams.add(fam)
    return 1.0 - p_not, fams


def detect(img, ocr_lines=None, timestamp=None, results_hint=False):
    """Classify one client-area picture. ``ocr_lines`` is the output of :func:`read_minigame_text`
    (or None when OCR isn't available / not run for this frame). ``results_hint`` = a results-screen
    template was matched by the caller."""
    ts = time.time() if timestamp is None else timestamp
    ok, why = validate_frame(img)
    if not ok:
        return DetectionResult(STATE_INVALID, 0.0, reason=why, timestamp=ts,
                               frame_size=(0, 0) if img is None or not hasattr(img, "shape") else img.shape[1::-1])
    h, w = img.shape[:2]
    lb = measure_letterbox(img)
    signals = {"letterbox": Signal("letterbox", lb["present"], lb["confidence"],
                                   f"top {lb['top']}px, bottom {lb['bottom']}px (L {lb['bottom_left']} / R "
                                   f"{lb['bottom_right']})" + (f" - {lb['reason']}" if lb["reason"] else ""),
                                   None)}
    regions = {}
    if lb["top"]:
        regions["top_bar"] = (0, 0, w, lb["top"])
    if lb["bottom"]:
        regions["bottom_bar"] = (0, h - lb["bottom"], w, h)
    panel = find_progress_panel(img, lb)
    close = find_close_button(img, lb)
    signals["panel"], signals["close_button"] = panel, close
    if panel.region:
        regions["panel"] = panel.region
    if close.region:
        regions["close_button"] = close.region
    score = secs = spell = None
    results = []
    if ocr_lines:
        o, score, secs, spell, results = interpret_ocr(ocr_lines)
        signals.update(o)
        for k in ("score_ocr", "countdown_ocr", "close_ocr", "legacy_score", "spell_ocr"):
            signals.setdefault(k, Signal(k, False, detail="not read"))
    conf, fams = _combine(signals)
    res = DetectionResult(STATE_NONE, conf, signals, regions, score=score, seconds_left=secs, spell=spell,
                          frame_size=(w, h), timestamp=ts, families=len(fams), ocr_used=bool(ocr_lines))
    minigame_ui = signals["panel"].present or signals.get("score_ocr", Signal("", False)).present
    # A matched results button (Leave / Study Again) beats the "panel" check - the results popup is itself a
    # dark panel. The "Close the book" button only exists while the round is running.
    if (results_hint and not signals["close_button"].present) or (results and not minigame_ui):
        res.state = STATE_RESULTS
        res.reason = "results screen" + (f" ('{results[0]}')" if results else "")
        return res
    if (len(fams) >= 2 and conf >= 0.80) or conf >= 0.95:
        res.state = STATE_ACTIVE
    elif conf >= 0.30:
        res.state = STATE_UNCERTAIN
        missing = [n for n in ("letterbox", "panel", "close_button") if not signals[n].present]
        res.reason = "not enough evidence - missing: " + ", ".join(
            f"{n} ({signals[n].detail})" for n in missing)
    else:
        res.reason = "no minigame on screen"
    return res


# --------------------------------------------------------------------------------------------------
# temporal confirmation
# --------------------------------------------------------------------------------------------------

T_IDLE, T_CONFIRMING, T_ACTIVE, T_ENDED, T_RESULTS = "idle", "confirming", "active", "ended", "results"


class MinigameTracker:
    """Turns per-frame results into a stable round state.

    * confirm: ``confirm_frames`` active frames within ``confirm_window`` s (a very strong single
      frame counts double)
    * hold: once active, uncertain / invalid frames keep the round active (``inputs_ok`` goes False
      for invalid ones so the caller pauses clicking)
    * end: a results frame, or ``end_frames`` *valid* no-minigame frames spanning ``end_seconds``
    """

    def __init__(self, confirm_frames=2, confirm_window=1.5, end_frames=4, end_seconds=1.5,
                 stale_after=1.0, clock=time.monotonic):
        self.confirm_frames = confirm_frames
        self.confirm_window = confirm_window
        self.end_frames = end_frames
        self.end_seconds = end_seconds
        self.stale_after = stale_after
        self.clock = clock
        self.reset()

    def reset(self, state=T_IDLE):
        self.state = state
        self._hits = []
        self._none_since = None
        self._none_n = 0
        self.last = None
        self.last_valid_at = None
        self.last_active_at = None
        self.confirmed_at = None
        self.ended_reason = ""

    def assume_active(self):
        """Used after Study Again when a confirmed round is expected."""
        self.reset(T_CONFIRMING)

    @property
    def active(self):
        return self.state == T_ACTIVE

    def inputs_ok(self):
        """True when it is safe to click: round confirmed and the last picture was valid and recent."""
        if self.state != T_ACTIVE or self.last is None or not self.last.valid:
            return False
        return self.last_valid_at is not None and self.clock() - self.last_valid_at <= self.stale_after

    def update(self, res):
        now = self.clock()
        self.last = res
        if res.state == STATE_INVALID:
            return self.state
        self.last_valid_at = now
        if self.state in (T_IDLE, T_CONFIRMING, T_ENDED, T_RESULTS):
            if res.state == STATE_ACTIVE:
                self._hits = [t for t in self._hits if now - t <= self.confirm_window] + [now]
                strong = res.confidence >= 0.97 and res.families >= 3
                if len(self._hits) >= self.confirm_frames or (strong and len(self._hits) >= 1
                                                              and self.confirm_frames <= 2):
                    self.state = T_ACTIVE
                    self.confirmed_at = self.last_active_at = now
                    self._none_since, self._none_n = None, 0
                else:
                    self.state = T_CONFIRMING
            elif res.state == STATE_NONE:
                self._hits = []
                if self.state == T_CONFIRMING:
                    self.state = T_IDLE
            elif res.state == STATE_RESULTS:
                self._hits = []
            return self.state
        # active
        if res.state == STATE_RESULTS:
            self.state = T_RESULTS
            self.ended_reason = res.reason or "results screen"
            return self.state
        if res.state == STATE_ACTIVE:
            self.last_active_at = now
            self._none_since, self._none_n = None, 0
            return self.state
        if res.state == STATE_UNCERTAIN:
            # keep the round: notification over the panel, OCR hiccup, effects...
            self._none_since, self._none_n = None, 0
            return self.state
        # valid frame and nothing of the minigame
        if self._none_since is None:
            self._none_since = now
        self._none_n += 1
        if self._none_n >= self.end_frames and now - self._none_since >= self.end_seconds:
            self.state = T_ENDED
            self.ended_reason = f"no minigame for {now - self._none_since:.1f}s"
        return self.state
