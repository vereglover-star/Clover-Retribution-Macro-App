"""Clover recognition for the Library minigame - one pipeline used by the live macro, the Test button and
the read-only preview.

Two stages:

1. **Colour segmentation** (fast): an HSV mask per clover type built from the user's picked colour,
   closed so the separate leaves of one clover (split by the dark creases between them) become one blob.
2. **Validation** (only for blobs of plausible size): size relative to the client height, aspect ratio,
   fill, solidity, shape match against a reference clover outline, the pale rim drawn around every
   clover, the top-to-bottom shading of the leaves, colour consistency and - when the user captured
   examples - visual similarity to those examples.

Everything is relative to the client height, so it works at any window size. Nothing here captures the
screen or clicks.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

TYPES = ("gold", "silver", "bronze")
PRIORITY = {"gold": 0, "silver": 1, "bronze": 2}
DEFAULT_COLORS = {"gold": (255, 180, 51), "silver": (164, 178, 178), "bronze": (198, 62, 37)}
REF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clover_reference")
SHAPE_SIDE = 48

_REF_SHAPE = None


def reference_shape():
    global _REF_SHAPE
    if _REF_SHAPE is None:
        img = cv2.imread(os.path.join(REF_DIR, "clover_shape.png"), cv2.IMREAD_GRAYSCALE)
        if img is None:  # fallback: four overlapping circles
            img = np.zeros((SHAPE_SIDE, SHAPE_SIDE), np.uint8)
            c, r = SHAPE_SIDE // 2, SHAPE_SIDE // 4
            for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                cv2.circle(img, (c + dx * r, c + dy * r), r + 2, 255, -1)
        _REF_SHAPE = cv2.resize(img, (SHAPE_SIDE, SHAPE_SIDE), interpolation=cv2.INTER_AREA) > 127
    return _REF_SHAPE


# --------------------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------------------

@dataclass
class CloverConfig:
    colors: dict = field(default_factory=lambda: dict(DEFAULT_COLORS))
    enabled: dict = field(default_factory=lambda: {t: True for t in TYPES})
    sensitivity: float = 0.5          # 0 = strict colours, 1 = loose
    min_confidence: float = 0.62
    min_size: float = 0.035           # clover diameter / client height
    max_size: float = 0.14
    priority: tuple = TYPES
    examples: dict = field(default_factory=dict)   # type -> [BGR patches]
    max_proc_height: int = 640

    @classmethod
    def from_settings(cls, settings, examples=None):
        s = settings or {}
        vis = s.get("clover_vision") or {}
        colors = dict(DEFAULT_COLORS)
        for k, v in (s.get("clover_colors") or {}).items():
            if k in colors and v and len(v) >= 3:
                colors[k] = tuple(int(c) for c in v[:3])
        en = {t: bool((vis.get("enabled") or {}).get(t, True)) for t in TYPES}
        pr = tuple(t for t in (vis.get("priority") or TYPES) if t in TYPES) or TYPES
        return cls(colors=colors, enabled=en,
                   sensitivity=float(vis.get("sensitivity", 0.5)),
                   min_confidence=float(vis.get("min_confidence", 0.62)),
                   min_size=float(vis.get("min_size", 0.035)), max_size=float(vis.get("max_size", 0.14)),
                   priority=pr, examples=examples or {})


@dataclass
class Candidate:
    type: str
    bbox: tuple                     # x1, y1, x2, y2 in image pixels
    center: tuple                   # click point, image pixels
    confidence: float
    accepted: bool
    reason: str = ""
    features: dict = field(default_factory=dict)

    def to_screen(self, origin):
        ox, oy = origin
        return (self.center[0] + ox, self.center[1] + oy)


@dataclass
class CloverResult:
    accepted: list
    rejected: list
    elapsed_ms: float
    size: tuple
    scale: float = 1.0

    def best(self, priority=TYPES):
        order = {t: i for i, t in enumerate(priority)}
        return sorted(self.accepted, key=lambda c: (order.get(c.type, 9), -c.confidence))


# --------------------------------------------------------------------------------------------------
# stage 1 - colour
# --------------------------------------------------------------------------------------------------

def rgb_to_hsv(rgb):
    return [int(v) for v in cv2.cvtColor(np.uint8([[list(rgb)[:3]]]), cv2.COLOR_RGB2HSV)[0][0]]


def color_ranges(rgb, sensitivity=0.5):
    """HSV ranges (list of (lo, hi)) for a picked colour. Chromatic colours use a tight hue band and
    allow the darker/lighter shading of the leaves; greys (silver) use low saturation + brightness."""
    h, s, v = rgb_to_hsv(rgb)
    sens = max(0.0, min(1.0, float(sensitivity)))
    if s < 60:   # achromatic - silver
        s_hi = int(min(255, s + 30 + 40 * sens))
        v_lo = int(max(60, v - 45 - 50 * sens))
        v_hi = int(min(255, v + 40 + 40 * sens))
        if s >= 8:   # a tinted grey (silver is slightly blue-green): keep that tint, or grey-lavender
                     # floors match too and swallow the clovers into one huge blob
            band = 10 + 14 * sens
            return [((int(max(0, h - band)), int(max(7, s * 0.4)), v_lo), (int(min(179, h + band)), s_hi, v_hi))]
        return [((0, 0, v_lo), (179, s_hi, v_hi))]
    tol = 2.5 + 3.0 * sens
    s_lo = int(max(70, s * (0.85 - 0.30 * sens)))
    v_lo = int(max(55, v * (0.55 - 0.25 * sens)))
    lo, hi = h - tol, h + tol
    out = []
    if lo < 0:
        out.append(((int(round(180 + lo)), s_lo, v_lo), (179, 255, 255)))
        lo = 0
    if hi > 179:
        out.append(((0, s_lo, v_lo), (int(round(hi - 180)), 255, 255)))
        hi = 179
    out.append(((int(round(lo)), s_lo, v_lo), (int(round(hi)), 255, 255)))
    return out


def strict_ranges(rgb, sensitivity=0.5):
    """Only the clover's own deep, bright colour. The normal ranges also take in dull reddish wood and
    some books, and a clover standing in front of those merges with them into one shapeless blob.
    Empty for greys (silver)."""
    h, s, v = rgb_to_hsv(rgb)
    if s < 60:
        return []
    s_lo, v_lo = int(s * 0.82), int(v * 0.65)
    return [((lo[0], s_lo, v_lo), hi) for lo, hi in color_ranges(rgb, sensitivity)]


def color_mask(hsv, rgb, sensitivity=0.5, ranges=None):
    m = None
    for lo, hi in ranges or color_ranges(rgb, sensitivity):
        part = cv2.inRange(hsv, np.array(lo, np.uint8), np.array(hi, np.uint8))
        m = part if m is None else cv2.bitwise_or(m, part)
    return m


# --------------------------------------------------------------------------------------------------
# stage 2 - validation
# --------------------------------------------------------------------------------------------------

def _norm_mask(mask):
    ys, xs = np.where(mask > 0)
    if not len(ys):
        return np.zeros((SHAPE_SIDE, SHAPE_SIDE), bool)
    sub = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    hh, ww = sub.shape
    side = max(hh, ww)
    pad = np.zeros((side, side), np.uint8)
    pad[(side - hh) // 2:(side - hh) // 2 + hh, (side - ww) // 2:(side - ww) // 2 + ww] = sub
    return cv2.resize(pad, (SHAPE_SIDE, SHAPE_SIDE), interpolation=cv2.INTER_AREA) > 127


def shape_iou(filled):
    nm = _norm_mask(filled)
    ref = reference_shape()
    return float((nm & ref).sum()) / max(1, int((nm | ref).sum()))


def _clamp01(v):
    return max(0.0, min(1.0, float(v)))


def _example_similarity(patch, examples):
    if patch is None or not patch.size or not examples:
        return None
    best = -1.0
    g = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    hp = cv2.calcHist([cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)], [0, 1], None, [30, 16], [0, 180, 0, 256])
    cv2.normalize(hp, hp)
    for ex in examples:
        if ex is None or not ex.size:
            continue
        e = cv2.resize(ex, (g.shape[1], g.shape[0]), interpolation=cv2.INTER_AREA)
        ncc = float(cv2.matchTemplate(g, cv2.cvtColor(e, cv2.COLOR_BGR2GRAY), cv2.TM_CCOEFF_NORMED)[0][0])
        he = cv2.calcHist([cv2.cvtColor(e, cv2.COLOR_BGR2HSV)], [0, 1], None, [30, 16], [0, 180, 0, 256])
        cv2.normalize(he, he)
        hist = float(cv2.compareHist(hp, he, cv2.HISTCMP_CORREL))
        best = max(best, 0.5 * _clamp01((ncc + 0.2) / 1.0) + 0.5 * _clamp01(hist))
    return best if best >= 0 else None


def analyse_blob(img, hsv, blob_mask, bbox, ctype, rgb, H, cfg, raw_mask=None):
    """Score one blob. Returns (confidence, reason_if_rejected, features, click_point)."""
    x1, y1, x2, y2 = bbox
    w, h = x2 - x1, y2 - y1
    feats = {}
    d = max(w, h) / float(H)
    feats["size"] = round(d, 4)
    if d < cfg.min_size:
        return 0.0, f"too small ({d:.3f} x height, min {cfg.min_size})", feats, None
    if d > cfg.max_size:
        return 0.0, f"too big ({d:.3f} x height, max {cfg.max_size})", feats, None
    ar = w / float(max(1, h))
    feats["aspect"] = round(ar, 2)
    if not (0.55 <= ar <= 1.8):
        return 0.0, f"wrong shape (aspect {ar:.2f})", feats, None
    sub = blob_mask[y1:y2, x1:x2]
    cs, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cs:
        return 0.0, "empty", feats, None
    filled = np.zeros_like(sub)
    cv2.drawContours(filled, cs, -1, 255, -1)
    area = float((filled > 0).sum())
    extent = area / float(max(1, w * h))
    hull = cv2.convexHull(np.vstack(cs))
    solidity = area / max(1.0, float(cv2.contourArea(hull)))
    feats.update(extent=round(extent, 2), solidity=round(solidity, 2))
    if extent < 0.30:
        return 0.0, f"too hollow/thin (fill {extent:.2f}) - lines, symbols or circles", feats, None
    if extent > 0.93:
        return 0.0, f"solid rectangle (fill {extent:.2f}) - UI/book", feats, None
    if solidity < 0.55:
        return 0.0, f"ragged outline (solidity {solidity:.2f})", feats, None
    iou = shape_iou(filled)
    feats["shape_iou"] = round(iou, 2)
    if iou < 0.55:
        return 0.0, f"doesn't have the four-leaf outline (shape {iou:.2f})", feats, None
    # pale rim around the clover + vertical shading of the leaves
    pad = max(3, int(H * 0.007))
    X0, Y0 = max(0, x1 - pad), max(0, y1 - pad)
    X1, Y1 = min(img.shape[1], x2 + pad), min(img.shape[0], y2 + pad)
    big = np.zeros((Y1 - Y0, X1 - X0), np.uint8)
    big[y1 - Y0:y2 - Y0, x1 - X0:x2 - X0] = filled
    k = max(3, int(H * 0.006)) | 1
    ring = cv2.dilate(big, np.ones((k, k), np.uint8)) > 0
    ring &= big == 0
    hs = hsv[Y0:Y1, X0:X1]
    body = hs[big > 0]
    if not len(body):
        return 0.0, "empty", feats, None
    bv, bs = float(body[:, 2].mean()), float(body[:, 1].mean())
    pale = (hs[:, :, 2] >= max(165, bv + 15)) & (hs[:, :, 1] <= max(40.0, min(130.0, bs * 0.6)))
    rim = float((pale & ring).sum()) / max(1, int(ring.sum()))
    rows = np.where(big.any(1))[0]
    third = max(1, len(rows) // 3)
    top, bot = rows[:third], rows[-third:]
    vt = hs[top][big[top] > 0][:, 2].mean() if (big[top] > 0).any() else bv
    vb = hs[bot][big[bot] > 0][:, 2].mean() if (big[bot] > 0).any() else bv
    grad = float(vt - vb)
    in_color = float(((raw_mask[y1:y2, x1:x2] > 0) & (filled > 0)).sum()) / max(1.0, area) \
        if raw_mask is not None else 1.0
    feats.update(rim=round(rim, 2), shading=round(grad, 1), color_fill=round(in_color, 2))
    shape_s = _clamp01((iou - 0.45) / 0.35)
    rim_s = _clamp01(rim / 0.25)
    shade_s = _clamp01(grad / 50.0)
    color_s = _clamp01((in_color - 0.3) / 0.5)
    lo, hi = cfg.min_size, cfg.max_size
    size_s = _clamp01(min((d - lo) / max(1e-6, 0.015), (hi - d) / max(1e-6, 0.03)))
    patch = img[y1:y2, x1:x2]
    sim = _example_similarity(patch, cfg.examples.get(ctype))
    if sim is not None:
        feats["example"] = round(sim, 2)
        conf = 0.22 * shape_s + 0.20 * rim_s + 0.18 * shade_s + 0.10 * color_s + 0.08 * size_s + 0.22 * sim
    else:
        conf = 0.25 * shape_s + 0.25 * rim_s + 0.25 * shade_s + 0.15 * color_s + 0.10 * size_s
    # click point: inside the clover, as close to its centre as possible
    m = cv2.moments(filled, binaryImage=True)
    cx, cy = (m["m10"] / m["m00"], m["m01"] / m["m00"]) if m["m00"] else (w / 2, h / 2)
    dist = cv2.distanceTransform((filled > 0).astype(np.uint8), cv2.DIST_L2, 3)
    ix, iy = int(round(cx)), int(round(cy))
    if not (0 <= iy < h and 0 <= ix < w) or dist[iy, ix] < max(1.0, dist.max() * 0.35):
        yy, xx = np.indices(dist.shape)
        score = dist - 0.15 * np.hypot(xx - cx, yy - cy)
        iy, ix = np.unravel_index(int(np.argmax(score)), score.shape)
    feats["click_depth"] = round(float(dist[iy, ix]) / max(1.0, float(dist.max())), 2)
    return conf, "", feats, (x1 + int(ix), y1 + int(iy))


def _merge_close_boxes(stats, gap, max_side):
    """Group components whose boxes are within ``gap`` px (the leaves of one clover), as long as the
    group stays clover-sized. Union-find over a vectorised overlap test."""
    n = len(stats)
    if not n:
        return []
    st = np.array([[s[0], s[1], s[0] + s[2], s[1] + s[3]] for s in stats], dtype=np.int64)
    x1, y1, x2, y2 = st[:, 0:1], st[:, 1:2], st[:, 2:3], st[:, 3:4]
    near = (x1 - gap <= x2.T) & (x1.T - gap <= x2) & (y1 - gap <= y2.T) & (y1.T - gap <= y2)
    parent = list(range(n))
    box = {i: list(st[i]) for i in range(n)}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i, j in zip(*np.nonzero(np.triu(near, 1))):
        ri, rj = root(int(i)), root(int(j))
        if ri == rj:
            continue
        a, b = box[ri], box[rj]
        u = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
        if max(u[2] - u[0], u[3] - u[1]) <= max_side:
            parent[rj] = ri
            box[ri] = u
    groups = {}
    for i in range(n):
        groups.setdefault(root(i), []).append(i)
    return [[int(v) for v in box[r]] + [m] for r, m in groups.items()]


CAUTION_CONFIDENCE = 0.75


def detect_clovers(img, cfg=None, area=None, exclude=(), keep_rejected=True, caution=()):
    """Find clovers in a BGR picture.

    ``area``    (x1, y1, x2, y2) playable area in image pixels (None = whole picture)
    ``exclude`` rectangles to ignore (panel, bars, buttons, notifications...)
    Returns :class:`CloverResult` with accepted candidates (sorted by priority) and, for diagnostics,
    the rejected ones with a reason.
    """
    t0 = time.perf_counter()
    cfg = cfg or CloverConfig()
    H0, W0 = img.shape[:2]
    # work only on the playable area (cropped, not masked) and at a capped resolution
    ox = oy = 0
    if area:
        ax1, ay1 = max(0, int(area[0])), max(0, int(area[1]))
        ax2, ay2 = min(W0, int(area[2])), min(H0, int(area[3]))
        if ax2 - ax1 < 8 or ay2 - ay1 < 8:
            return CloverResult([], [], 0.0, (W0, H0), 1.0)
        img_c, ox, oy = img[ay1:ay2, ax1:ax2], ax1, ay1
    else:
        img_c = img
    scale = 1.0
    if H0 > cfg.max_proc_height:
        scale = cfg.max_proc_height / float(H0)
        work = cv2.resize(img_c, (max(1, int(img_c.shape[1] * scale)), max(1, int(img_c.shape[0] * scale))),
                          interpolation=cv2.INTER_AREA)
    else:
        work = img_c
    H = int(round(H0 * scale))          # sizes stay relative to the full client height
    hh_, ww_ = work.shape[:2]
    W = ww_
    hsv = cv2.cvtColor(work, cv2.COLOR_BGR2HSV)
    valid = np.full((hh_, ww_), 255, np.uint8)
    for r in exclude or ():
        if r:
            ex1, ey1, ex2, ey2 = (int(round((v - o) * scale)) for v, o in zip(r, (ox, oy, ox, oy)))
            valid[max(0, ey1):max(0, ey2), max(0, ex1):max(0, ex2)] = 0
    close_k = max(3, int(H * 0.012)) | 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))
    open_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    accepted, rejected = [], []
    min_area = (cfg.min_size * H) ** 2 * 0.25
    # The normal colours first; then, for gold/bronze, the strict colour twice (the second time without
    # joining nearby pieces, which glues a clover to a book of the same red next to it).
    join = int(H * 0.012)
    plan = [(t, None, kernel, join) for t in TYPES]
    for t in TYPES:
        strict = strict_ranges(cfg.colors.get(t, DEFAULT_COLORS[t]), cfg.sensitivity)
        if strict:
            plan += [(t, strict, kernel, join), (t, strict, open_k, 1)]
    # Gold also sits on the orange magic circle: wipe out thin lines before joining, or they become part of it.
    gold = strict_ranges(cfg.colors.get("gold", DEFAULT_COLORS["gold"]), cfg.sensitivity)
    if gold:
        plan.append(("gold", gold, kernel, join, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))))
    for ctype, ranges, close_with, gap, *line_filter in plan:
        if not cfg.enabled.get(ctype, True) or (ranges and accepted):   # extra passes: only when nothing yet
            continue
        rgb = cfg.colors.get(ctype, DEFAULT_COLORS[ctype])
        raw = color_mask(hsv, rgb, cfg.sensitivity, ranges)
        raw = cv2.bitwise_and(raw, valid)
        raw = cv2.morphologyEx(raw, cv2.MORPH_OPEN, line_filter[0] if line_filter else open_k)
        blob = cv2.morphologyEx(raw, cv2.MORPH_CLOSE, close_with)
        n, lab, st, _ = cv2.connectedComponentsWithStats(blob)
        comps = [(i, st[i]) for i in range(1, n) if st[i][4] >= max(6, min_area * 0.15)]
        if not comps:
            continue
        groups = _merge_close_boxes([c[1] for c in comps], gap, int(H * cfg.max_size))
        pad = max(3, int(H * 0.007)) + 2
        for gx1, gy1, gx2, gy2, members in groups:
            bbox = (gx1, gy1, gx2, gy2)
            gw, gh = gx2 - gx1, gy2 - gy1
            d = max(gw, gh) / float(H)
            # cheap geometric rejections before any per-pixel work
            if d < cfg.min_size * 0.6:
                continue
            quick = ""
            if d < cfg.min_size:
                quick = f"too small ({d:.3f} x height)"
            elif d > cfg.max_size:
                quick = f"too big ({d:.3f} x height)"
            elif not (0.55 <= gw / float(max(1, gh)) <= 1.8):
                quick = f"wrong shape (aspect {gw / float(max(1, gh)):.2f})"
            if quick:
                if keep_rejected:
                    rejected.append(_cand(ctype, bbox, scale, 0.0, False, quick, {"size": round(d, 4)}))
                continue
            # local window around the group (with room for the rim)
            X0, Y0, X1, Y1 = max(0, gx1 - pad), max(0, gy1 - pad), min(W, gx2 + pad), min(hh_, gy2 + pad)
            ids = [comps[m][0] for m in members]
            local = np.isin(lab[Y0:Y1, X0:X1], ids).astype(np.uint8) * 255
            lb = (gx1 - X0, gy1 - Y0, gx2 - X0, gy2 - Y0)
            conf, why, feats, pt = analyse_blob(work[Y0:Y1, X0:X1], hsv[Y0:Y1, X0:X1], local, lb, ctype, rgb, H,
                                                cfg, raw[Y0:Y1, X0:X1])
            if pt:
                pt = (pt[0] + X0, pt[1] + Y0)
            if not why and conf < cfg.min_confidence:
                why = f"not clover-like enough ({conf:.2f} < {cfg.min_confidence:.2f})"
            if why:
                if keep_rejected:
                    rejected.append(_cand(ctype, bbox, scale, conf, False, why, feats, pt))
                continue
            accepted.append(_cand(ctype, bbox, scale, conf, True, "", feats, pt))
    if ox or oy:
        for c in accepted + rejected:
            c.bbox = (c.bbox[0] + ox, c.bbox[1] + oy, c.bbox[2] + ox, c.bbox[3] + oy)
            c.center = (c.center[0] + ox, c.center[1] + oy)
    for c in list(accepted):
        if c.confidence < CAUTION_CONFIDENCE and any(
                r[0] <= c.center[0] < r[2] and r[1] <= c.center[1] < r[3] for r in caution or ()):
            accepted.remove(c)
            c.accepted, c.reason = False, f"not clear enough for the chat/notification corner ({c.confidence:.2f})"
            rejected.append(c)
    accepted = _suppress_overlaps(accepted, cfg.priority)
    order = {t: i for i, t in enumerate(cfg.priority)}
    accepted.sort(key=lambda c: (order.get(c.type, 9), -c.confidence))
    return CloverResult(accepted, rejected, (time.perf_counter() - t0) * 1000.0, (W0, H0), scale)


def _cand(ctype, bbox, scale, conf, ok, why, feats, pt=None):
    inv = 1.0 / scale
    b = tuple(int(round(v * inv)) for v in bbox)
    c = (int(round(pt[0] * inv)), int(round(pt[1] * inv))) if pt else ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)
    return Candidate(ctype, b, c, round(float(conf), 3), ok, why, feats)


def _suppress_overlaps(cands, priority):
    """One clover = one target: when two types claim the same spot (e.g. a bronze clover's pale rim
    read as silver), keep the more confident one."""
    keep = []
    for c in sorted(cands, key=lambda c: -c.confidence):
        cx, cy = c.center
        if any(k.bbox[0] <= cx <= k.bbox[2] and k.bbox[1] <= cy <= k.bbox[3] for k in keep):
            continue
        keep.append(c)
    return keep


# --------------------------------------------------------------------------------------------------
# tracking clicked clovers between frames
# --------------------------------------------------------------------------------------------------

class ClickTracker:
    """Remembers what was clicked so one clover is clicked once. A target near a recent click is
    skipped for ``cooldown`` s; if it is *still* there after ``retry_after`` s (the click didn't
    register), one retry is allowed."""

    def __init__(self, cooldown=0.9, retry_after=0.45, max_retries=1, clock=time.monotonic):
        self.cooldown, self.retry_after, self.max_retries = cooldown, retry_after, max_retries
        self.clock = clock
        self.clicks = []   # dicts: x, y, r, t, type, tries

    def reset(self):
        self.clicks = []

    def _prune(self, now):
        self.clicks = [c for c in self.clicks if now - c["t"] < self.cooldown + self.retry_after * 2]

    def allow(self, x, y, radius, ctype=None):
        now = self.clock()
        self._prune(now)
        for c in self.clicks:
            # A clicked clover stays put. A new one can appear right beside it, often in another colour:
            # that is not the same clover and must not wait out the cooldown.
            same = not ctype or not c["type"] or ctype == c["type"]
            if math.hypot(x - c["x"], y - c["y"]) <= max(radius, c["r"]) * (0.5 if same else 0.25):
                age = now - c["t"]
                if age >= self.retry_after and c["tries"] <= self.max_retries and age < self.cooldown + \
                        self.retry_after:
                    return "retry"
                return False
        return True

    def record(self, x, y, radius, ctype=None, retry=False):
        now = self.clock()
        for c in self.clicks:
            if retry and math.hypot(x - c["x"], y - c["y"]) <= max(radius, c["r"]):
                c.update(t=now, tries=c["tries"] + 1)
                return
        self.clicks.append({"x": x, "y": y, "r": radius, "t": now, "type": ctype, "tries": 1})


# --------------------------------------------------------------------------------------------------
# examples + preview
# --------------------------------------------------------------------------------------------------

def find_blob_near(img, point, ctype, cfg=None, radius_frac=0.12):
    """For 'Capture clover example': the best candidate of ``ctype`` near ``point`` (image pixels),
    accepted or not, so the user can save it."""
    cfg = cfg or CloverConfig()
    H = img.shape[0]
    r = int(H * radius_frac)
    x, y = point
    area = (max(0, x - r), max(0, y - r), min(img.shape[1], x + r), min(H, y + r))
    loose = CloverConfig(**{**cfg.__dict__, "min_confidence": 0.0, "examples": {}})
    loose.enabled = {t: t == ctype for t in TYPES}
    res = detect_clovers(img, loose, area=area)
    cands = res.accepted + [c for c in res.rejected if c.features.get("size")]
    if not cands:
        return None
    return min(cands, key=lambda c: math.hypot(c.center[0] - x, c.center[1] - y))


def estimate_color(img, cand, rgb=None):
    """Median RGB of the clover's own pixels (for 'Auto-detect colours'), or None."""
    x1, y1, x2, y2 = (int(v) for v in cand.bbox)
    patch = img[max(0, y1):y2, max(0, x1):x2]
    if patch.size == 0:
        return None
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = color_mask(hsv, rgb or DEFAULT_COLORS[cand.type], 1.0) > 0
    if mask.sum() < 12:
        return None
    px = patch[mask]
    b, g, r = (int(v) for v in np.median(px, axis=0))
    return (r, g, b)


