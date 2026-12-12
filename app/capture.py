"""Screen capture for the macro: one Roblox window, one client-area coordinate system, one backend policy.

Why this exists: the old code switched the *whole app* to ``PrintWindow`` ("compatibility capture")
the first time any picture came back black - and legitimately black pictures are common (the
minigame's black bars, a hidden hotbar corner, loading screens). From then on every capture,
including the clover scan at hundreds of frames a second, asked Windows to re-render the Roblox
window, which is what makes the game flash white.

Policy here:

* ``screen`` (mss / BitBlt of the desktop) is always preferred; it never touches the game window.
* A black *region* is never treated as a backend failure. Only a **full client-area probe** that is
  black while the window is visible and the compatibility picture of the same window is not black,
  confirmed several times over a couple of seconds, counts as a persistent failure.
* Compatibility capture is throttled: one ``PrintWindow`` per window per ``compat_interval`` s; every
  region request in between is cut from that cached picture.
* While in compatibility mode the screen backend is re-probed every ``recover_every`` s and used again
  as soon as it works.
* Stats (backend, latency, invalid frames) are kept for the GUI.
"""
from __future__ import annotations

import collections
import ctypes
import sys
import threading
import time
from dataclasses import dataclass

import numpy as np

IS_WINDOWS = sys.platform.startswith("win")

MODES = ("auto", "screen", "window")
MODE_LABELS = {"auto": "Auto (recommended)", "screen": "Standard screen capture",
               "window": "Compatibility capture (PrintWindow)"}


# --------------------------------------------------------------------------------------------------
# Win32 helpers
# --------------------------------------------------------------------------------------------------

class _BitmapInfo(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32), ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16), ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32),
                ("bmiColors", ctypes.c_uint32 * 3)]


_API = {}


