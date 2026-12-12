"""One Library minigame round: wait for it, play it, notice its end - with explicit states.

Everything here works on **one fresh client-area frame per loop**:

    capture (screen backend)  ->  BUS.publish(frame)
        -> minigame_detector.detect(frame, fresh OCR lines, results hint)  -> MinigameTracker
        -> clover_detector.detect_clovers(frame, playable area)            -> one click, then a new frame

Slow work runs beside the loop in :class:`RoundWatcher` (one thread): OCR of the score panel / close
button (for confirmation and the dashboard) and template matching of the results screen (Study Again
variants, Max Level, Leave). The loop only reads their latest results - OCR never delays a click.

Safety rules:

* no input unless the round is confirmed, the frame is fresh and valid, the point is inside the
  playable area, Roblox is in front and owns that pixel, and the run is still the current one
  (checked again after every blocking call);
* uncertain / invalid frames during a round pause clicking but do not end the round;
* the round ends only on a results screen or after several valid frames without any minigame sign.
"""
from __future__ import annotations

import os
import traceback
import sys
import threading
import time

import cv2

import capture
import clover_detector as cd
import minigame_detector as md
import training_variants as tv

# --------------------------------------------------------------------------------------------------
# lifecycle states (shown on the dashboard)
# --------------------------------------------------------------------------------------------------

IDLE = "Idle"
NAVIGATING = "Navigating"
OPENING_DIALOGUE = "Opening dialogue"
SELECTING_SPELL = "Selecting spell"
WAITING_MINIGAME = "Waiting for minigame"
PLAYING = "Playing minigame"
WAITING_RESULTS = "Waiting for results"
PAUSED = "Paused"
STOPPED = "Stopped"
DETECTION_ERROR = "Detection error"

STATES = (IDLE, NAVIGATING, OPENING_DIALOGUE, SELECTING_SPELL, WAITING_MINIGAME, PLAYING, WAITING_RESULTS,
          PAUSED, STOPPED, DETECTION_ERROR)

# round outcomes
RESULTS = "results"         # results screen seen (Study Again / Leave / Max level)
ENDED = "ended"             # minigame gone, back to normal gameplay
NO_START = "no_start"       # it never started
STOPPED_OUT = "stopped"     # macro stopped / run replaced
LOST = "lost"               # Roblox window gone


class RoundResult:
    def __init__(self, outcome, reason="", results=None, clicks=None, score=None, confirmed_at=None):
        self.outcome = outcome
        self.reason = reason
        self.results = results or {}     # {"kind": "study_again"/"study_maxed"/"study_leave", "hit": Hit}
        self.clicks = clicks or {}
        self.score = score
        self.confirmed_at = confirmed_at

    @property
    def played(self):
        return self.confirmed_at is not None

    def __repr__(self):
        return f"RoundResult({self.outcome!r}, {self.reason!r}, clicks={self.clicks})"


# --------------------------------------------------------------------------------------------------
# results-screen templates
# --------------------------------------------------------------------------------------------------

def results_templates(lib):
    """[(kind, variant-like dict)] for the results screen. Study Again variants: enabled ones only.
    Max Level / Leave keep their single templates (study_maxed / study_leave)."""
    items = []
    for v in tv.enabled(lib.app.settings, "study_again"):
        if tv.has_template(v):
            items.append(("study_again", v))
    for key, name in (("study_maxed", "Max Level"), ("study_leave", "Leave")):
        if lib.has_dialog_template(key):
            items.append((key, {"id": key, "name": name, "enabled": True, "priority": 0, "file": f"{key}.png"}))
    return items