COLORS_BGR = {"gold": (40, 200, 255), "silver": (220, 220, 220), "bronze": (60, 110, 230)}


def draw_preview(img, result, area=None, exclude=(), show_rejected=True):
    """Read-only picture of what the detector sees: green-ish boxes + type + confidence for accepted
    clovers, thin red boxes + reason for rejected ones, blue = playable area, grey = excluded UI."""
    out = img.copy()
    H = out.shape[0]
    fs = max(0.4, H / 1600.0)
    th = max(1, int(H / 500))
    if area:
        cv2.rectangle(out, tuple(map(int, area[:2])), tuple(map(int, area[2:])), (255, 160, 40), th)
    for r in exclude or ():
        if r:
            sub = out[int(r[1]):int(r[3]), int(r[0]):int(r[2])]
            if sub.size:
                sub[:] = (sub * 0.45).astype(np.uint8)
    if show_rejected:
        for c in result.rejected:
            if not c.features.get("size") or c.features.get("size", 0) < 0.02:
                continue
            x1, y1, x2, y2 = c.bbox
            cv2.rectangle(out, (x1, y1), (x2, y2), (40, 40, 210), 1)
            cv2.putText(out, (c.reason or "")[:28], (x1, max(10, y1 - 3)), cv2.FONT_HERSHEY_SIMPLEX, fs * 0.7,
                        (60, 60, 230), 1, cv2.LINE_AA)
    for c in result.accepted:
        x1, y1, x2, y2 = c.bbox
        col = COLORS_BGR.get(c.type, (0, 255, 0))
        cv2.rectangle(out, (x1, y1), (x2, y2), (60, 220, 90), th + 1)
        cv2.circle(out, c.center, max(3, th * 2), col, -1)
        cv2.circle(out, c.center, max(3, th * 2), (0, 0, 0), 1)
        cv2.putText(out, f"{c.type} {c.confidence:.2f}", (x1, max(12, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, fs,
                    (60, 230, 90), th, cv2.LINE_AA)
    return out