def _api():
    if not IS_WINDOWS:
        return None
    if not _API:
        from ctypes import wintypes as w
        u, g = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32", use_last_error=True)
        sig = ((u.GetWindowRect, w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
               (u.GetClientRect, w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
               (u.ClientToScreen, w.BOOL, [w.HWND, ctypes.POINTER(w.POINT)]),
               (u.GetWindowDC, w.HDC, [w.HWND]), (u.GetDC, w.HDC, [w.HWND]),
               (u.ReleaseDC, ctypes.c_int, [w.HWND, w.HDC]),
               (u.PrintWindow, w.BOOL, [w.HWND, w.HDC, w.UINT]), (u.IsIconic, w.BOOL, [w.HWND]),
               (u.IsWindow, w.BOOL, [w.HWND]), (u.IsWindowVisible, w.BOOL, [w.HWND]),
               (u.GetForegroundWindow, w.HWND, []),
               (u.WindowFromPoint, w.HWND, [w.POINT]), (u.GetAncestor, w.HWND, [w.HWND, w.UINT]),
               (g.CreateCompatibleDC, w.HDC, [w.HDC]),
               (g.CreateCompatibleBitmap, w.HBITMAP, [w.HDC, ctypes.c_int, ctypes.c_int]),
               (g.SelectObject, w.HGDIOBJ, [w.HDC, w.HGDIOBJ]), (g.DeleteObject, w.BOOL, [w.HGDIOBJ]),
               (g.DeleteDC, w.BOOL, [w.HDC]),
               (g.GetDIBits, ctypes.c_int, [w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p,
                                            w.UINT]))
        for fn, res, args in sig:
            fn.restype, fn.argtypes = res, args
        _API.update(u=u, g=g, w=w)
    return _API


def client_rect(hwnd):
    """Client area of ``hwnd`` in physical screen pixels: [l, t, r, b] or None (minimised / gone)."""
    a = _api()
    if not a or not hwnd:
        return None
    u, w = a["u"], a["w"]
    try:
        if not u.IsWindow(hwnd) or u.IsIconic(hwnd):
            return None
        r, p = w.RECT(), w.POINT(0, 0)
        if not u.GetClientRect(hwnd, ctypes.byref(r)) or not u.ClientToScreen(hwnd, ctypes.byref(p)):
            return None
        if r.right < 50 or r.bottom < 50:
            return None
        return [p.x, p.y, p.x + r.right, p.y + r.bottom]
    except Exception:
        return None


def top_window_at(x, y):
    a = _api()
    if not a:
        return 0
    try:
        h = a["u"].WindowFromPoint(a["w"].POINT(int(x), int(y)))
        if not h:
            return 0
        return a["u"].GetAncestor(h, 2) or h
    except Exception:
        return 0


def foreground_window():
    a = _api()
    try:
        return a["u"].GetForegroundWindow() if a else 0
    except Exception:
        return 0


def print_window_client(hwnd):
    """PrintWindow of the *client area* only (no title bar). Every GDI object is released, also on
    failure. Returns (BGRA image, (left, top)) or (None, reason)."""
    a = _api()
    if not a:
        return None, "not Windows"
    u, g = a["u"], a["g"]
    rect = client_rect(hwnd)
    if not rect:
        return None, "window minimised or gone"
    wd, ht = rect[2] - rect[0], rect[3] - rect[1]
    hdc = mem = bmp = old = None
    try:
        hdc = u.GetDC(hwnd)
        if not hdc:
            return None, "GetDC failed"
        mem = g.CreateCompatibleDC(hdc)
        if not mem:
            return None, "CreateCompatibleDC failed"
        bmp = g.CreateCompatibleBitmap(hdc, wd, ht)
        if not bmp:
            return None, "CreateCompatibleBitmap failed"
        old = g.SelectObject(mem, bmp)
        # 1 = PW_CLIENTONLY, 2 = PW_RENDERFULLCONTENT
        if not u.PrintWindow(hwnd, mem, 3):
            return None, "PrintWindow failed"
        bmi = _BitmapInfo(biSize=40, biWidth=wd, biHeight=-ht, biPlanes=1, biBitCount=32, biCompression=0)
        buf = ctypes.create_string_buffer(wd * ht * 4)
        if g.GetDIBits(mem, bmp, 0, ht, buf, ctypes.byref(bmi), 0) != ht:
            return None, "GetDIBits failed"
        img = np.frombuffer(buf, np.uint8).reshape(ht, wd, 4).copy()
        img[:, :, 3] = 255
        return img, (rect[0], rect[1])
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        try:
            if old and mem:
                g.SelectObject(mem, old)
            if bmp:
                g.DeleteObject(bmp)
            if mem:
                g.DeleteDC(mem)
            if hdc:
                u.ReleaseDC(hwnd, hdc)
        except Exception:
            pass


def is_black(img, level=0):
    """True when every sampled pixel is <= level (default: exactly black)."""
    if img is None or not getattr(img, "size", 0):
        return True
    s = img[::7, ::7, :3] if img.ndim == 3 else img[::7, ::7]
    return int(s.max()) <= level


# --------------------------------------------------------------------------------------------------
# frames
# --------------------------------------------------------------------------------------------------

@dataclass
class Frame:
    image: np.ndarray        # BGR, client area
    t: float                 # time.monotonic() when captured
    hwnd: int
    rect: tuple              # client rect in screen pixels (l, t, r, b)
    backend: str
    latency_ms: float

    @property
    def origin(self):
        return self.rect[0], self.rect[1]

    def age(self, now=None):
        return (time.monotonic() if now is None else now) - self.t

    def to_screen(self, x, y):
        return int(self.rect[0] + x), int(self.rect[1] + y)


class CaptureStats:
    def __init__(self):
        self.lock = threading.Lock()
        self.latency = collections.deque(maxlen=60)
        self.invalid = collections.deque(maxlen=200)    # timestamps
        self.switches = collections.deque(maxlen=20)    # (t, text)
        self.frames = 0
        self.compat_calls = 0

    def add(self, ms):
        with self.lock:
            self.latency.append(ms)
            self.frames += 1

    def bad(self, now=None):
        with self.lock:
            self.invalid.append(time.monotonic() if now is None else now)

    def recent_invalid(self, seconds=60):
        now = time.monotonic()
        with self.lock:
            return sum(1 for t in self.invalid if now - t <= seconds)

    def avg_latency(self):
        with self.lock:
            return sum(self.latency) / len(self.latency) if self.latency else 0.0


# --------------------------------------------------------------------------------------------------
# manager
# --------------------------------------------------------------------------------------------------

class CaptureManager:
    PROBE_FAILS_NEEDED = 3
    PROBE_SPAN = 1.5

    def __init__(self, mode="auto", compat_interval=0.25, recover_every=10.0, log=print):
        self.mode = mode if mode in MODES else "auto"
        self.compat_interval = compat_interval
        self.recover_every = recover_every
        self.log = log
        self.stats = CaptureStats()
        self._local = threading.local()
        self._lock = threading.RLock()
        self._screen_failed = False      # persistent screen-backend failure (auto mode)
        self._probe_fails = []
        self._last_recover_try = 0.0
        self._compat_cache = {}          # hwnd -> (t, img, (l, t))
        self.active_backend = "screen"
        self.last_reason = ""

    # ---- configuration ----
    def set_mode(self, mode):
        mode = mode if mode in MODES else "auto"
        with self._lock:
            if mode != self.mode:
                self._note(f"capture mode set to {MODE_LABELS[mode]}")
            self.mode = mode
            if mode != "window":
                self._screen_failed = False
                self._probe_fails = []

    def using_compat(self):
        return self.mode == "window" or (self.mode == "auto" and self._screen_failed)

    def _note(self, text):
        with self.stats.lock:
            self.stats.switches.append((time.time(), text))
        try:
            self.log(f"Capture: {text}")
        except Exception:
            pass

    # ---- backends ----
    def _mss(self):
        sct = getattr(self._local, "sct", None)
        if sct is None:
            import mss
            sct = self._local.sct = (getattr(mss, "MSS", None) or mss.mss)()
        return sct

    def close_thread(self):
        sct = getattr(self._local, "sct", None)
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass
            self._local.sct = None

    def grab_screen(self, region):
        l, t, r, b = (int(v) for v in region)
        if r - l < 1 or b - t < 1:
            raise ValueError(f"empty capture region {region}")
        return np.asarray(self._mss().grab({"left": l, "top": t, "width": r - l, "height": b - t}))

    def _compat_window(self, hwnd, max_age=None):
        max_age = self.compat_interval if max_age is None else max_age
        now = time.monotonic()
        hit = self._compat_cache.get(hwnd)
        if hit and now - hit[0] <= max_age:
            return hit[1], hit[2]
        img, at = print_window_client(hwnd)
        with self.stats.lock:
            self.stats.compat_calls += 1
        if img is None:
            return None, at
        self._compat_cache[hwnd] = (now, img, at)
        return img, at

    def grab_compat(self, region, hwnd):
        img, at = self._compat_window(hwnd)
        if img is None:
            return None
        l, t, r, b = (int(v) for v in region)
        out = np.zeros((max(1, b - t), max(1, r - l), 4), np.uint8)
        out[:, :, 3] = 255
        x1, y1 = max(l, at[0]), max(t, at[1])
        x2, y2 = min(r, at[0] + img.shape[1]), min(b, at[1] + img.shape[0])
        if x2 > x1 and y2 > y1:
            out[y1 - t:y2 - t, x1 - l:x2 - l] = img[y1 - at[1]:y2 - at[1], x1 - at[0]:x2 - at[0]]
        return out

    # ---- public ----
    def grab(self, region, hwnd=0):
        """BGRA picture of a screen region. Never switches backends on its own."""
        t0 = time.perf_counter()
        self._maybe_recover(hwnd)
        img = None
        if self.using_compat() and hwnd:
            img = self.grab_compat(region, hwnd)
            self.active_backend = "window"
        if img is None:
            img = self.grab_screen(region)
            self.active_backend = "screen"
        self.stats.add((time.perf_counter() - t0) * 1000.0)
        return img

    def probe(self, hwnd):
        """Full client-area health check. Returns (ok, reason). In auto mode three failed probes within
        PROBE_SPAN s - screen black while compatibility isn't - switch to compatibility capture."""
        rect = client_rect(hwnd)
        if not rect:
            return False, "Roblox window minimised or not found"
        try:
            scr = self.grab_screen(rect)
        except Exception as e:
            scr = None
            err = f"screen capture error: {e}"
        else:
            err = ""
        if scr is not None and not is_black(scr):
            if self._probe_fails:
                self._probe_fails = []
            return True, ""
        self.stats.bad()
        if self.mode != "auto":
            return False, err or "screen capture is black"
        comp, _ = self._compat_window(hwnd, max_age=0)
        if comp is None or is_black(comp):
            self._probe_fails = []
            return False, err or "the Roblox window itself is black (loading / minimised?)"
        now = time.monotonic()
        self._probe_fails = [t for t in self._probe_fails if now - t <= self.PROBE_SPAN * 2] + [now]
        if len(self._probe_fails) >= self.PROBE_FAILS_NEEDED and \
                now - self._probe_fails[0] >= self.PROBE_SPAN * 0.5 and not self._screen_failed:
            with self._lock:
                self._screen_failed = True
                self._last_recover_try = now
            self._note("standard screen capture keeps returning black for the whole Roblox window - using "
                       f"compatibility capture (max {1 / self.compat_interval:.0f} pictures/s) until it recovers")
        return False, err or "screen capture is black"

    def force_compat(self, reason=""):
        """Auto mode: the caller verified the screen backend is black while the window isn't."""
        if self.mode != "auto" or self._screen_failed:
            return
        with self._lock:
            self._screen_failed = True
            self._last_recover_try = time.monotonic()
        self._note("using compatibility capture" + (f" ({reason})" if reason else ""))

    _last_probe = 0.0

    def maybe_probe(self, hwnd, every=0.5):
        """Called when a captured region came back completely black. At most one full-client probe
        per ``every`` s, so a legitimately black region (letterbox, hidden hotbar) costs nothing."""
        now = time.monotonic()
        if not hwnd or now - self._last_probe < every:
            return None
        self._last_probe = now
        try:
            return self.probe(hwnd)
        except Exception as e:
            return False, str(e)

    def grab_client(self, hwnd, rect=None):
        """One fresh BGR frame of the whole client area as a :class:`Frame` (None if minimised/gone)."""
        import cv2
        rect = rect or client_rect(hwnd)
        if not rect:
            return None
        t0 = time.perf_counter()
        img = self.grab(rect, hwnd)
        if img is None:
            return None
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR) if img.ndim == 3 and img.shape[2] == 4 else img
        return Frame(img, time.monotonic(), hwnd, tuple(rect), self.active_backend,
                     (time.perf_counter() - t0) * 1000.0)

    def _maybe_recover(self, hwnd):
        if not (self.mode == "auto" and self._screen_failed and hwnd):
            return
        now = time.monotonic()
        if now - self._last_recover_try < self.recover_every:
            return
        self._last_recover_try = now
        rect = client_rect(hwnd)
        if not rect:
            return
        try:
            if not is_black(self.grab_screen(rect)):
                with self._lock:
                    self._screen_failed = False
                    self._probe_fails = []
                self._note("standard screen capture works again - switched back")
        except Exception:
            pass

    def status(self):
        return {"mode": self.mode, "label": MODE_LABELS.get(self.mode, self.mode),
                "backend": "compatibility" if self.using_compat() else "screen",
                "latency_ms": round(self.stats.avg_latency(), 1),
                "invalid_60s": self.stats.recent_invalid(60),
                "compat_calls": self.stats.compat_calls,
                "frames": self.stats.frames,
                "switches": list(self.stats.switches)[-5:],
                "reason": self.last_reason}


CAPTURE = CaptureManager()


# --------------------------------------------------------------------------------------------------
# shared frame bus
# --------------------------------------------------------------------------------------------------

class FrameBus:
    """Publishes the latest client-area frame so several detectors (score, popups, hotbar, OCR) use the
    same picture instead of each taking their own. Consumers ask for a frame not older than
    ``max_age``; only when there is none is a new capture taken (by the caller's thread)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None
        self._cond = threading.Condition(self._lock)
        self.seq = 0

    def publish(self, frame):
        with self._cond:
            self._frame = frame
            self.seq += 1
            self._cond.notify_all()

    def latest(self, max_age=None, hwnd=None):
        with self._lock:
            f = self._frame
        if f is None:
            return None
        if hwnd and f.hwnd != hwnd:
            return None
        if max_age is not None and f.age() > max_age:
            return None
        return f

    def wait_newer(self, seq, timeout):
        with self._cond:
            if self.seq == seq:
                self._cond.wait(timeout)
            return self._frame, self.seq

    def clear(self):
        with self._lock:
            self._frame = None


BUS = FrameBus()