def match_results(lib, frame_bgr, threshold=0.90):
    """{"study_maxed": Hit, "study_again": Hit (best by priority), "study_leave": Hit} on one frame."""
    out = {}
    tpls = results_templates(lib)
    again = [v for k, v in tpls if k == "study_again"]
    if again:
        hits, _ = tv.match(frame_bgr, again, threshold)
        if hits:
            out["study_again"] = hits[0]
    for key in ("study_maxed", "study_leave"):
        v = next((v for k, v in tpls if k == key), None)
        if v is None:
            continue
        tpl = cv2.imread(lib.resolved_dialog_template_path(key))
        if tpl is None or tpl.shape[0] > frame_bgr.shape[0] or tpl.shape[1] > frame_bgr.shape[1]:
            continue
        val, (x, y) = tv.best_match(frame_bgr, tpl, threshold)
        if val >= threshold:
            th, tw = tpl.shape[:2]
            out[key] = tv.Hit(variant=v, score=float(val), center=(x + tw // 2, y + th // 2),
                              rect=(x, y, x + tw, y + th))
    return out


def save_frame(img, name):
    """data/debug/last_round/<name>.png (overwritten every round), written off the click loop."""
    def work(pic):
        try:
            from settings import get_base_path
            d = os.path.join(get_base_path(), "debug", "last_round")
            os.makedirs(d, exist_ok=True)
            cv2.imwrite(os.path.join(d, name + ".png"), pic, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        except Exception as e:
            print(f"save frame: {e}")
    threading.Thread(target=work, args=(img.copy(),), daemon=True).start()


# --------------------------------------------------------------------------------------------------
# watcher thread: OCR + results templates on the shared frame
# --------------------------------------------------------------------------------------------------

class RoundWatcher:
    def __init__(self, lib, ocr_interval=0.8, results_interval=0.4, bus=None):
        self.lib = lib
        self.bus = bus or capture.BUS
        self.ocr_interval = ocr_interval
        self.results_interval = results_interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.ocr = None            # (t, lines)
        self.results = None        # (t, dict)
        self.hint = {}             # lb / panel / close from the latest detection (for tight OCR boxes)
        self.thread = None
        self.ocr_ms = 0.0
        self.results_ms = 0.0
        self.want_results = True
        self.beat = time.monotonic()
        self._watched = None

    def watch(self, thread, log):
        """If the click loop makes no progress for 5 s, write where it is stuck to the log."""
        self.beat = time.monotonic()
        self._watched = (thread, log)

    def _check_stall(self):
        if not self._watched or time.monotonic() - self.beat < 5.0:
            return
        thread, log = self._watched
        self._watched = None
        frame = sys._current_frames().get(thread.ident)
        where = "".join(traceback.format_stack(frame)[-6:]) if frame else "(thread gone)"
        log("The minigame loop has not moved for 5 s - details are in the log file.")
        print("STALL in the minigame loop:\n" + where)

    def start(self):
        self.thread = threading.Thread(target=self._run, name="RoundWatcher", daemon=True)
        self.thread.start()
        return self

    def stop(self, join=1.5):
        self._stop.set()
        t = self.thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=join)

    def set_hint(self, res):
        with self._lock:
            self.hint = {"panel": res.regions.get("panel"), "close": res.regions.get("close_button")}

    def fresh_ocr(self, max_age=1.6):
        with self._lock:
            o = self.ocr
        if o and time.monotonic() - o[0] <= max_age:
            return o[1]
        return None

    def fresh_results(self, max_age=1.0):
        with self._lock:
            r = self.results
        if r and time.monotonic() - r[0] <= max_age:
            return r[1]
        return {}

    def _run(self):
        from utils import SpatialUtils
        reader = None
        try:
            reader = SpatialUtils.load_ocr() or None
        except Exception:
            reader = None
        last_ocr = last_res = 0.0
        seq = -1
        while not self._stop.is_set():
            frame, seq2 = self.bus.wait_newer(seq, 0.25)
            if self._stop.is_set():
                break
            self._check_stall()
            if frame is None or seq2 == seq:
                continue
            seq = seq2
            if frame.age() > 0.5:
                continue
            now = time.monotonic()
            try:
                with self._lock:
                    playing = bool(self.hint.get("panel") and self.hint.get("close"))
                every = max(self.results_interval, 1.2) if playing else self.results_interval
                if self.want_results and now - last_res >= every:
                    last_res = now
                    t0 = time.perf_counter()
                    r = match_results(self.lib, frame.image)
                    self.results_ms = (time.perf_counter() - t0) * 1000
                    with self._lock:
                        self.results = (frame.t, r)
                if reader is not None and now - last_ocr >= self.ocr_interval:
                    last_ocr = now
                    with self._lock:
                        hint = dict(self.hint)
                    t0 = time.perf_counter()
                    lines = md.read_minigame_text(reader, frame.image, panel_rect=hint.get("panel"),
                                                  close_rect=hint.get("close"))
                    self.ocr_ms = (time.perf_counter() - t0) * 1000
                    with self._lock:
                        self.ocr = (frame.t, lines)
            except Exception as e:     # never let the watcher die silently mid-round
                print(f"Round watcher: {type(e).__name__}: {e}")
                time.sleep(0.2)


# --------------------------------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------------------------------

def playable_area(res, w, h, top_ui=None, manual=None):
    """Client-pixel rectangle where clovers may be: between the letterbox bars (or below the top UI
    line when there are none), optionally intersected with the manual Clover Region."""
    top_bar = res.regions.get("top_bar") if res else None
    bottom_bar = res.regions.get("bottom_bar") if res else None
    m = max(2, int(h * 0.01))
    y1 = (top_bar[3] + m) if top_bar else (top_ui if top_ui is not None else int(h * 0.08))
    y2 = (bottom_bar[1] - m) if bottom_bar else h
    x1, x2 = 0, w
    if manual:
        mx1, my1, mx2, my2 = manual
        x1, y1, x2, y2 = max(x1, mx1), max(y1, my1), min(x2, mx2), min(y2, my2)
    if x2 - x1 < 16 or y2 - y1 < 16:
        return None
    return (int(x1), int(y1), int(x2), int(y2))


def ui_caution_zones(w, h):
    """Chat corner (top-left) and notification column (top-right). Clovers do spawn there, so they
    aren't blocked - a candidate there just has to look clearly like a clover."""
    return [(0, 0, int(w * 0.26), int(h * 0.36)), (int(w * 0.80), 0, w, int(h * 0.30))]


def ui_exclusions(res, w, h):
    """Minigame UI that must never be clicked: score panel (+ its progress bar) and close button."""
    out = []
    pad = max(4, int(h * 0.012))
    for key in ("panel", "close_button"):
        r = res.regions.get(key) if res else None
        if r:
            out.append((r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad))
    return out


def inside(pt, rect):
    return rect is not None and rect[0] <= pt[0] < rect[2] and rect[1] <= pt[1] < rect[3]


def clover_examples():
    """{type: [BGR patches]} from data/clover_examples/<type>/*.png (captured on the Clovers page)."""
    from settings import get_base_path
    base = os.path.join(get_base_path(), "clover_examples")
    out = {}
    for t in cd.TYPES:
        d = os.path.join(base, t)
        if not os.path.isdir(d):
            continue
        pics = []
        for f in sorted(os.listdir(d))[:12]:
            if f.lower().endswith(".png"):
                img = cv2.imread(os.path.join(d, f))
                if img is not None:
                    pics.append(img)
        if pics:
            out[t] = pics
    return out


# --------------------------------------------------------------------------------------------------
# the round
# --------------------------------------------------------------------------------------------------

class RoundRunner:
    """Plays one round for a LibraryLogic ``lib``. Needs from it: ``app`` (settings, log), ``running``,
    ``run_id``, ``input_lock``, ``set_state()``, ``publish_status()``, ``toggle_chat()``,
    ``has_dialog_template()``, ``resolved_dialog_template_path()``, ``clover_region_client()``."""

    def __init__(self, lib, clock=time.monotonic, grab=None, click=None, foreground=None, owner_at=None):
        self.lib = lib
        self.app = lib.app
        self.clock = clock
        st = self.app.settings
        low = bool(st.get("low_impact_mode", False))
        try:
            fps = float(st.get("scan_fps", 30) or 30)
        except (TypeError, ValueError):
            fps = 30.0
        self.fps = max(5.0, min(60.0, 15.0 if low else fps))
        self.max_frame_age = 0.30
        self.tracker = md.MinigameTracker(confirm_frames=2, confirm_window=1.5, end_frames=4, end_seconds=1.5,
                                          stale_after=1.0, clock=clock)
        self.cfg = cd.CloverConfig.from_settings(st.settings if hasattr(st, "settings") else st,
                                                 clover_examples())
        self.clicks = cd.ClickTracker(cooldown=0.9, retry_after=0.3, max_retries=1, clock=clock)
        self.watcher = None
        self.stats = {"gold": 0, "silver": 0, "bronze": 0, "total": 0, "frames": 0, "skipped": {}}
        self.timing = {"capture": 0.0, "detect": 0.0, "clover": 0.0, "loop": 0.0}
        self._grab = grab or self._grab_frame
        self._click = click or self._click_screen
        self._foreground = foreground or capture.foreground_window
        self._owner_at = owner_at or capture.top_window_at
        self._last_status = 0.0
        self._last_pause_note = ""
        self.last_result = None

    # ---- plumbing ----
    def _grab_frame(self):
        from utils import roblox_client
        hwnd, rect = roblox_client()
        if not rect:
            return None, "Roblox window minimised or not found"
        try:
            f = capture.CAPTURE.grab_client(hwnd, rect)
        except Exception as e:
            return None, f"capture failed: {e}"
        return f, ""

    @staticmethod
    def _click_screen(x, y):
        from utils import RobloxInputDriver
        if RobloxInputDriver.blocked():
            return False
        # Roblox only notices the cursor is over something after it *moves* there; a jump straight to the
        # spot followed by a click is often ignored (the old macro clicked twice, 5 px apart)
        RobloxInputDriver.move_to(int(x) - 4, int(y) - 2)
        time.sleep(0.008)
        RobloxInputDriver.click_at(int(x), int(y), duration=0.035)
        return True

    def _alive(self, run_id):
        return self.lib.running and getattr(self.lib, "run_id", 0) == run_id

    def _skip(self, why):
        s = self.stats["skipped"]
        s[why] = s.get(why, 0) + 1

    def _pause(self, why):
        if why != self._last_pause_note:
            self._last_pause_note = why
            self.lib.set_state(PAUSED, why)
            self.app.log(f"Paused: {why} - no clicks until it's back.")

    def _unpause(self, state, detail=""):
        if self._last_pause_note:
            self._last_pause_note = ""
            self.app.log("Resumed.")
        if getattr(self.lib, "state", None) != state:
            self.lib.set_state(state, detail)

    def _focus_ok(self, hwnd):
        fg = self._foreground()
        if fg == hwnd:
            self._lost_focus_at = None
            return True
        if getattr(self, "_lost_focus_at", None) is None:
            self._lost_focus_at = self.clock()
        if self.lib.force_focus_on() or self.clock() - self._lost_focus_at > 120.0:
            # optional old behaviour: bring Roblox back (rate limited inside wait_for_roblox_focus)
            if self.clock() - getattr(self, "_focus_try", 0.0) > 2.0:
                self._focus_try = self.clock()
                from utils import focus_roblox
                focus_roblox(hwnd)
            return self._foreground() == hwnd
        return False

    def _publish(self, res, phase, force=False):
        now = self.clock()
        if not force and now - self._last_status < 0.25:
            return
        self._last_status = now
        st = capture.CAPTURE.status()
        self.lib.publish_status({
            "phase": phase, "detector": res.state if res else "-", "confidence": round(res.confidence, 2) if res else 0,
            "tracker": self.tracker.state, "score": res.score if res else None,
            "seconds_left": res.seconds_left if res else None, "spell": res.spell if res else None,
            "clicks": dict((k, self.stats[k]) for k in ("gold", "silver", "bronze", "total")),
            "capture": st["backend"], "latency_ms": st["latency_ms"], "invalid_60s": st["invalid_60s"],
            "fps": round(self.stats.get("fps", 0.0), 1),
            "evidence": res.summary() if res else "",
        })

    # ---- main entry ----
    def run(self, start_timeout=30.0, expect_results=True, resumed=False, already_confirmed=False):
        """Wait for the round (up to ``start_timeout`` s of un-paused time), then play it.

        ``expect_results``: results templates are watched (Study Again / Max Level / Leave).
        ``resumed``: started mid-round; ``already_confirmed``: skip the confirmation frames."""
        lib = self.lib
        run_id = getattr(lib, "run_id", 0)
        self.watcher = RoundWatcher(lib, ocr_interval=1.5 if lib.app.settings.get("low_impact_mode") else 0.8)
        self.watcher.want_results = expect_results
        self.watcher.start()
        helpers = getattr(lib, "helper_threads", None)
        if isinstance(helpers, list):
            helpers.append(self.watcher.thread)
        if already_confirmed:
            self.tracker.reset(md.T_CONFIRMING)
        lib.set_state(WAITING_MINIGAME, "resumed" if resumed else "")
        period = 1.0 / self.fps
        waited = 0.0
        last_t = self.clock()
        phase = "waiting"
        playing_since = None
        res = None
        fps_n, fps_t = 0, self.clock()
        next_note, next_shot, shots = 5.0, 0.0, 0
        self.watcher.watch(threading.current_thread(), self.app.log)
        try:
            while self._alive(run_id):
                t_loop = self.clock()
                self.watcher.beat = time.monotonic()
                dt = t_loop - last_t
                last_t = t_loop

                # ---- get a frame ----
                t0 = time.perf_counter()
                frame, why = self._grab()
                self.timing["capture"] = (time.perf_counter() - t0) * 1000
                if not self._alive(run_id):
                    break
                if frame is None:
                    why = why or "no picture from the screen"
                    self._pause(why)
                    if phase == "waiting" and "not found" in why:
                        waited += dt
                        if waited > start_timeout:
                            return RoundResult(LOST, why)
                    time.sleep(0.25)
                    continue
                if not self._focus_ok(frame.hwnd):
                    self._pause("Roblox isn't the active window")
                    time.sleep(0.2)
                    continue
                capture.BUS.publish(frame)

                # ---- classify ----
                t0 = time.perf_counter()
                ocr = self.watcher.fresh_ocr(1.6)
                results = self.watcher.fresh_results(1.6) if expect_results else {}
                res = md.detect(frame.image, ocr_lines=ocr, results_hint=bool(results))
                self.timing["detect"] = (time.perf_counter() - t0) * 1000
                self.last_result = res
                if res.spell:
                    lib.spell_seen = res.spell
                if res.state == md.STATE_INVALID:
                    capture.CAPTURE.stats.bad()
                self.watcher.set_hint(res)
                state = self.tracker.update(res)
                self.stats["frames"] += 1
                fps_n += 1
                if self.clock() - fps_t >= 1.0:
                    self.stats["fps"] = fps_n / (self.clock() - fps_t)
                    fps_n, fps_t = 0, self.clock()
                if not self._alive(run_id):
                    break

                if phase == "waiting":
                    self._unpause(WAITING_MINIGAME)
                    waited += dt
                    if state == md.T_ACTIVE:
                        phase = "playing"
                        playing_since = self.clock()
                        self.clicks.reset()
                        lib.minigame_running = True
                        lib.set_state(PLAYING, res.spell or "")
                        self.app.log("Minigame started (" + ", ".join(
                            n for n in ("letterbox", "panel", "close_button", "score_ocr", "countdown_ocr", "close_ocr",
                                        "legacy_score") if res.present(n))
                            + (f"; score {res.score[0]}/{res.score[1]}" if res.score else "") + ").")
                        if not self._alive(run_id):
                            break
                        lib.toggle_chat("hide")
                        continue
                    if results and res.state == md.STATE_RESULTS and resumed:
                        return RoundResult(RESULTS, "results screen already open", results, dict(self.stats))
                    if waited > start_timeout:
                        self._publish(res, "waiting", force=True)
                        return RoundResult(NO_START, f"no minigame within {start_timeout:g} s (last: {res.summary()})")
                    self._publish(res, "waiting")
                    if waited >= next_note:
                        next_note += 5.0
                        self.app.log(f"Still looking for the minigame after {waited:.0f} s: {res.summary()}")
                        save_frame(frame.image, f"waiting_{int(waited):02d}s")
                    self._sleep_rest(t_loop, period)
                    continue

                # ---- playing ----
                if state == md.T_RESULTS:
                    lib.set_state(WAITING_RESULTS, res.reason)
                    self._publish(res, "results", force=True)
                    return RoundResult(RESULTS, res.reason, results or self.watcher.fresh_results(2.0),
                                       dict(self.stats), self._score(), playing_since)
                if state == md.T_ENDED:
                    self._publish(res, "ended", force=True)
                    return RoundResult(ENDED, self.tracker.ended_reason, {}, dict(self.stats), self._score(),
                                       playing_since)
                if not self.tracker.inputs_ok():
                    self._skip("frame not trusted")
                    if res.state == md.STATE_INVALID:
                        self._pause(f"minigame picture not trusted ({res.reason})")
                    self._publish(res, "playing")
                    self._sleep_rest(t_loop, period)
                    continue
                self._unpause(PLAYING, res.spell or "")
                if shots < 8 and self.clock() >= next_shot:   # evidence for tuning the clover check
                    next_shot = self.clock() + 4.0
                    shots += 1
                    save_frame(frame.image, f"round_{shots}")
                if res.state == md.STATE_ACTIVE or (res.state == md.STATE_UNCERTAIN and res.present("letterbox")):
                    self._try_click(frame, res, run_id)
                else:
                    self._skip("minigame not visible in this frame")
                self._publish(res, "playing")
                self.timing["loop"] = (self.clock() - t_loop) * 1000
                self._sleep_rest(t_loop, period)
            return RoundResult(STOPPED_OUT, "macro stopped", {}, dict(self.stats), self._score(), playing_since)
        finally:
            lib.minigame_running = False
            self.watcher.stop()
            if isinstance(helpers, list) and self.watcher.thread in helpers:
                helpers.remove(self.watcher.thread)

    def _score(self):
        r = self.last_result
        return r.score if r else None

    def _sleep_rest(self, t_loop, period):
        rest = period - (self.clock() - t_loop)
        if rest > 0:
            time.sleep(rest)

    # ---- clicking ----
    def _try_click(self, frame, res, run_id):
        img = frame.image
        h, w = img.shape[:2]
        manual = self.lib.clover_region_client(frame.rect) if hasattr(self.lib, "clover_region_client") else None
        area = playable_area(res, w, h, top_ui=self.lib.top_ui_line(h) if hasattr(self.lib, "top_ui_line") else None,
                             manual=manual)
        if area is None:
            self._skip("no playable area")
            return False
        t0 = time.perf_counter()
        cres = cd.detect_clovers(img, self.cfg, area=area, exclude=ui_exclusions(res, w, h), keep_rejected=False,
                                 caution=ui_caution_zones(w, h))
        self.timing["clover"] = (time.perf_counter() - t0) * 1000
        for c in cres.best(self.cfg.priority):
            bw, bh = c.bbox[2] - c.bbox[0], c.bbox[3] - c.bbox[1]
            radius = max(bw, bh) * 0.6
            ok = self.clicks.allow(c.center[0], c.center[1], radius, c.type)
            if not ok:
                continue
            # ---- pre-click checks (fresh frame, still active, inside area, Roblox owns the pixel) ----
            if not inside(c.center, area):
                self._skip("outside playable area")
                continue
            if frame.age() > self.max_frame_age:
                self._skip("frame too old")
                return False
            if not self.tracker.inputs_ok() or not self._alive(run_id):
                return False
            sx, sy = frame.to_screen(*c.center)
            if self._foreground() != frame.hwnd:
                self._skip("Roblox not in front")
                return False
            owner = self._owner_at(sx, sy)
            if owner and owner != frame.hwnd:
                self._skip("another window covers the clover")
                return False
            with self.lib.input_lock:
                if not self._alive(run_id):
                    return False
                done = self._click(sx, sy)
            if not done:
                return False
            self.clicks.record(c.center[0], c.center[1], radius, c.type, retry=ok == "retry")
            self.stats[c.type] = self.stats.get(c.type, 0) + 1
            self.stats["total"] += 1
            print(f"-> Clicked {c.type} clover at ({sx}, {sy}) conf {c.confidence:.2f}"
                  + (" (retry)" if ok == "retry" else ""))
            return True      # one click per frame, then look again
        return False


# --------------------------------------------------------------------------------------------------
# read-only diagnostics ("Test Current Minigame")
# --------------------------------------------------------------------------------------------------

def diagnose(lib, save_dir=None, with_ocr=True, log=None):
    """Capture the Roblox window once, run every detector (minigame, results, clovers) and save an
    annotated picture. Sends **no** input. Returns a dict for the GUI."""
    from utils import roblox_client, SpatialUtils
    log = log or lib.app.log
    hwnd, rect = roblox_client()
    if not rect:
        log("Test: Roblox window not found or minimised.")
        return {"ok": False, "why": "Roblox window not found or minimised"}
    t0 = time.perf_counter()
    frame = capture.CAPTURE.grab_client(hwnd, rect)
    cap_ms = (time.perf_counter() - t0) * 1000
    if frame is None:
        log("Test: couldn't capture the Roblox window.")
        return {"ok": False, "why": "capture failed"}
    img = frame.image
    t0 = time.perf_counter()
    vis = md.detect(img)
    vis_ms = (time.perf_counter() - t0) * 1000
    lines, ocr_ms = None, 0.0
    if with_ocr:
        reader = SpatialUtils.load_ocr()
        if reader:
            t0 = time.perf_counter()
            lines = md.read_minigame_text(reader, img, panel_rect=vis.regions.get("panel"),
                                          close_rect=vis.regions.get("close_button"))
            ocr_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    results = match_results(lib, img)
    res_ms = (time.perf_counter() - t0) * 1000
    res = md.detect(img, ocr_lines=lines, results_hint=bool(results))
    h, w = img.shape[:2]
    cfg = cd.CloverConfig.from_settings(lib.app.settings.settings, clover_examples())
    manual = lib.clover_region_client(frame.rect) if hasattr(lib, "clover_region_client") else None
    area = playable_area(res, w, h, top_ui=lib.top_ui_line(h) if hasattr(lib, "top_ui_line") else None,
                         manual=manual)
    excl = ui_exclusions(res, w, h)
    t0 = time.perf_counter()
    cres = cd.detect_clovers(img, cfg, area=area, exclude=excl, keep_rejected=True,
                             caution=ui_caution_zones(w, h)) if area else None
    cl_ms = (time.perf_counter() - t0) * 1000
    preview = cd.draw_preview(img, cres, area=area, exclude=excl) if cres else img.copy()
    for name, r in res.regions.items():
        cv2.rectangle(preview, (int(r[0]), int(r[1])), (int(r[2]), int(r[3])), (255, 160, 60), 2)
        cv2.putText(preview, name, (int(r[0]) + 4, int(r[1]) + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                    (255, 160, 60), 1, cv2.LINE_AA)
    for key, hit in results.items():
        x1, y1, x2, y2 = hit["rect"]
        cv2.rectangle(preview, (x1, y1), (x2, y2), (60, 220, 255), 2)
        cv2.putText(preview, f"{hit['variant']['name']} {hit['score']:.2f}", (x1, max(12, y1 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 220, 255), 1, cv2.LINE_AA)
    cv2.putText(preview, res.summary()[:150], (8, h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 2,
                cv2.LINE_AA)
    path = None
    try:
        from settings import get_base_path
        save_dir = save_dir or os.path.join(get_base_path(), "debug")
        os.makedirs(save_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(save_dir, f"minigame_test_{stamp}.png")
        cv2.imwrite(path, preview)
        cv2.imwrite(os.path.join(save_dir, f"minigame_test_{stamp}_raw.png"), img)
    except Exception:
        path = None
    verdict = {md.STATE_ACTIVE: "MINIGAME ACTIVE", md.STATE_RESULTS: "RESULTS SCREEN",
               md.STATE_UNCERTAIN: "UNCERTAIN", md.STATE_NONE: "NO MINIGAME",
               md.STATE_INVALID: "BAD PICTURE"}[res.state]
    log(f"Test Current Minigame (no clicks): {verdict} - {res.summary()}")
    for n, s in res.signals.items():
        log(f"   {'+' if s.present else '-'} {n}: {s.detail}")
    if results:
        log("   results screen: " + ", ".join(f"{k} = {h['variant']['name']} ({h['score']:.2f})"
                                               for k, h in results.items()))
    if cres:
        acc = ", ".join(f"{c.type} {c.confidence:.2f} at {frame.to_screen(*c.center)}" for c in cres.accepted)
        log(f"   clovers: {len(cres.accepted)} found" + (f" ({acc})" if acc else "")
            + f", {len(cres.rejected)} rejected")
    log(f"   timing: capture {cap_ms:.0f} ms ({frame.backend}), detector {vis_ms:.0f} ms, OCR {ocr_ms:.0f} ms, "
        f"results {res_ms:.0f} ms, clovers {cl_ms:.0f} ms" + (f" - picture saved: {path}" if path else ""))
    return {"ok": True, "result": res, "clovers": cres, "results": results, "preview": preview, "path": path,
            "frame": frame, "timing": {"capture": cap_ms, "detect": vis_ms, "ocr": ocr_ms, "results": res_ms,
                                       "clovers": cl_ms}}
