import os
import re
import time
import threading
import math
import numpy as np
import cv2
from route_nav import RouteNav
from utils import RobloxInputDriver, is_roblox_title
from settings import get_base_path
import library_round as lr
import minigame_detector as md
import training_variants as tv
import skill_memory

DIALOG_TEMPLATE_DIR = os.path.join(get_base_path(), "library_templates")
DEFAULT_DIALOG_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "default_library_templates")
DIALOG_MODES = ("image", "manual")
MAX_MOVES = 9
MANUAL_MOVES = 3
DIALOG_BUTTONS = {"clover_training": "Clover Training", **{f"move_{i}": f"Move {i}" for i in range(1, MAX_MOVES + 1)}}


class LibraryLogic(RouteNav):

    ROUTES_DIRNAME = "routes_library"
    BUILTIN_ROUTE = "VunVun's route"
    BUILTIN_DIR = os.path.join("builtin_routes", "library")
    ACTIVE_ROUTE_KEY = "library_active_route"
    USE_ALIGNMENT = False
    ROUTE_TARGET = "wisp"
    E_MARKS_TARGET = False

    def __init__(self, app):
        super().__init__(app)
        self.current_move_idx = 0
        self.click_history = []
        self.GOLD_CLOVER_COLOR = (250, 171, 33)
        self.DEFAULT_CLOVER_COLORS = {"gold": (255, 180, 51), "silver": (164, 178, 178), "bronze": (198, 62, 37)}
        self.DEFAULT_CLOVER_TOLERANCES = {"gold": 5, "silver": 5, "bronze": 5}
        self.minigame_running = False
        self.state, self.state_detail = lr.IDLE, ""
        self.helper_threads = []
        self.status = {}
        self._pending_cost = None
        self.session = {"rounds": 0, "clicks": 0, "gold": 0, "silver": 0, "bronze": 0, "started": None}

    # ---- lifecycle state (dashboard) ----
    def set_state(self, state, detail=""):
        if state == self.state and detail == self.state_detail:
            return
        self.state, self.state_detail = state, detail or ""
        self.status = {**self.status, "state": state, "state_detail": self.state_detail}
        cb = getattr(self.app, "on_macro_status", None)
        if cb:
            try:
                cb(dict(self.status))
            except Exception:
                pass

    def publish_status(self, info):
        self.status = {**self.status, **info, "state": self.state, "state_detail": self.state_detail,
                       "session": dict(self.session)}
        cb = getattr(self.app, "on_macro_status", None)
        if cb:
            try:
                cb(dict(self.status))
            except Exception:
                pass

    def start(self):
        if not self.running:
            self.session = {"rounds": 0, "clicks": 0, "gold": 0, "silver": 0, "bronze": 0, "started": time.time()}
        super().start()

    def stop(self):
        was = self.running
        super().stop()
        if was:
            self.set_state(lr.STOPPED)

    GOLD_PER_TRAINING = tv.DEFAULT_COST
    _gold_lock = threading.Lock()

    def lifetime_gold(self):
        st = self.app.settings
        life = st.get("lifetime_gold")
        if life is None:
            life = max(int(st.get("total_gold", 0) or 0),
                       sum(int(v or 0) for v in (st.get("move_stats") or [])))
        return int(life)

    def spells_gold(self):
        return sum(int(v or 0) for v in self._nine("move_stats", 0)[:self.stats_moves()])

    def stats_moves(self):
        return MAX_MOVES

    def record_gold(self, amount=None):
        amount = self.GOLD_PER_TRAINING if amount is None else amount
        st = self.app.settings
        with self._gold_lock:
            st.settings["lifetime_gold"] = self.lifetime_gold() + amount
            st.settings["total_gold"] = int(st.get("total_gold", 0) or 0) + amount
            stats = self._nine("move_stats", 0)
            i = getattr(self, "current_move_idx", None)
            if isinstance(i, int) and 0 <= i < len(stats):
                stats[i] = int(stats[i] or 0) + amount
            st.save()
        try:
            self.app.root.after(0, self.app.update_gold_display)
        except Exception:
            pass

    def reset_spells_gold(self, i=None):
        st = self.app.settings
        with self._gold_lock:
            st.settings.setdefault("lifetime_gold", self.lifetime_gold())
            stats = self._nine("move_stats", 0)
            for k in (range(len(stats)) if i is None else [i]):
                if 0 <= k < len(stats):
                    stats[k] = 0
            st.save()

    def _nine(self, key, fill):
        st = self.app.settings.settings
        lst = st.get(key)
        if not isinstance(lst, list):
            lst = st[key] = []
        for i in range(len(lst), MAX_MOVES):
            lst.append(fill(i) if callable(fill) else fill)
        del lst[MAX_MOVES:]
        return lst

    def set_move_slot(self, i, slot):
        self._nine("gold_move_slots", lambda k: k + 1)[i] = int(slot)
        self.app.settings.save()

    def move_names(self):
        return self._nine("move_names", "")

    def manual_moves(self):
        st = self.app.settings.settings
        lst = st.get("manual_moves")
        if not isinstance(lst, list):
            lst = st["manual_moves"] = []
        for i in range(len(lst), MANUAL_MOVES):
            lst.append({"train": i == 0, "slot": i + 1})
        del lst[MANUAL_MOVES:]
        return lst

    def train_flags(self):
        if self.dialog_mode() == "manual":
            return [bool(m.get("train")) for m in self.manual_moves()] + [False] * (MAX_MOVES - MANUAL_MOVES)
        if not self.app.settings.get("train_moves"):
            names = self.move_names()
            self.app.settings.settings["train_moves"] = ([bool(n) for n in names] if any(names)
                                                         else [i < 3 for i in range(MAX_MOVES)])
        return list(self._nine("train_moves", False))

    def move_label(self, i):
        if self.dialog_mode() == "manual":
            return f"Move spot {i + 1}"
        name = self.skill_name(i)
        return f"Move {i + 1}" + (f" ({name})" if name else "")

    @staticmethod
    def _readable(name):
        return sum(c.isalpha() for c in name or "") >= 4

    def skill_name(self, i):
        """Move i's name without its level and percent, which change as the skill levels up. A saved
        name that was misread (e.g. '4490') is read again from the move's saved picture."""
        name = skill_memory.base_name(self.move_names()[i])
        if self._readable(name):
            return name
        path = self.dialog_template_path(f"move_{i + 1}")
        if not os.path.exists(path):
            return name
        cache = self.__dict__.setdefault("_picture_names", {})
        stamp = (path, os.path.getmtime(path))
        if stamp not in cache:
            img = cv2.imread(path)
            read = skill_memory.base_name(self.restore_numeral(self._ocr_button(img), img[3:-3, 12:-12])) if img is not None else ""
            cache[stamp] = read if self._readable(read) else ""
        return cache[stamp] or name

    THIRD_X = (0.68, 0.90)
    THIRD_Y = (0.0, 0.18)
    GOLD_SHARE = 0.05
    GOLD_HSV_LO, GOLD_HSV_HI = (10, 160, 170), (30, 255, 255)

    def gold_mode(self):
        return "manual" if self.app.settings.get("gold_mode") == "manual" else "auto"

    def gold_hotbar(self):
        hb = self.app.settings.get("gold_hotbar") or {}
        r = hb.get("region", [0, 0, 0, 0])
        return (r, max(1, int(hb.get("slots", 6)))) if r[2] > r[0] and r[3] > r[1] else (None, 0)

    CLOVER_ROW = 1.13

    def auto_find_gold_hotbar(self):
        from logic_smart import SmartMacroLogic
        try:
            import pywinctl
            win = pywinctl.getActiveWindow()
        except Exception:
            win = None
        if not win or not is_roblox_title(win.title):
            self.app.log("Auto-find: click into the Roblox window first.")
            return None
        reg = [win.left, win.top, win.left + win.width, win.top + win.height]
        img = self.utils.capture_screen_bgr(reg)
        slots = SmartMacroLogic.find_hotbar_slots(img) if img is not None else []
        filled = max((i for i, s in enumerate(slots, start=1) if s[4]), default=0)
        if not filled:
            self.app.log("Auto-find: couldn't see the hotbar - drag it with Set hotbar instead.")
            return None
        side = slots[0][3]
        bottom_img = slots[0][1] + side
        last = slots[filled - 1]
        cy = self._clover_row_y(img, slots)
        if cy is not None:
            top_img = (cy - self.THIRD_Y[1] / 2 * bottom_img) / (1 - self.THIRD_Y[1] / 2)
        else:
            top_img = bottom_img - side * self.CLOVER_ROW
        hb = self.app.settings.settings.setdefault("gold_hotbar", {})
        hb["region"] = [reg[0] + slots[0][0], reg[1] + int(round(top_img)), reg[0] + last[0] + last[2],
                        reg[1] + bottom_img]
        hb["slots"] = filled
        hb["spots"] = [self.corner_spot(reg[0] + x, reg[1] + y, w, s) for x, y, w, s, _ in slots[:filled]]
        self.app.settings.save()
        self.app.log(f"Auto-find: hotbar found, {filled} filled slot(s). Press Show to check the yellow boxes.")
        return filled

    @staticmethod
    def _clover_row_y(img, slots):
        side, top = slots[0][3], slots[0][1]
        y1, y2 = max(0, int(top - side * 0.3)), int(top + side * 0.25)
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        prof = np.zeros(max(0, y2 - y1))
        for x, _, w, _, filled in slots:
            if not filled:
                continue
            band = hsv[y1:y2, x + int(w * 0.55):x + int(w * 0.98)]
            prof += ((band[:, :, 0] >= 8) & (band[:, :, 0] <= 32) & (band[:, :, 1] >= 160)
                     & (band[:, :, 2] >= 170)).sum(axis=1)
        if not prof.size or prof.max() < 3:
            return None
        return float((prof * np.arange(y1, y2)).sum() / prof.sum())

    def move_slot(self, i):
        if self.dialog_mode() == "manual" and i < MANUAL_MOVES:
            return int(self.manual_moves()[i].get("slot") or i + 1)
        return int(self._nine("gold_move_slots", lambda k: k + 1)[i])

    CORNER_X = (0.71, 0.96)
    CORNER_Y = (-0.12, 0.15)

    @classmethod
    def corner_spot(cls, x, top, w, side):
        return [int(x + cls.CORNER_X[0] * w), int(top + cls.CORNER_Y[0] * side),
                int(x + cls.CORNER_X[1] * w), int(top + cls.CORNER_Y[1] * side)]

    def third_clover_rect(self, slot):
        r, n = self.gold_hotbar()
        if not r or not 1 <= slot <= n:
            return None
        spots = (self.app.settings.get("gold_hotbar") or {}).get("spots") or []
        if slot <= len(spots):
            return list(spots[slot - 1])
        sw, h = (r[2] - r[0]) / n, r[3] - r[1]
        x = r[0] + (slot - 1) * sw
        return [int(x + self.THIRD_X[0] * sw), int(r[1] + self.THIRD_Y[0] * h),
                int(x + self.THIRD_X[1] * sw), int(r[1] + self.THIRD_Y[1] * h)]

    def third_clover_share(self, slot):
        rect = self.third_clover_rect(slot)
        if not rect:
            return None
        img = self.utils.capture_screen_bgr(rect)
        if img is None or not img.size:
            return None
        return float((self.gold_mask(img) > 0).mean())

    GOLD_TOL = 8

    def _color_mask(self, img_bgr, rgb):
        c = np.array([int(v) for v in rgb[:3][::-1]])
        return cv2.inRange(img_bgr, np.clip(c - self.GOLD_TOL, 0, 255).astype(np.uint8),
                           np.clip(c + self.GOLD_TOL, 0, 255).astype(np.uint8))

    def gold_mask(self, img_bgr):
        own = self.app.settings.get("gold_color")
        if own:
            return self._color_mask(img_bgr, own)
        lo = (int(self.GOLD_HSV_LO[0]) + 3, int(self.GOLD_HSV_LO[1]) + 20, int(self.GOLD_HSV_LO[2]) + 20)
        hi = (int(self.GOLD_HSV_HI[0]) - 3, 255, 255)
        return cv2.inRange(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV), lo, hi)

    def slot_is_gold(self, slot):
        share = self.third_clover_share(slot)
        return share is not None and share >= self.GOLD_SHARE

    def move_is_gold(self, i):
        if self.gold_mode() == "auto":
            return self.slot_is_gold(self.move_slot(i))
        area = self.app.settings.get("regions", {}).get(f"gold_clover_{i + 1}", [0, 0, 0, 0])
        if not any(v != 0 for v in area):
            return False
        img = self.utils.capture_screen_bgr(area)
        if img is None or not img.size:
            return False
        if not self.app.settings.get("gold_color"):
            mask = self._color_mask(img, self.GOLD_CLOVER_COLOR)
        else:
            mask = self.gold_mask(img)
        return float((mask > 0).mean()) >= self.GOLD_SHARE

    def read_hotbar(self, img=None):
        """{move index: is its third clover gold} for the moves whose names can be read on the hotbar now,
        or None when no hotbar is on screen. Needs no saved positions, so a moved or resized window, or a
        hotbar found one slot off, can't make it look at the wrong skill."""
        if img is None:
            frame = self._client_frame()
            img = frame.image if frame is not None else None
        if img is None or not img.size:
            return None
        from logic_smart import SmartMacroLogic
        slots = [s for s in SmartMacroLogic.find_hotbar_slots(img) if s[4]]
        if len(slots) < 2:
            return None
        names = self.memory.names([])
        names.update({i: n for i, n in ((i, self.skill_name(i)) for i in range(MAX_MOVES)) if self._readable(n)})
        seen = {}
        for x, y, w, side, _ in slots:
            crop = img[max(0, y):y + side, x:x + w]
            text = self._ocr_button(crop)
            numeral = self.level_numeral(crop[side // 2:side - 4, 4:w - 4])    # "I" / "III" from the pixels
            if numeral:
                text = re.sub(r"\s+[Il1|]+$", "", text) + " " + numeral
            i = skill_memory.match_spell(text, names)
            if i is None:
                continue
            x1, y1, x2, y2 = self.corner_spot(x, y, w, side)
            corner = img[max(0, y1):y2, x1:x2]
            seen.setdefault(i, []).append(bool(corner.size) and
                                          float((self.gold_mask(corner) > 0).mean()) >= self.GOLD_SHARE)
        return {i: golds[0] for i, golds in seen.items() if len(golds) == 1}

    NOT_OFFERED_PASSES = 2

    def _note_not_offered(self, i):
        """The wisp stops listing a skill once it is maxed. Two full looks without it settle that."""
        missed = self.__dict__.setdefault("_not_offered", {})
        missed[i] = missed.get(i, 0) + 1
        if missed[i] < self.NOT_OFFERED_PASSES:
            self.app.log(f"-> {self.move_label(i)} isn't in the wisp's list - looking once more to be sure.")
            return
        self.__dict__.setdefault("_maxed_this_run", set()).add(i)
        self.app.log(f"The wisp no longer offers {self.move_label(i)}, so it is maxed - moving on to the next one.")

    def usable_moves(self):
        return MANUAL_MOVES if self.dialog_mode() == "manual" else MAX_MOVES

    def check_trained_status(self):
        flags = self.train_flags()
        trained = [not f for f in flags]
        limit = self.usable_moves()
        skipped = [i for i in range(limit, MAX_MOVES) if not trained[i]]
        if skipped and not getattr(self, "_warned_manual_limit", False):
            self.app.log(f"Manual dialogue only reaches Moves 1-{MANUAL_MOVES} (no scrolling) - skipping "
                         + ", ".join(f"Move {i + 1}" for i in skipped) + ". Use Image for those.")
            self._warned_manual_limit = True
        for i in skipped:
            trained[i] = True
        done = self.__dict__.setdefault("_maxed_this_run", set())
        automatic = self.gold_mode() == "auto"
        hotbar = self.read_hotbar() if automatic and any(not trained[i] and i not in done
                                                        for i in range(MAX_MOVES)) else None
        for i in range(MAX_MOVES):
            if trained[i]:
                continue
            if i not in done:
                if not automatic:
                    gold = self.move_is_gold(i)
                elif hotbar is None:
                    gold = False                    # no hotbar on screen: nothing to judge by
                elif hotbar:
                    gold = hotbar.get(i, False)
                else:
                    gold = self.move_is_gold(i)     # a hotbar with no readable names: the saved spots
                if gold:
                    done.add(i)
                    self.app.log(f"{self.move_label(i)} has all 3 gold clovers - it's done, moving on.")
            if i in done:
                trained[i] = True
        if done or hotbar:
            names = self.memory.names(self.move_names())
            self.memory.set_maxed(names.get(i, "") for i in done)
        return trained

    def go_to_wisp(self):
        route, name = self.load_route(), self.active_route()
        if not route:
            for b in self._builtins():
                route = self.load_route(b)
                if route:
                    self.app.log(f"Route '{name}' has no recording - using the built-in '{b}' instead.")
                    name = b
                    break
        if not route:
            self.app.log(f"No recorded route to the wisp - using the old D/S/W walk. (Record one with {self.rec_key()}.)")
            self.perform_approach_movement()
            return
        seg = route["segments"][0] if route["segments"] else route["return"]
        self.align_home()
        self.handle_ok_popup()
        self.app.log(f"Walking to the wisp (route '{name}')...")
        self.play_segment(seg, label="wisp")
        self._wait_still()

    def perform_approach_movement(self):
        for key, secs in (("d", 2.0), ("s", 2.0), ("w", 3.0)):
            if not self.running:
                return
            self.app.log(f"Approaching NPC area (Holding {key.upper()})...")
            self.hold_key(key, secs)

    def find_dialog(self, img):
        return self.find_dialog_at(img, getattr(self, "_ui_scale", None))

    UI_REF = (1919, 1040)

    @classmethod
    def find_dialog_at(cls, img, ui=None):
        H, W = img.shape[:2]
        y0 = int(H * 0.55)
        g = cv2.cvtColor(img[y0:], cv2.COLOR_BGR2GRAY)
        bgr = img[y0:].astype(np.int16)
        hovered = (bgr[..., 1] > bgr[..., 2] + 25) & (bgr[..., 1] > bgr[..., 0] + 15)
        dark = ((g < 75) | hovered).astype(np.uint8) * 255
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        n, _, st, _ = cv2.connectedComponentsWithStats(dark)
        found = cls._dialog_by_size(y0, n, st, W, H)
        tries = [(min(W, H * 16 / 9), H)] if W > H * 16 / 9 else []
        if ui:
            tries.append((cls.UI_REF[0] * ui, cls.UI_REF[1] * ui))
        for sw, sh in tries:
            if found[1]:
                break
            again = cls._dialog_by_size(y0, n, st, sw, sh)
            if again[1]:
                found = again
        return found

    @staticmethod
    def _dialog_by_size(y0, n, st, W, Hs):
        panel = None
        for i in range(1, n):
            x, y, w, h, a = st[i]
            if w > W * 0.2 and h > Hs * 0.12 and a > w * h * 0.5:
                panel = (x, y + y0, w, h)
        def column_fallback():
            cands = [(int(x), int(y) + y0, int(w), int(h)) for x, y, w, h, a in st[1:]
                     if W * 0.06 < w < W * 0.16 and Hs * 0.02 < h < Hs * 0.07 and a > w * h * 0.35]
            best = []
            for c in cands:
                col = sorted((o for o in cands if abs(o[0] - c[0]) <= 6 and abs(o[2] - c[2]) <= c[2] * 0.1),
                             key=lambda o: o[1])
                if len(col) >= 2 and len(col) > len(best):
                    best = col
            if not best:
                return None
            bx = min(b[0] for b in best)
            top, bottom = min(b[1] for b in best), max(b[1] + b[3] for b in best)
            return (max(0, bx - 12), top, 1, bottom - top)

        def buttons_next_to(panel):
            px, py, pw, ph = panel
            parts = []
            for i in range(1, n):
                x, y, w, h, a = st[i]
                y += y0
                if px + pw < x < px + pw + W * 0.16 and Hs * 0.02 < h < Hs * 0.07 and w > 6 and a > w * h * 0.35:
                    parts.append([x, y, x + w, y + h])
            parts.sort()
            merged = []
            for p_ in parts:
                for m in merged:
                    same_row = abs(m[1] - p_[1]) <= 6 and abs(m[3] - p_[3]) <= 6
                    if same_row and p_[0] - m[2] <= 14:
                        m[0], m[1] = min(m[0], p_[0]), min(m[1], p_[1])
                        m[2], m[3] = max(m[2], p_[2]), max(m[3], p_[3])
                        break
                else:
                    merged.append(list(p_))
            buttons = [(x1, y1, x2 - x1, y2 - y1) for x1, y1, x2, y2 in merged
                       if px + pw < x1 < px + pw + W * 0.08 and W * 0.06 < x2 - x1 < W * 0.16]
            return sorted(buttons, key=lambda b: b[1])

        buttons = buttons_next_to(panel) if panel else []
        if not buttons:
            alt = column_fallback()
            if alt:
                panel, buttons = alt, buttons_next_to(alt)
        if not buttons and not panel:
            return None, []
        return panel, buttons

    def read_dialog(self, with_text=False):
        win = self.get_roblox_window_region()
        img = self._screen()
        panel, buttons = self.find_dialog(img)
        centers = [(win[0] + x + w // 2, win[1] + y + h // 2) for x, y, w, h in buttons]
        if not with_text:
            return panel is not None, centers
        sig = None
        if panel:
            x, y, w, h = panel
            crop = img[max(0, y + int(h * .05)):y + int(h * .45), max(0, x + int(w * .03)):x + int(w * .97)]
            if crop.size == 0:
                sig = np.zeros((24, 120), bool)
            else:
                top = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                text = cv2.dilate((top > 110).astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
                sig = cv2.resize(text, (120, 24), interpolation=cv2.INTER_AREA) > 64
        return panel is not None, centers, sig

    def roblox_client_region(self):
        now = time.time()
        cache = getattr(self, "_client_cache", None)
        if cache and now - cache[0] < 1.0:
            return list(cache[1])
        region = None
        try:
            from utils import roblox_client
            _, r = roblox_client()
            if r and r[2] - r[0] > 50 and r[3] - r[1] > 50:
                region = [int(v) for v in r]
        except Exception:
            pass
        region = region or list(self.get_roblox_window_region())
        self._client_cache = (now, region)
        return list(region)

    def _hud_shot(self):
        return self.utils.capture_screen_bgr(self.roblox_client_region())

    BAR_THICK = {"health": 28, "mana": 23}

    def ui_scale(self):
        u = getattr(self, "_ui_scale", None)
        return min(4.0, max(0.3, u)) if u else 1.0

    def _bar(self, img, kind):
        from hud import find_bar
        b = find_bar(img, kind)
        if b:
            self._ui_scale = (b[3] - b[1]) / self.BAR_THICK[kind]
        return b

    def hud_shown(self, img=None):
        img = self._hud_shot() if img is None else img
        return self._bar(img, "health") is not None or self._bar(img, "mana") is not None

    def mana_bar_shown(self, img=None):
        return self._bar(self._hud_shot() if img is None else img, "mana") is not None

    TOP_BAR_PX = 64

    def clover_area(self):
        l, t, r, b = self.roblox_client_region()
        try:
            import ctypes
            scale = ctypes.windll.user32.GetDpiForSystem() / 96.0
        except Exception:
            scale = 1.0
        scale = max(1.0, scale, self.ui_scale())
        line = t + int(self.TOP_BAR_PX * scale)
        region = (self.app.settings.get("regions", {}) or {}).get("score", [0, 0, 0, 0])
        if region and any(region):
            x1, y1, x2, y2 = region
            return [x1, max(y1, line) if line < y2 else y1, x2, y2]
        return [l, min(b - 1, line), r, b]

    def nevermind_button(self, buttons=None):
        buttons = self.dialog_buttons() if buttons is None else buttons
        return next((b for b in buttons if "never" in (b[2] or "").lower()), None)

    def set_clover_region_auto(self):
        self.app.settings.settings.setdefault("regions", {})["score"] = [0, 0, 0, 0]

    def toggle_chat(self, why):
        pos = self.app.settings.get("regions", {}).get("chat_button", [0, 0])
        if not self.app.settings.get("hide_chat_in_minigame") or not any(pos):
            return
        if why == "hide":
            self._chat_hidden = True
        elif not getattr(self, "_chat_hidden", False):
            return
        else:
            self._chat_hidden = False
        with RobloxInputDriver._lock:
            self.human_click(*pos, duration=0.12)
            self._park_mouse()
            time.sleep(0.6)
        self.app.log("Chat hidden for the minigame." if why == "hide" else "Chat shown again.")

    # ---- minigame detection (minigame_detector; see library_round for the round loop) ----
    def _client_frame(self):
        """One fresh client-area frame (capture.Frame) of the Roblox window, or None."""
        from utils import roblox_client
        import capture
        hwnd, rect = roblox_client()
        if not rect:
            return None
        try:
            return capture.CAPTURE.grab_client(hwnd, rect)
        except Exception:
            return None

    def minigame_now(self, frame=None, with_results=True):
        """Single-frame check used before walking: 'active', 'results', 'uncertain', 'none' or 'invalid'.
        (The round loop itself confirms over several frames.)"""
        frame = frame or self._client_frame()
        if frame is None:
            return "invalid", None
        results = lr.match_results(self, frame.image) if with_results else {}
        res = md.detect(frame.image, results_hint=bool(results))
        return res.state, res

    def letterbox_shown(self, img=None):
        """Kept for old callers: black minigame bars (top + bottom), robust to the Close button."""
        if img is None:
            f = self._client_frame()
            img = f.image if f is not None else None
        if img is None or not img.size or not md.validate_frame(img)[0]:
            return False
        return bool(md.measure_letterbox(img)["present"])

    def in_minigame(self):
        state, res = self.minigame_now(with_results=False)
        return state == md.STATE_ACTIVE

    def hotbar_back(self):
        r, _ = self.gold_hotbar()
        if not r:
            state, _ = self.minigame_now(with_results=False)
            return state == md.STATE_NONE
        img = self.utils.capture_screen_bgr(r)
        if img is None or not img.size:
            return False
        return float((md.channel_max(img) > 40).mean()) >= 0.25

    def top_ui_line(self, client_h):
        """Client-pixel y below Roblox's top bar (used when there are no black bars)."""
        try:
            import ctypes
            scale = ctypes.windll.user32.GetDpiForSystem() / 96.0
        except Exception:
            scale = 1.0
        scale = max(1.0, scale, self.ui_scale())
        return min(client_h // 3, int(self.TOP_BAR_PX * scale))

    def clover_region_client(self, client_rect):
        """The manual Clover Region (screen coordinates in settings) as client pixels, or None."""
        region = (self.app.settings.get("regions", {}) or {}).get("score", [0, 0, 0, 0])
        if not region or not any(region):
            return None
        l, t = client_rect[0], client_rect[1]
        x1, y1, x2, y2 = region
        return (x1 - l, y1 - t, x2 - l, y2 - t)

    def after_minigame(self):
        if not self.running or not self.wait_for_roblox_focus():
            return
        from utils import scan_key, press_key
        with RobloxInputDriver._lock:
            scan_key(0x1D, True)
            time.sleep(0.05)
            press_key("1", True)
            time.sleep(0.05)
            press_key("1", False)
            time.sleep(0.05)
            scan_key(0x1D, False)
        self.app.log("Pressed Ctrl+1 (minigame done).")
        time.sleep(1.0)

    # ---- Clover Training / Study Again variants ----
    VARIANT_KEYS = {"clover_training": "training", "study_again": "study_again"}

    def variant_kind(self, key):
        """'training' / 'study_again' for the old single keys, the kind of a variant id, else None."""
        if key in self.VARIANT_KEYS:
            return self.VARIANT_KEYS[key]
        v = tv.get(self.app.settings, key)
        return v.get("kind") or next((k for k in tv.KINDS if key.startswith(k)), None) if v else None

    def enabled_variants(self, kind):
        return tv.enabled(self.app.settings, kind)

    def find_variant(self, kind, frame=None, origin=None, threshold=0.8, quiet=False):
        """Search every *enabled* variant of ``kind`` on one frame. Returns (variant, (x, y) screen) or
        None. Disabled variants are never searched."""
        items = self.enabled_variants(kind)
        if not items:
            if not quiet:
                self._variant_note(kind, f"every {tv.KIND_LABELS[kind]} option is turned off")
            return None
        if frame is None:
            reg = self.get_roblox_window_region()
            frame, origin = self.utils.capture_screen_bgr(reg), (reg[0], reg[1])
        hits, report = tv.match(frame, items, threshold)
        self.last_variant_report = (kind, report)
        if not hits and kind == "training":
            # each wisp words its buttons differently, so a saved picture only fits one of them
            hit = self._training_by_text(items, frame, origin or (0, 0))
            if hit:
                return hit
        if not hits:
            if not quiet:
                self._variant_note(kind, "searched " + tv.describe_report(report))
            return None
        h = hits[0]
        ox, oy = origin or (0, 0)
        return h["variant"], (ox + h["center"][0], oy + h["center"][1])

    def _training_by_text(self, items, frame, origin):
        """Read the open menu's buttons and pick an *enabled* Clover Training option by its words."""
        panel, boxes = self.find_dialog(frame)
        if not panel or not boxes:
            return None
        texts = self._read_button_texts(origin, boxes, frame.shape[0], frame)
        centers = [(origin[0] + x + w // 2, origin[1] + y + h // 2, t) for (x, y, w, h), t in zip(boxes, texts)]
        hit = tv.ocr_pick(centers, items)
        if not hit:
            return None
        v, x, y, _ = hit
        return v, (x, y)

    @property
    def memory(self):
        if getattr(self, "_memory", None) is None:
            self._memory = skill_memory.Memory()
        return self._memory

    def _lines(self, img, box):
        """Text read in ``box`` (fractions of the picture), top to bottom."""
        h, w = img.shape[:2]
        crop = img[int(h * box[1]):int(h * box[3]), int(w * box[0]):int(w * box[2])]
        self.utils._init_ocr()
        reader = getattr(self.utils, "ocr_reader", None)
        if not reader or not crop.size:
            return []
        try:
            res, _ = reader(cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))
        except Exception:
            return []
        return [t for _, t, c in self.reading_order(res) if float(c) > 0.4]

    def spell_on_screen(self, img):
        """Move index of the spell named on the minigame's score panel or the results popup, or None."""
        if img is None:
            return None
        names = self.memory.names(self.move_names())
        for box in ((0.28, 0.0, 0.72, 0.22), (0.28, 0.28, 0.72, 0.72)):
            for text in self._lines(img, box):
                i = skill_memory.match_spell(text, names)
                if i is not None:
                    return i
        return None

    def menu_cost(self, img=None):
        """The price the open dialogue quotes ("it'll cost 250 gold"), or None."""
        img = self._screen() if img is None else img
        text = " ".join(self._lines(img, (0.28, 0.70, 0.72, 1.0)))      # the dialogue's text box
        m = re.search(r"cost\D{0,3}(\d[\d,. ]*?)\s*go", text, re.I)
        return int(re.sub(r"\D", "", m.group(1))) if m else None

    def close_menu(self):
        """Press the dialogue's Nevermind (scrolling down to it)."""
        for _ in range(MAX_MOVES + 3):
            if not self.running:
                return False
            never = self.nevermind_button()
            if never:
                self.human_click(never[0], never[1], duration=0.15)
                time.sleep(1.5)
                return True
            self._scroll_list(self.dialog_buttons() or self._list_anchor(), -3)
            time.sleep(0.6)
        return False

    def beside_the_wisp(self):
        """Not at the route's start spot, but the "E Interact" prompt is showing."""
        if self.dialog_mode() == "manual" or not self.has_home():
            return False
        img = self._screen()
        if self.measure_offset(cv2.imread(self._home_path()), img)[0] >= self.SNAP_MIN_SCORE:
            return False
        return any("interact" in t.lower() for t in self._lines(img, (0.2, 0.15, 0.8, 0.75)))

    def menu_on_screen(self):
        """(a dialogue is open, how many buttons it has). An open dialogue hides the mana bar."""
        if self.mana_bar_shown():
            return False, 0
        panel, boxes = self.find_dialog(self._screen())
        return panel is not None, len(boxes)

    def _variant_note(self, kind, text):
        key = f"_variant_note_{kind}"
        if time.time() - getattr(self, key, 0) > 5:
            setattr(self, key, time.time())
            self.app.log(f"   {tv.KIND_LABELS[kind]} not found on screen ({text}).")

    def variant_cost(self, v):
        try:
            return max(0, int((v or {}).get("cost", self.GOLD_PER_TRAINING)))
        except (TypeError, ValueError):
            return self.GOLD_PER_TRAINING

    def dialog_mode(self):
        mode = self.app.settings.get("dialog_mode", "image")
        return mode if mode in DIALOG_MODES else "image"

    @staticmethod
    def dialog_template_path(key):
        return os.path.join(DIALOG_TEMPLATE_DIR, f"{key}.png")

    def resolved_dialog_template_path(self, key):
        manual = self.dialog_template_path(key)
        if os.path.isfile(manual):
            return manual
        return os.path.join(DEFAULT_DIALOG_TEMPLATE_DIR, f"{key}.png")

    def dialog_template_status(self, key):
        if os.path.isfile(self.dialog_template_path(key)):
            return "captured (override)"
        return "precalibrated" if self.has_dialog_template(key) else "not set"

    def has_dialog_template(self, key):
        kind = self.VARIANT_KEYS.get(key)
        if kind:   # any *enabled* variant with a picture
            return any(tv.has_template(v) for v in self.enabled_variants(kind))
        v = tv.get(self.app.settings, key)
        if v is not None:
            return tv.has_template(v)
        return os.path.isfile(self.resolved_dialog_template_path(key))

    def capture_dialog_button(self, key, region):
        img = self.utils.capture_screen_bgr(region)
        if img is None or img.size == 0 or min(img.shape[:2]) < 8:
            return False
        v = tv.get(self.app.settings, key)
        if v is None and key in self.VARIANT_KEYS:      # old key = variant I (same file as before)
            v = tv.get(self.app.settings, f"{self.VARIANT_KEYS[key]}_1")
        if v is not None:
            ok = tv.save_template(v, img)
            self.app.settings.save()
            if ok and not v.get("enabled"):
                self.app.log(f"{v['name']} is captured but still turned OFF - tick its box so the macro uses it.")
            return ok
        os.makedirs(DIALOG_TEMPLATE_DIR, exist_ok=True)
        return cv2.imwrite(self.dialog_template_path(key), img)

    def find_dialog_button(self, key, threshold=0.8):
        kind = self.VARIANT_KEYS.get(key)
        if kind:
            hit = self.find_variant(kind, threshold=threshold, quiet=True)
            return hit[1] if hit else None
        if not self.has_dialog_template(key):
            return None
        if not key.startswith("move_"):
            return self.utils.image_search(self.resolved_dialog_template_path(key), self.get_roblox_window_region(), threshold)
        reg = self.get_roblox_window_region()
        frame = self.utils.capture_screen_bgr(reg)
        tpl = cv2.imread(self.dialog_template_path(key))
        if frame is None or tpl is None or tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
            return None
        _, val, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(frame, tpl, cv2.TM_CCOEFF_NORMED))
        if val < threshold:
            return None
        th, tw = tpl.shape[:2]
        for k in range(1, MAX_MOVES + 1):
            other = f"move_{k}"
            if other == key or not self.has_dialog_template(other):
                continue
            o = cv2.imread(self.dialog_template_path(other))
            if o is None:
                continue
            pad = 8
            x1, y1 = max(0, x - pad), max(0, y - pad)
            crop = frame[y1:y + th + pad, x1:x + tw + pad]
            if o.shape[0] > crop.shape[0] or o.shape[1] > crop.shape[1]:
                continue
            if float(cv2.matchTemplate(crop, o, cv2.TM_CCOEFF_NORMED).max()) > val + 0.01:
                return None
        return reg[0] + x + tw // 2, reg[1] + y + th // 2

    def manual_point(self, key):
        pt = self.app.settings.get("positions", {}).get(key, [0, 0])
        return tuple(pt) if pt and any(pt) else None

    def _skip_typing(self, seconds):
        end = time.time() + seconds
        while self.running and time.time() < end:
            time.sleep(0.05)

    def after_training_wait(self):
        try:
            return max(0.0, float(self.app.settings.get("after_training_wait", 5)))
        except (TypeError, ValueError):
            return 5.0

    def run_dialogue_fixed(self, move_idx):
        mode = self.dialog_mode()
        wait = float(self.app.settings.get("dialog_wait", 5))
        steps = [("clover_training", "Clover Training"), (f"move_{move_idx + 1}", self.move_label(move_idx))]
        self._park_mouse()
        for n, (key, label) in enumerate(steps, start=1):
            if n == 2 and mode == "image":
                time.sleep(self.after_training_wait())
                return self.pick_move_button(move_idx)
            if mode == "manual":
                pt = self.manual_point(key)
                if not pt:
                    self.app.log(f"-> No click spot set for {label}. Set it in Settings > Wisp dialogue.")
                    return False
                if key == "clover_training":
                    first = next(iter(self.enabled_variants("training")), None)
                    if first is None:
                        self.app.log("-> Every Clover Training option is turned off (Setup > Wisp dialogue).")
                        return False
                    self._pending_cost = self.variant_cost(first)
                self._skip_typing(wait)
            elif key == "clover_training":
                if not self.enabled_variants("training"):
                    self.app.log("-> Every Clover Training option is turned off - turn one on in Setup > Wisp dialogue.")
                    return False
                if not self.has_dialog_template(key):
                    self.app.log("-> No picture of an enabled Clover Training option. Capture it in Setup > Wisp dialogue.")
                    return False
                hit, deadline = None, time.time() + 15
                while self.running and time.time() < deadline and not hit:
                    hit = self.find_variant("training")
                    if not hit:
                        self._skip_typing(0.3)
                if not hit:
                    self.app.log("-> Couldn't find an enabled Clover Training option on screen ("
                                 + tv.describe_report(getattr(self, "last_variant_report", ("", []))[1]) + ").")
                    return False
                time.sleep(0.3)
                again = self.find_variant("training", quiet=True)
                if again and again[0]["id"] == hit[0]["id"]:
                    hit = again
                variant, pt = hit
                label = variant["name"]
                self._pending_cost = self.variant_cost(variant)
            else:
                if not self.has_dialog_template(key):
                    self.app.log(f"-> No snapshot of the {label} button. Capture it in Settings > Wisp dialogue.")
                    return False
                pt, deadline = None, time.time() + 15
                while self.running and time.time() < deadline and not pt:
                    pt = self.find_dialog_button(key)
                    if not pt:
                        self._skip_typing(0.3)
                if not pt:
                    self.app.log(f"-> Couldn't find the {label} button on screen.")
                    return False
                time.sleep(0.3)
                pt = self.find_dialog_button(key) or pt
            if not self.running:
                return False
            self.app.log(f"[{n}/2] Clicking {label} ({mode})")
            self.human_click(*pt, duration=0.15)
            self._park_mouse()
        return True

    TRAINING_WORDS = ("clover", "training", "research")
    NEVER_WORDS = ("class", "reset", "opportunit")

    @staticmethod
    def _has_word(text, words):
        import difflib, re
        t = text.lower()
        if any(w in t for w in words):
            return True
        tokens = re.findall(r"[a-z]{4,}", t)
        return any((tok[0] == w[0] or w in LibraryLogic.NEVER_WORDS)
                   and difflib.SequenceMatcher(None, tok, w).ratio() >= 0.8 for tok in tokens for w in words)

    def find_training_button(self):
        """OCR fallback for the first menu. Only *enabled* Clover Training variants are considered, by
        their words (Clover Training I: 'research' / 'clover training' but not 'T2' / 'harder')."""
        items = self.enabled_variants("training")
        if not items:
            self._variant_note("training", "every Clover Training option is turned off")
            return None
        btns = self.dialog_buttons()
        hit = tv.ocr_pick([(x, y, t or "") for x, y, t in btns], items)
        if hit:
            v, x, y, t = hit
            self.last_training_variant = v
            return (x, y), f"{v['name']}: '{(t or '').strip()[:40]}'"
        for v in items:
            words = tuple(v.get("ocr_words") or ()) or self.TRAINING_WORDS
            pt = self._find_words_right_of_panel(words, tuple(v.get("ocr_never") or ()) + self.NEVER_WORDS)
            if pt:
                self.last_training_variant = v
                return pt, f"the '{v['name']}' text"
        if not getattr(self, "_warned_training", 0) or time.time() - self._warned_training > 5:
            self.app.log(f"   First menu: none of {', '.join(v['name'] for v in items)} found yet "
                         f"({len(btns)} button(s): {' | '.join((t or '?')[:25] for _, _, t in btns)}) - waiting")
            self._warned_training = time.time()
        return None

    def _find_words_right_of_panel(self, words, never=()):
        win = self.get_roblox_window_region()
        img = self._screen()
        panel, _ = self.find_dialog(img)
        if not panel:
            return None
        px, py, pw, ph = panel
        W = img.shape[1]
        area = [win[0] + px + pw, win[1] + max(0, py - int(ph * 0.3)),
                win[0] + min(W, px + pw + int(W * 0.18)), win[1] + py + ph]
        lines = self.utils.get_text_from_region(area)
        lines.sort(key=lambda r: min(p[1] for p in r[0]))
        for i, (box, text, conf) in enumerate(lines):
            t = text.lower()
            nxt = lines[i + 1][1].lower() if i + 1 < len(lines) else ""
            if self._has_word(t, words) and not (self._has_word(t, never) or self._has_word(nxt, never)):
                cx = sum(p[0] for p in box) / len(box)
                cy = sum(p[1] for p in box) / len(box)
                return int(area[0] + cx), int(area[1] + cy)
        return None

    @staticmethod
    def reading_order(res):
        boxes = []
        for r in res or []:
            ys = [p[1] for p in r[0]]
            boxes.append(((min(ys) + max(ys)) / 2, max(1.0, max(ys) - min(ys)), min(p[0] for p in r[0]), r))
        boxes.sort(key=lambda b: b[0])
        lines = []
        for b in boxes:
            if lines and abs(b[0] - lines[-1][0]) <= 0.5 * max(b[1], lines[-1][1]):
                lines[-1][2].append(b)
            else:
                lines.append([b[0], b[1], [b]])
        return [b[3] for line in lines for b in sorted(line[2], key=lambda b: b[2])]

    def _ocr_button(self, crop):
        if crop is None or not crop.size:
            return ""
        self.utils._init_ocr()
        reader = getattr(self.utils, "ocr_reader", None)
        if not reader:
            return ""
        best = ""
        for up in (2, 4):
            big = cv2.resize(crop, None, fx=up, fy=up, interpolation=cv2.INTER_LANCZOS4)
            big = cv2.copyMakeBorder(big, 40, 40, 40, 40, cv2.BORDER_REPLICATE)
            try:
                res, _ = reader(big)
            except Exception:
                res = None
            text = " ".join(t for _, t, c in self.reading_order(res) if float(c) > 0.3).strip()
            if len(self._norm_name(text)) > len(self._norm_name(best)):
                best = text
        return best

    def _read_button_texts(self, win, boxes, img_h=None, img=None):
        m = 10
        x1 = max(0, min(b[0] for b in boxes) - m); y1 = max(0, min(b[1] for b in boxes) - m)
        x2 = max(b[0] + b[2] for b in boxes) + m; y2 = max(b[1] + b[3] for b in boxes) + m
        if img_h:
            y2 = min(y2, img_h)
        found = self.utils.get_text_from_region([win[0] + x1, win[1] + y1, win[0] + x2, win[1] + y2], upscale=3)
        texts = []
        for x, y, w, h in boxes:
            cy = y + h / 2 - y1
            lines = sorted((min(p[1] for p in bb), t) for bb, t, c in found
                           if abs((bb[0][1] + bb[2][1]) / 2 - cy) < h * 0.6)
            texts.append(" ".join(t for _, t in lines))
        if img is not None:
            for i, (x, y, w, h) in enumerate(boxes):
                k = self._norm_name(texts[i])
                if not k or sum(1 for t in texts if self._norm_name(t) == k) > 1:
                    again = self._ocr_button(img[max(0, y):y + h, max(0, x):x + w])
                    if self._norm_name(again):
                        texts[i] = again
            for i, (x, y, w, h) in enumerate(boxes):
                inner = img[max(0, y) + 3:y + h - 3, max(0, x) + 12:x + w - 12]
                texts[i] = self.restore_numeral(self.fix_numeral(texts[i], inner), inner)
        return texts

    @staticmethod
    def shape_numeral(crop):
        if crop is None or not crop.size or crop.shape[0] < 6 or crop.shape[1] < 10:
            return ""
        b, g, r = (crop[..., i].astype(int) for i in range(3))
        dark = (cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) < 70).astype(np.uint8)
        m = ((r > 140) & (g > 110) & (r - b > 60) & (cv2.dilate(dark, np.ones((5, 5), np.uint8)) > 0)).astype(np.uint8)
        rows = m.sum(1) > 0
        bands, start = [], None
        for yy, on in enumerate(list(rows) + [False]):
            if on and start is None:
                start = yy
            elif not on and start is not None:
                bands.append((start, yy)); start = None
        if not bands:
            return ""
        y1, y2 = max(bands, key=lambda bd: int(m[bd[0]:bd[1]].sum()))
        m[:y1] = 0
        m[y2:] = 0
        xs = np.where(m.sum(0) > 0)[0]
        if len(xs) < 2:
            return ""
        runs, start = [], xs[0]
        for a, c in zip(xs, xs[1:]):
            if c != a + 1:
                runs.append((start, a)); start = c
        runs.append((start, xs[-1]))
        gaps = [runs[i + 1][0] - runs[i][1] for i in range(len(runs) - 1)]
        if not gaps:
            return ""
        word_gap = max(3, max(gaps) * 0.6)
        last = len(runs) - 1
        while last > 0 and gaps[last - 1] < word_gap:
            last -= 1
        out = ""
        for x1, x2 in runs[last:]:
            gl = m[:, x1:x2 + 1]
            ys = np.where(gl.sum(1) > 0)[0]
            hh, w = ys[-1] - ys[0] + 1, x2 - x1 + 1
            if w <= hh * 0.45:
                out += "I"
                continue
            mid = gl[ys[0] + hh // 3: ys[0] + 2 * hh // 3].sum(0) > 0
            bars = int(np.sum(np.diff(np.concatenate([[0], mid.astype(int)])) == 1))
            bc = np.where(gl[ys[-1] - max(1, hh // 5):ys[-1] + 1].sum(0) > 0)[0]
            if len(bc) and bc[-1] - bc[0] < w * 0.5 and bars <= 2 and w < hh * 1.2:
                out += "V"
            else:
                out += "I" * max(1, bars)
        import re
        return out if re.fullmatch(r"I{1,3}|IV|VI{0,3}|IX|X", out) else ""

    @staticmethod
    def level_numeral(crop):
        """The "I" / "II" / "III" standing before "(Lv ...)" on a move button, read from the pixels:
        the text reader drops a lone "I" altogether. "" if there is none."""
        if crop is None or not crop.size or crop.shape[0] < 6 or crop.shape[1] < 10:
            return ""
        gray = cv2.cvtColor(cv2.resize(crop, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC), cv2.COLOR_BGR2GRAY)
        bg, hi = np.median(gray), np.percentile(gray, 99.5)
        if hi - bg < 40:
            return ""
        m = gray > bg + 0.45 * (hi - bg)
        spans = lambda on: [(a, b) for a, b in zip(np.flatnonzero(np.diff(np.r_[0, on.astype(int)]) == 1),
                                                   np.flatnonzero(np.diff(np.r_[on.astype(int), 0]) == -1) + 1)]
        lines = [(a, b) for a, b in spans(m.any(1)) if b - a >= 20]
        if not lines:
            return ""
        m = m[lines[0][0]:lines[0][1]]
        glyphs = []                                    # (x1, x2, top, bottom)
        for x1, x2 in spans(m.any(0)):
            ys = np.flatnonzero(m[:, x1:x2].any(1))
            glyphs.append((x1, x2, ys[0], ys[-1] + 1))
        if len(glyphs) < 4:
            return ""
        base = float(np.median([g[3] for g in glyphs]))
        cap = base - float(np.percentile([g[2] for g in glyphs], 10))
        words = [[glyphs[0]]]
        for g in glyphs[1:]:
            if g[0] - words[-1][-1][1] >= 0.27 * cap:
                words.append([g])
            else:
                words[-1].append(g)
        for word in words[1:]:
            if word[0][3] > base + 0.1 * cap:          # "(" hangs below the line: the level starts here
                break
            if len(word) <= 3 and all(x2 - x1 <= 0.45 * cap and bottom - top >= 0.8 * cap
                                      for x1, x2, top, bottom in word):
                return "I" * len(word)
        return ""

    def restore_numeral(self, text, crop):
        """Put the numeral seen in the pixels into "Name (Lv ...)": the reader drops "I" and has read
        "III" as "II", which would buy the wrong skill."""
        level = re.search(r"\s*[\(\[]|\s+lv(?![a-z])", text or "", flags=re.I)
        numeral = self.level_numeral(crop) if level else ""
        if not numeral:
            return text
        name = re.sub(r"(\s+[Il1|IVX]+|(?<=[a-z])I[Il1|]*)$", "", text[:level.start()])
        return f"{name} {numeral}{text[level.start():]}" if name else text

    def fix_numeral(self, text, crop):
        if not self._numeral(text):
            return text
        shape = self.shape_numeral(crop)
        if not shape:
            return text
        return " ".join(text.split()[:-1] + [shape])

    def dialog_buttons(self):
        win = self.get_roblox_window_region()
        img = self._screen()
        panel, boxes = self.find_dialog(img)
        if not boxes:
            return []
        texts = self._read_button_texts(win, boxes, img.shape[0], img)
        return [(win[0] + x + w // 2, win[1] + y + h // 2, t) for (x, y, w, h), t in zip(boxes, texts)]

    @staticmethod
    def _same_name(a, b):
        import difflib, re
        a, b = skill_memory.base_name(a) or a, skill_memory.base_name(b) or b
        an = "".join(ch for ch in a.lower() if ch.isalnum())
        bn = "".join(ch for ch in b.lower() if ch.isalnum())
        if not an or not bn:
            return False
        if an == bn:
            return True
        if not LibraryLogic._same_numeral(a, b):
            return False
        if " " in a.strip():
            aw = [w for w in re.findall(r"[a-z0-9]+", a.lower()) if len(w) >= 3 and not re.fullmatch(r"[ivxl1]{1,5}", w)]
            bw = [w for w in re.findall(r"[a-z0-9]+", b.lower()) if len(w) >= 3 and not re.fullmatch(r"[ivxl1]{1,5}", w)]
            near = lambda w, ws: any(difflib.SequenceMatcher(None, w, x).ratio() >= 0.75 for x in ws)
            if aw and bw and all(near(w, bw) for w in aw) and all(near(w, aw) for w in bw):
                return True
            return abs(len(an) - len(bn)) <= 2 and difflib.SequenceMatcher(None, an, bn).ratio() >= 0.9
        if an in bn or bn in an or difflib.SequenceMatcher(None, an, bn).ratio() >= 0.8:
            return True
        if len(an) >= 3:
            return any(difflib.SequenceMatcher(None, an, w).ratio() >= 0.75
                       for w in re.findall(r"[a-z0-9]+", b.lower()) if len(w) >= 3)
        return False

    @staticmethod
    def _numeral(t):
        import re
        words = re.findall(r"[a-z0-9|]+", (t or "").lower())
        if len(words) >= 2:
            w = words[-1].translate(str.maketrans("l1|", "iii"))
            if re.fullmatch(r"[ivx]{1,5}|[0-9]{1,2}", w):
                return w
        return ""

    @staticmethod
    def _same_numeral(a, b):
        na, nb = LibraryLogic._numeral(a), LibraryLogic._numeral(b)
        if na == nb:
            return True
        if na and not nb:
            tail = "".join(ch for ch in b.lower() if ch.isalnum()).translate(str.maketrans("l1", "ii"))
            return tail.endswith(na) and not tail[:-len(na)][-1:] in ("i", "v", "x")
        return False

    def _scroll_list(self, buttons, notches=-1):
        from pynput.mouse import Controller as MouseController
        x, y = buttons[len(buttons) // 2][:2]
        with self.input_lock:
            mc = MouseController()
            sx, sy = mc.position
            for k in range(1, 13):
                self.utils.mouse_move(int(sx + (x - sx) * k / 12), int(sy + (y - sy) * k / 12))
                time.sleep(0.015)
            for dx in (3, -3, 0):
                self.utils.mouse_move(x + dx, y)
                time.sleep(0.04)
            time.sleep(0.15)
            for _ in range(abs(notches)):
                mc.scroll(0, -1 if notches < 0 else 1)
                time.sleep(0.08)
        time.sleep(0.6)
        self._park_mouse()
        time.sleep(0.2)

    @staticmethod
    def _is_skip(text):
        return (text or "").strip().lower().strip(".!") in ("skip", "skip>", ">>")

    def _move_refs(self):
        refs = list(getattr(self, "_hotbar_seen", []) or [])
        if not refs and self.running and not getattr(self, "_hotbar_tried", False):
            self._hotbar_tried = True
            try:
                refs = [t for _, t in (self.read_hotbar_names() or []) if t]
                self._hotbar_seen = refs
            except Exception:
                refs = []
        flags = self.train_flags()
        names = self._nine("move_names", "")
        return refs + [names[i] for i in range(MAX_MOVES) if flags[i] and names[i]]

    def _looks_like_move(self, text, refs):
        import difflib
        t = self._norm_name(text)
        if len(t) < 3 or self._is_skip(text) or self._has_word(text, self.TRAINING_WORDS) or self._has_word(text, self.NEVER_WORDS)                 or "never" in t:
            return False
        for r in refs:
            rn = self._norm_name(r)
            if len(rn) < 3:
                continue
            need = 0.5 if min(len(t), len(rn)) >= 6 else 0.75
            if rn in t or difflib.SequenceMatcher(None, t, rn).ratio() >= need:
                return True
        return False

    def wait_move_list(self, timeout=12.0, alive=None):
        alive = alive or (lambda: self.running)
        end = time.time() + timeout
        last, since, seen_list = None, 0.0, []
        refs = self._move_refs()
        while alive() and time.time() < end:
            buttons = [b for b in self.dialog_buttons() if not self._is_skip(b[2])]
            sig = tuple((int(b[0]) // 8, int(b[1]) // 8) for b in buttons)
            if any(self._looks_like_move(b[2], refs) for b in buttons):
                return buttons
            if len(buttons) >= 2:
                if sig != last:
                    last, since = sig, time.time()
                elif time.time() - since >= 0.8:
                    return buttons
            else:
                last = None
            if len(buttons) >= 2:
                seen_list = buttons
            time.sleep(0.25)
        return seen_list

    def save_debug_shot(self, name):
        try:
            from settings import get_base_path
            img = self._screen()
            if img is None or not img.size:
                return None
            panel, boxes = self.find_dialog(img)
            if panel:
                x, y, w, h = (int(v) for v in panel)
                cv2.rectangle(img, (x, y), (x + max(w, 2), y + h), (255, 160, 0), 2)
            for x, y, w, h in boxes:
                cv2.rectangle(img, (int(x), int(y)), (int(x + w), int(y + h)), (0, 0, 255), 2)
            cv2.putText(img, f"{len(boxes)} button(s) found", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)
            folder = os.path.join(get_base_path(), "debug")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{name}.png")
            cv2.imwrite(path, img)
            return path
        except Exception:
            return None

    def _list_anchor(self):
        l, t, r, b = self.get_roblox_window_region()
        return [(int(l + (r - l) * 0.86), int(t + (b - t) * 0.72), "")]

    def _any_move_picture(self, idxs):
        return any(self.has_dialog_template(f"move_{i + 1}") and self.find_dialog_button(f"move_{i + 1}")
                   for i in idxs)

    def _best_name_hit(self, name, buttons):
        import difflib
        hits = [b for b in buttons if b[2] and self._same_name(name, b[2])]
        if not hits:
            return None
        n = self._norm_name(name)
        return max(hits, key=lambda b: (self._norm_name(b[2]) == n,
                                        difflib.SequenceMatcher(None, n, self._norm_name(b[2])).ratio()))

    def _move_hit(self, i, buttons, has_pic):
        """((x, y), how) for move i in the visible part of the list, else (None, "")."""
        name = self.skill_name(i)
        if self._readable(name):
            exact = [x for x in buttons if x[2] and skill_memory.match_spell(x[2], {i: name}) == i]
            hit = self._best_name_hit(name, exact)
            if hit:
                return (hit[0], hit[1]), f"name '{hit[2]}'"
        if has_pic:
            pt = self.find_dialog_button(f"move_{i + 1}")
            # Pictures of "... I" and "... III" look alike: never click one whose text says otherwise.
            under = next((x[2] for x in buttons if pt and abs(x[0] - pt[0]) < 60 and abs(x[1] - pt[1]) < 20), "")
            if pt and not (self._readable(name) and self._readable(under) and not self._same_name(name, under)):
                return pt, "picture"
        if name and (not has_pic or any("never" in (x[2] or "").lower() for x in buttons)):
            hit = self._best_name_hit(name, buttons)
            if hit:
                return (hit[0], hit[1]), f"name '{hit[2]}'"
        return None, ""

    def pick_move_button(self, move_idx):
        key, name = f"move_{move_idx + 1}", self.skill_name(move_idx)
        label = self.move_label(move_idx)
        has_pic = self.has_dialog_template(key)
        readable = False                    # did the list read properly (other skills with their levels)?
        for step in range(MAX_MOVES + 3):
            if not self.running:
                return False
            # With another window in front, the picture is not the game: wait instead of scrolling past the move.
            self.wait_for_roblox_focus()
            if not self.running:
                return False
            buttons = self.wait_move_list(timeout=4 if has_pic else 12)
            readable = readable or any(re.search(r"lv\s*[\d(]", b[2] or "", re.I) for b in buttons)
            pt, how = self._move_hit(move_idx, buttons, has_pic)
            if pt:
                self.__dict__.setdefault("_not_offered", {}).pop(move_idx, None)
                self.app.log(f"[2/2] Found {label} ({how}) - clicking")
                self.human_click(*pt, duration=0.15)
                return True
            if not buttons:
                if not has_pic:
                    self.app.log("-> The move list didn't show up (only 'Skip' / no buttons).")
                    return False
                self.app.log(f"   {label} not visible yet - scrolling down (by picture)")
                self._scroll_list(self._list_anchor())
                continue
            if not name and not has_pic and step == 0:
                moves = [b for b in buttons if "never" not in b[2].lower()]
                if move_idx < len(moves):
                    self.app.log(f"[2/2] Clicking button {move_idx + 1} = {label} (no name/picture set)")
                    self.human_click(moves[move_idx][0], moves[move_idx][1], duration=0.15)
                    return True
            never = self.nevermind_button(buttons)
            if never:
                self.human_click(never[0], never[1], duration=0.15)
                if readable and self._readable(name):
                    self._note_not_offered(move_idx)
                else:
                    self.app.log(f"-> Reached the end of the list without finding {label}. "
                                 f"Check its name / picture in Settings.")
                return False
            self.app.log(f"   {label} not visible yet - scrolling down")
            self._scroll_list(buttons)
        self.app.log(f"-> Couldn't find {label} in the move list.")
        return False

    def dialogue_place(self):
        if self.dialog_mode() != "image":
            return None
        if self.find_dialog_button("clover_training") is not None:
            return "first menu"
        if self._any_move_picture(range(MAX_MOVES)):
            return "move list"
        return None

    def dialogue_visible(self):
        return self.dialogue_place() is not None

    def open_dialogue(self):
        if self.dialog_mode() == "manual":
            if not self.wait_for_roblox_focus():
                return False
            self.utils.send_key('e')
            self.app.log("Dialogue: pressed E (manual mode).")
            return True
        return self.reopen_dialogue(timeout=20.0, opened="Dialogue opened (Clover Training showing).", failed=None)

    def reopen_dialogue(self, timeout=60.0, opened="Dialogue open again (Clover Training showing).",
                        failed="Couldn't reopen the dialogue here - walking to the wisp again."):
        if not self.wait_for_roblox_focus():
            return False
        if self.dialog_mode() == "manual":
            for _ in range(10):
                self.utils.send_key('space'); self.utils.send_key('e'); time.sleep(0.2)
            return True
        spam = threading.Event()
        spam.set()
        hold = threading.Event()          # set while a menu is open: no keys into it
        if self.menu_on_screen()[0]:
            hold.set()

        def press():
            while spam.is_set() and self.running:
                for key in ('space', 'e'):
                    if not spam.is_set() or hold.is_set():
                        break
                    self.utils.send_key(key)
                    time.sleep(0.05)
                else:
                    continue
                time.sleep(0.05)
        threading.Thread(target=press, daemon=True).start()
        try:
            if self._training_within(timeout, hold):
                self.app.log(opened)
                return True
            if failed:
                self.app.log(failed)
            return False
        finally:
            spam.clear()

    UNKNOWN_MENU_AFTER = 8.0

    def _training_within(self, seconds, hold=None):
        end = time.time() + seconds
        last_full, said = 0.0, False
        open_since = None
        self.unknown_menu = False
        while self.running and time.time() < end:
            is_open, buttons = self.menu_on_screen()
            if hold is not None:
                hold.set() if is_open else hold.clear()
            open_since = (open_since or time.time()) if is_open and buttons else None
            if self.mana_bar_shown():
                if time.time() - last_full < 1.0:
                    time.sleep(0.1)
                    continue
            elif not said:
                said = True
                self.app.log("Mana bar gone - waiting for Clover Training.")
            last_full = time.time()
            if self.training_option_visible():
                return True
            if open_since and time.time() - open_since >= self.UNKNOWN_MENU_AFTER:
                self.unknown_menu = True
                return False
            time.sleep(0.1)
        return False

    def training_option_visible(self):
        if self.dialog_mode() == "image" and self.has_dialog_template("clover_training"):
            return self.find_variant("training", quiet=True) is not None
        if not self.read_dialog()[0]:
            return False
        items = self.enabled_variants("training")
        return tv.ocr_pick([(x, y, t or "") for x, y, t in self.dialog_buttons()], items) is not None

    def _park_mouse(self):
        l, t, r, b = self.get_roblox_window_region()
        self.utils.mouse_move((l + r) // 2, t + int((b - t) * 0.3))

    def run_dialogue(self, move_idx):
        return self.run_dialogue_fixed(move_idx)

    def gold_ready(self):
        if self.gold_mode() == "auto":
            return self.gold_hotbar()[0] is not None
        regions = self.app.settings.get("regions", {}) or {}
        return all(any(regions.get(f"gold_clover_{i + 1}", [0, 0, 0, 0]))
                   for i, on in enumerate(self.train_flags()) if on)

    def setup_problems(self):
        out = []
        mode = self.dialog_mode()
        if mode == "manual" and not self.manual_point("clover_training"):
            out.append({"id": "lib_manual_training", "block": False, "short": "No Clover Training spot",
                        "go": ("Setup", "dialog_card"),
                        "text": "Manual dialogue: no click spot for Clover Training (Setup -> step 2 Moves and wisp dialogue)."})
        if not self.enabled_variants("training"):
            out.append({"id": "lib_no_training", "block": True, "short": "Every Clover Training option is off",
                        "go": ("Setup", "dialog_card"),
                        "text": "Every Clover Training option is turned off - turn one on (Setup -> Wisp dialogue -> "
                                "Training options)."})
        elif mode == "image" and not self.has_dialog_template("clover_training"):
            out.append({"id": "lib_image_training", "block": False, "short": "No Clover Training picture",
                        "go": ("Setup", "dialog_card"),
                        "text": "Image dialogue: no picture of an enabled Clover Training option yet (Setup -> step 2 "
                                "Moves and wisp dialogue)."})
        for v in self.enabled_variants("training") + self.enabled_variants("study_again"):
            if not tv.has_template(v) and not v["id"].endswith("_1"):
                out.append({"id": f"lib_var_{v['id']}", "block": False, "short": f"{v['name']}: no picture",
                            "go": ("Setup", "dialog_card"),
                            "text": f"{v['name']} is turned on but has no picture - capture it or turn it off "
                                    f"(Setup -> Wisp dialogue -> Training options)."})
        if mode == "image":
            flags = self.train_flags()
            for i in range(MAX_MOVES):
                if flags[i] and not self.has_dialog_template(f"move_{i + 1}"):
                    out.append({"id": f"lib_pic_{i}", "block": False, "short": f"{self.move_label(i)} has no picture",
                                "go": ("Setup", "dialog_card"),
                                "text": f"Image dialogue: {self.move_label(i)} is ticked but has no picture - only its "
                                        f"name is used to find it (Setup -> step 2 Moves and wisp dialogue -> Capture)."})
        if not self.load_route() and not any(self.load_route(b) for b in self._builtins()):
            out.append({"id": "lib_route", "block": False, "short": "No route recorded",
                        "go": ("Setup", "route_menu"),
                        "text": f"No recorded route - it uses the old D/S/W walk (record one with {self.rec_key()})."})
        if not self.gold_ready():
            out.append({"id": "lib_gold", "block": False, "short": "No gold clover check",
                        "go": ("Setup", "gold_card"),
                        "text": "The gold clover check isn't set - a move that turned gold isn't noticed, so it keeps "
                                "being trained (Setup -> step 3 Gold clover check)."})
        return out

    def main_loop(self):
        from logic_events import WATCHER
        WATCHER.hold("Library")
        self._troubles = self._dead_buys = 0
        try:
            while self.running:
                try:
                    self._library_loop()
                    break
                except Exception as e:
                    import traceback
                    traceback.print_exc()
                    self._trouble(f"Library error: {e}")
        finally:
            WATCHER.release("Library")

    MAX_DIALOGUE_FAILS = 4
    MAX_TROUBLES = 12          # in a row, with no round finished in between
    MAX_DEAD_BUYS = 3          # trainings paid for in a row that never started a round
    TROUBLE_PAUSE = 4.0

    def _trouble(self, why):
        """Something went wrong. One hiccup must not end a night's run: note it, keep a picture, wait a
        little and let the loop look at the screen again. Only many in a row stop the macro."""
        self._troubles = getattr(self, "_troubles", 0) + 1
        self.app.log(why)
        self.save_debug_shot(f"trouble_{(self._troubles - 1) % 12 + 1}")
        if self._troubles >= self.MAX_TROUBLES:
            self._give_up(f"{self._troubles} problems in a row without finishing a round.")
            return
        wait = min(60.0, self.TROUBLE_PAUSE * self._troubles)
        if self.running:
            self.app.log(f"Trying again in {wait:g} s (problem {self._troubles} of {self.MAX_TROUBLES} in a row).")
        end = time.time() + wait
        while self.running and time.time() < end:
            time.sleep(0.05)

    def _give_up(self, why):
        self.app.log(why)
        self.save_debug_shot("gave_up")
        self.app.log("Macro stopped. A picture of what it saw is in data/debug.")
        self.running = False
        if self.app.settings.get("sound_when_done", False):
            from utils import play_sound
            play_sound("done")

    def _library_loop(self):
        from logic_events import WATCHER
        fails = 0
        self.unknown_menu = False
        self._memory = None
        tried_here = False
        self._last_done = self.memory.last_done
        self._maxed_this_run, self._not_offered = set(), {}
        while self.running:
            if not self.wait_for_roblox_focus():
                break
            trained = self.check_trained_status()
            to_train = [i for i in range(MAX_MOVES) if not trained[i]]
            if not to_train:
                self.app.log("All selected moves are trained! Macro stopped.")
                self.running = False
                if self.app.settings.get("sound_when_done", False):
                    from utils import play_sound
                    play_sound("done")
                break
            if self.app.settings.get("train_in_order", False):
                self.current_move_idx = next((i for i in to_train if i > self._last_done), to_train[0])
            else:
                self.current_move_idx = to_train[0]
            state, res = self.minigame_now()
            if not self.running:
                break
            if state == md.STATE_ACTIVE or state == md.STATE_RESULTS or (
                    state == md.STATE_UNCERTAIN and res is not None and res.present("letterbox")
                    and (res.present("panel") or res.present("close_button"))):
                self.app.log("Minigame is already running - playing it before walking." if state != md.STATE_RESULTS
                             else "The results screen is open - handling it before walking.")
                if not self.resume_round(to_train) and self.running:
                    self._trouble("Couldn't carry on from this screen.")
                WATCHER.checkpoint("Library")
                time.sleep(1.0)
                continue
            self.app.log(f"Training {self.move_label(self.current_move_idx)}")

            where = self.dialogue_place()
            if where:
                opened = True
                if where == "move list":
                    cost = self.menu_cost()
                    ticked = cost in [self.variant_cost(v) for v in self.enabled_variants("training")]
                    if not ticked:
                        self.app.log(f"This move list costs {cost if cost is not None else 'an unreadable amount of'} "
                                     f"gold, which no ticked training option does - closing it, no purchase.")
                        opened = self.close_menu() and self.reopen_dialogue(timeout=20.0)
                    else:
                        self.app.log(f"Already in the move list ({cost} gold) - picking the move here.")
                        self._pending_cost = cost
                    if ticked and self.pick_move_button(self.current_move_idx):
                        played = self.perform_clover_scoring()
                        if played is not False and self.running:
                            self.app.log("Cycle Complete")
                            self._last_done = self.current_move_idx
                            self.memory.done(self.current_move_idx)
                            WATCHER.checkpoint("Library")
                            self.handle_ok_popup()
                            time.sleep(1.0)
                            continue
                        if not self.running:
                            break
                else:
                    self.app.log("Already at the wisp - skipping the walk.")
            elif self.dialog_mode() != "manual" and all(self.menu_on_screen()):
                self.app.log("A menu is already open - reading it instead of walking.")
                opened = self.open_dialogue()
            elif not tried_here and self.beside_the_wisp():
                self.app.log("Already beside the wisp - opening it without walking.")
                tried_here = True
                opened = self.open_dialogue()
            else:
                self.set_state(lr.NAVIGATING, self.active_route() or "")
                self.go_to_wisp()
                if not self.running:
                    break
                self.set_state(lr.OPENING_DIALOGUE)
                opened = self.open_dialogue()
            if not opened:
                if self.running and self.unknown_menu:
                    names = ", ".join(v["name"] for v in self.enabled_variants("training"))
                    self._trouble(f"The wisp's menu is open but I can't find {names} on it. Capture its button in "
                                  f"Setup > Wisp dialogue, or tick the option you want.")
                    self.unknown_menu, fails = False, 0
                    if self.running:
                        self.close_menu()
                    continue
                fails += 1
                if self.running and fails >= self.MAX_DIALOGUE_FAILS:
                    self._trouble(f"Couldn't open the wisp dialogue {fails} times in a row - check the route.")
                    fails = 0
                    continue
                self.app.log("Couldn't open the wisp dialogue. Trying again from the start...")
                time.sleep(1.0)
                continue
            done = False
            self.set_state(lr.SELECTING_SPELL, self.move_label(self.current_move_idx))
            for attempt in range(3):
                if self.current_move_idx in self._maxed_this_run:
                    break
                if self.run_dialogue(self.current_move_idx):
                    done = True
                    break
                if not self.running or self.current_move_idx in self._maxed_this_run:
                    break
                if self.dialog_mode() != "manual" and self.dialogue_visible():
                    never = self.nevermind_button()
                    if never:
                        self.human_click(never[0], never[1], duration=0.15)
                        time.sleep(1.0)
                    self.app.log("Dialogue stuck - reopening it: double jump + E")
                else:
                    self.app.log("Dialogue closed - staying here: double jump + E until it opens again")
                if not self.reopen_dialogue():
                    break
            if not done and self.current_move_idx in self._maxed_this_run:
                fails, tried_here = 0, False            # not a failure: on to the next skill
                time.sleep(1.0)
                continue
            if not done:
                fails += 1
                if self.running and fails >= self.MAX_DIALOGUE_FAILS:
                    self._trouble(f"Couldn't pick the move in the wisp's menu {fails} times in a row.")
                    fails = 0
                time.sleep(1.0)
                continue
            fails, tried_here = 0, False
            played = self.perform_clover_scoring()
            if played is False and self.running:
                if self.dialog_mode() != "manual" and self.dialogue_visible():
                    self.app.log("The dialogue is still open - picking the move again.")
                    if self.run_dialogue(self.current_move_idx):
                        played = self.perform_clover_scoring()
                if played is False:
                    self.app.log("No minigame - starting the cycle again.")
                    time.sleep(1.0)
                    continue
            if not self.running:
                break
            self.app.log("Cycle Complete")
            self._last_done = self.current_move_idx
            self.memory.done(self.current_move_idx)
            WATCHER.checkpoint("Library")
            self.handle_ok_popup()
            time.sleep(1.0)

    def resume_round(self, to_train):
        """Started mid-round or on the results screen: work out which move it is, count a round the
        macro had already paid for, and only buy a repeat of a move that's ticked."""
        frame = self._client_frame()
        seen = self.spell_on_screen(frame.image if frame is not None else None)
        pending = self.memory.pending()
        idx = seen if seen is not None else (pending or {}).get("move")
        prepaid = pending["cost"] if pending and pending["move"] == idx else None
        if idx is None:
            self.app.log("Can't tell which move this is - I'll finish it but won't buy a repeat.")
        else:
            self.current_move_idx = idx
            self.app.log(f"This round is {self.move_label(idx)}"
                         + (" (not ticked - no repeat)." if idx not in to_train else "."))
        played = self.perform_clover_scoring(after_pick=False, resumed=True, prepaid=prepaid,
                                             known=idx is not None, may_repeat=idx in to_train)
        if played and idx is not None and self.running:
            self._last_done = idx
            self.memory.done(idx)
        return played

    def test_detection(self):
        mode = self.dialog_mode()
        flags = self.train_flags()
        keys = {k: v for k, v in DIALOG_BUTTONS.items() if not k.startswith("move_") or flags[int(k[5:]) - 1]}
        if mode == "image":
            found = [f"{label}: {'FOUND' if self.find_dialog_button(k) else ('not on screen' if self.has_dialog_template(k) else 'no snapshot')}"
                     for k, label in keys.items()]
            self.app.log("Image mode -> " + " | ".join(found))
        elif mode == "manual":
            self.app.log("Manual mode -> " + " | ".join(
                f"{label}: {self.manual_point(k) or 'not set'}" for k, label in keys.items()))
        has_panel, btns = self.read_dialog()
        if has_panel:
            texts = [b[2] or "?" for b in self.dialog_buttons()]
            self.app.log(f"Dialogue open, {len(btns)} button(s) showing: " + " | ".join(texts)
                         + ("   (Nevermind is further down — the list scrolls)" if not any("never" in t.lower() for t in texts) else ""))
        else:
            self.app.log("No dialogue open.")
        img = self._hud_shot()
        state, res = self.minigame_now()
        hb, _ = self.gold_hotbar()
        hotbar = ("not set (Setup step 3)" if not hb else ("visible" if self.hotbar_back() else "hidden"))
        self.app.log(f"Minigame: {res.summary() if res is not None else state} | Hotbar: {hotbar} | "
                     f"Mana bar: {'seen' if self.mana_bar_shown(img) else 'not seen'} (only used while opening the dialogue)")
        for kind in tv.KINDS:
            on = self.enabled_variants(kind)
            self.app.log(f"{tv.KIND_LABELS[kind]} options on: " + (", ".join(
                f"{v['name']} ({'picture' if tv.has_template(v) else 'no picture'})" for v in on) or "none"))

    def test_scroll(self):
        if not self.wait_focus_for_test():
            return
        before = self.dialog_buttons()
        if not before:
            self.app.log("Test scroll: no dialogue buttons on screen — open the wisp's move list first.")
            return
        names = lambda bs: " | ".join(b[2] or "?" for b in bs)
        self._scroll_list(before)
        after = self.dialog_buttons()
        moved = [b[2] for b in before] != [b[2] for b in after]
        self.app.log(f"Test scroll: before: {names(before)}  →  after: {names(after)}  "
                     + ("the list scrolled" if moved else "nothing changed (already at the bottom, or scrolling "
                                                           "doesn't reach the list)"))

    @staticmethod
    def _norm_name(t):
        return "".join(ch for ch in (t or "").lower() if ch.isalnum())

    def read_hotbar_names(self, only_slots=None):
        from logic_smart import SmartMacroLogic
        try:
            import pywinctl
            win = pywinctl.getActiveWindow()
        except Exception:
            win = None
        if not win or not is_roblox_title(win.title):
            return None
        reg = [win.left, win.top, win.left + win.width, win.top + win.height]
        img = self.utils.capture_screen_bgr(reg)
        slots = SmartMacroLogic.find_hotbar_slots(img) if img is not None else []
        out = []
        for n, (x, y, w, side, filled) in enumerate(slots, start=1):
            if only_slots is not None and n not in only_slots:
                continue
            if not filled:
                if only_slots is not None:
                    out.append((n, ""))
                continue
            m = max(2, w // 14)
            text = self._ocr_button(img[y + m:y + side - m, x + m:x + w - m])
            if not self._norm_name(text):
                box = [reg[0] + x + m, reg[1] + y + m, reg[0] + x + w - m, reg[1] + y + side - m]
                lines = self.reading_order(self.utils.get_text_from_region(box, upscale=3))
                text = " ".join(t for _, t, c in lines if c > 0.3).strip()
            text = self.fix_numeral(text, img[y + side // 2:y + side - m, x + m:x + w - m])
            out.append((n, text))
        if any(t for _, t in out):
            self._hotbar_seen = [t for _, t in out if t]
        return out

    @staticmethod
    def _same_picture(a, b):
        try:
            if a is None or b is None or not a.size or not b.size:
                return False
            ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
            gb = cv2.resize(cv2.cvtColor(b, cv2.COLOR_BGR2GRAY), (ga.shape[1], ga.shape[0]))
            return float(cv2.matchTemplate(ga, gb, cv2.TM_CCOEFF_NORMED).max()) >= 0.93
        except Exception:
            return False

    @staticmethod
    def _button_like(pic):
        if pic is None or not pic.size or pic.shape[1] < pic.shape[0] * 2:
            return False
        g = cv2.cvtColor(pic, cv2.COLOR_BGR2GRAY)
        return float((g < 75).mean()) >= 0.35

    UNREAD_NAME = "(words not read)"

    def scan_move_list(self, alive=lambda: True, keep_unread=False):
        self._bad_pic_shot = False
        found, seen_names, still, unread = [], set(), 0, 0
        every = []
        for _ in range(MAX_MOVES + 4):
            if not alive():
                break
            if not self.wait_move_list(alive=alive):
                break
            win = self.get_roblox_window_region()
            img = self._screen()
            panel, boxes = self.find_dialog(img)
            if not boxes:
                time.sleep(0.5)
                continue
            new, centers, never = 0, [], False
            texts = self._read_button_texts(win, boxes, img.shape[0], img)
            first_menu = any(self._has_word(t, self.TRAINING_WORDS) or any(w in t.lower() for w in self.NEVER_WORDS)
                             for t in texts)
            for (x, y, w, h), text in zip(boxes, texts):
                text = text.strip()
                centers.append((win[0] + x + w // 2, win[1] + y + h // 2, text))
                if "never" in text.lower():
                    never = True
                    continue
                if self._is_skip(text):
                    continue
                if self._has_word(text, self.TRAINING_WORDS) or any(w in text.lower() for w in self.NEVER_WORDS):
                    continue
                pic = img[y:y + h, x:x + w].copy()
                if not self._button_like(pic):
                    if not self._bad_pic_shot:
                        self._bad_pic_shot = True
                        path = self.save_debug_shot("move_list_pictures")
                        self.app.log(f"Move list: the button of '{text}' didn't look like a button - picture "
                                     f"not saved. What the macro saw: {path}")
                    pic = None
                key = self._norm_name(text)
                if key:
                    text = self.fix_numeral(text, img[y + 3:y + h - 3, x + 12:x + w - 12])
                    key = self._norm_name(text)
                if pic is not None and not first_menu and not any(self._same_picture(pic, p) for _, p in every):
                    every.append((text if key else f"Button {len(every) + 1} {self.UNREAD_NAME}", pic))
                same = next((k for k, (_, p) in enumerate(found) if self._same_picture(pic, p)), None)
                if same is not None:
                    if key and self.UNREAD_NAME in found[same][0]:
                        found[same] = (text, found[same][1])
                        seen_names.add(key)
                    continue
                if not key:
                    if keep_unread and pic is not None and not first_menu:
                        unread += 1
                        found.append((f"Button {unread} {self.UNREAD_NAME}", pic))
                        new += 1
                    continue
                if key in seen_names:
                    again = self._ocr_button(pic)
                    if self._norm_name(again) and self._norm_name(again) not in seen_names:
                        text, key = again, self._norm_name(again)
                    else:
                        text = f"{text} (#{sum(1 for n, _ in found if self._norm_name(n).startswith(key)) + 1})"
                        key = self._norm_name(text)
                seen_names.add(key)
                found.append((text, pic))
                new += 1
            if never:
                break
            still = still + 1 if new == 0 else 0
            if still >= 2:
                break
            self._scroll_list(centers)
        self._save_move_list_pictures(every, found)
        return found

    MOVE_LIST_DIR = os.path.join(DIALOG_TEMPLATE_DIR, "move_list")

    def _save_move_list_pictures(self, every, found):
        try:
            if not every:
                return
            os.makedirs(self.MOVE_LIST_DIR, exist_ok=True)
            for f in os.listdir(self.MOVE_LIST_DIR):
                if f.lower().endswith(".png"):
                    os.remove(os.path.join(self.MOVE_LIST_DIR, f))
            for i, (name, pic) in enumerate(every, start=1):
                name = next((n for n, p in found if self._same_picture(pic, p)), name)
                safe = "".join(c if c.isalnum() or c in " -()#" else "_" for c in name).strip()[:60] or "button"
                cv2.imwrite(os.path.join(self.MOVE_LIST_DIR, f"{i:02d} {safe}.png"), pic)
            self.app.log(f"Move list: saved a picture of all {len(every)} button(s) in {self.MOVE_LIST_DIR}")
        except Exception as e:
            self.app.log(f"Move list: couldn't save the button pictures ({e}).")

    @staticmethod
    def _words(text):
        import re
        return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "")) if w]

    @classmethod
    def unique_keyword(cls, name, all_names):
        import difflib
        others = [w for n in all_names if n != name for w in cls._words(n)]
        cands = [w for w in cls._words(name) if len(w) >= 3]
        unique = [w for w in cands if not any(difflib.SequenceMatcher(None, w, o).ratio() >= 0.8 for o in others)]
        return max(unique, key=len) if unique else None

    def match_hotbar_to_list(self, hotbar, names):
        import difflib, re
        names = [n for n in names if self.UNREAD_NAME not in n]
        keys = {n: self.unique_keyword(n, names) for n in names}

        def close(a, b):
            return difflib.SequenceMatcher(None, a, b).ratio()

        all_words = [set(self._words(n)) for n in names]
        shared = {w for i, ws in enumerate(all_words) for w in ws
                  if any(close(w, o) >= 0.8 for j, os_ in enumerate(all_words) if j != i for o in os_)}

        def leftover(text):
            return [t for t in self._words(text) if not any(close(t, w) >= 0.8 for w in shared)
                    and not re.fullmatch(r"[ivxl1]{1,5}", t)]

        def score(hot, name):
            if not self._norm_name(hot):
                return 0.0
            if (self._numeral(hot) or self._numeral(name)) and not self._same_numeral(name, hot):
                return 0.0
            if self._numeral(name) and not leftover(hot):
                return 0.6 + 0.4 * close(self._norm_name(hot), self._norm_name(name))
            left, k = leftover(hot), keys.get(name)
            if not left:
                if k:
                    return 0.3
                return 0.6 + 0.4 * close(self._norm_name(hot), self._norm_name(name))
            if not k:
                return 0.3
            best = 0.0
            for t in left:
                r = close(t, k)
                if len(t) >= 3 and len(k) >= 3 and t[:2] == k[:2]:
                    r = max(r, 0.7)
                if k.startswith(t):
                    r = max(r, 0.6 + 0.4 * len(t) / len(k))
                best = max(best, r)
            return best

        pairs = sorted(((score(t, n), slot, n) for slot, t in hotbar for n in names), reverse=True)
        chosen, used = {}, set()
        for sc, slot, n in pairs:
            if slot in chosen or n in used or sc < 0.5:
                continue
            chosen[slot] = (n, sc)
            used.add(n)
        rows = []
        for slot, text in hotbar:
            n, sc = chosen.get(slot, ("", 0.0))
            ranked = [m for _, sl, m in pairs if sl == slot and (m == n or m not in used)]
            rows.append({"slot": slot, "hotbar": text, "match": n, "keyword": keys.get(n) if n else None,
                         "score": round(sc, 2), "suggest": list(dict.fromkeys(ranked))[:3]})
        self._auto_keys = keys
        return rows

    def reset_move_gold(self, i):
        stats = self._nine("move_stats", 0)
        if 0 <= i < len(stats) and stats[i]:
            self.reset_spells_gold(i)

    def apply_auto_setup(self, rows, pictures, clear=()):
        names = self._nine("move_names", "")
        slots = self._nine("gold_move_slots", lambda k: k + 1)
        flags = self._nine("train_moves", False)
        if not any("move" in r for r in rows):
            for i in range(MAX_MOVES):
                names[i], flags[i] = "", False
        for i in clear:
            if names[i]:
                self.reset_move_gold(i)
            names[i], flags[i] = "", False
        keys = getattr(self, "_auto_keys", {})
        for n, r in enumerate(rows[:MAX_MOVES]):
            i = int(r.get("move", n))
            word = r.get("keyword") or keys.get(r["name"])
            new = word.capitalize() if word else r["name"]
            if self.UNREAD_NAME in r["name"]:
                new = r.get("hotbar") or ""
            new = skill_memory.base_name(new) or new
            if self._norm_name(new) != self._norm_name(skill_memory.base_name(names[i]) or names[i]):
                self.reset_move_gold(i)
            names[i] = new
            slots[i], flags[i] = int(r["slot"]), bool(r["train"])
            pic = pictures.get(r["name"])
            note = ""
            if self.dialog_mode() == "image":
                if pic is not None and pic.size:
                    os.makedirs(DIALOG_TEMPLATE_DIR, exist_ok=True)
                    note = (" - picture saved" if cv2.imwrite(self.dialog_template_path(f"move_{i + 1}"), pic)
                            else " - picture COULDN'T be saved")
                else:
                    note = " - no picture of it (old picture kept)"
            self.app.log(f"Auto setup: Move {i + 1} (slot {slots[i]}) = '{r['name']}' -> looks for '{names[i]}'{note}")
        self.app.settings.save()

    def _test_manual_spots(self, walk, result, say):
        if self.running:
            say("Stop the macro first."); return result
        ct = self.manual_point("clover_training")
        spots = [(i, self.manual_point(f"move_{i + 1}")) for i, m in enumerate(self.manual_moves()) if m.get("train")]
        if walk and not ct:
            say("Clover Training: no spot set - Pick spot in Wisp dialogue."); return result
        if not spots:
            say("Tick at least one Move spot in Wisp dialogue first."); return result
        if not self.wait_focus_for_test():
            return result
        self.running = True
        try:
            if walk:
                self.app.log("--- Full test (Manual): walking to the wisp ---")
                self.go_to_wisp()
                if not self.running or not self.open_dialogue():
                    say("Couldn't open the wisp's dialogue."); return result
                time.sleep(float(self.app.settings.get("dialog_wait", 5)))
                self.app.log("Clicking your Clover Training spot")
                self.human_click(*ct, duration=0.15)
                self._park_mouse()
                time.sleep(self.after_training_wait())
                say(f"Clover Training: clicked your spot {ct}")
            for i, pt in spots:
                if not self.running:
                    break
                if not pt:
                    say(f"Move spot {i + 1}: no spot set - Pick spot in Wisp dialogue")
                    continue
                self.utils.mouse_move(*pt)
                time.sleep(0.9)
                say(f"Move spot {i + 1}: hovered {pt} - check the mouse was on the right move")
        finally:
            self.running = False
        result["ok"] = all(pt for _, pt in spots)
        say("Nothing was clicked except Clover Training." if walk else "Nothing was clicked.")
        return result

    def test_open_dialogue(self):
        if self.running:
            self.app.log("Stop the macro first, then test the opening.")
            return
        if not self.wait_focus_for_test():
            return
        self.app.log("--- Test opening: space + E until Clover Training shows (up to 20 s) ---")
        self.running = True
        try:
            ok = self.reopen_dialogue(timeout=20.0, opened="--- Test opening: Clover Training seen - OK ---",
                                      failed="--- Test opening: Clover Training NOT seen in 20 s ---")
            if not ok and not self.running:
                self.app.log("--- Test opening stopped ---")
        finally:
            self.running = False

    def test_find_moves(self, walk=False):
        mode = self.dialog_mode()
        result = {"lines": [], "ok": False}
        say = lambda m: (result["lines"].append(m), self.app.log(m))
        if mode == "manual":
            return self._test_manual_spots(walk, result, say)
        if self.running:
            say("Stop the macro first."); return result
        if not self.wait_focus_for_test():
            return result
        flags = self.train_flags()
        wanted = [i for i in range(MAX_MOVES) if flags[i]]
        if not wanted:
            say("Tick at least one move in 'Moves to train' first."); return result
        self.running = True
        seen = []
        found = {}
        try:
            if not walk:
                self.app.log("--- Find moves (test): reading the open move list (no walking, no clicks) ---")
                if not self.wait_move_list(timeout=4) and not (mode == "image" and self._any_move_picture(wanted)):
                    if mode != "image":
                        say("No move list on screen. Open the wisp's move list first - "
                            "or use the Full test, which walks there and opens it.")
                        return result
                    self.app.log("   No buttons detected - searching by picture only.")
            else:
                self.app.log("--- Full test: walking to the wisp ---")
                self.go_to_wisp()
                if not self.running or not self.open_dialogue():
                    say("Couldn't open the wisp's dialogue (are you at the wisp?)."); return result
                deadline = time.time() + 20
                target = None
                while self.running and time.time() < deadline and not target:
                    if mode == "image" and self.has_dialog_template("clover_training"):
                        pt = self.find_dialog_button("clover_training")
                        target = (pt, "picture") if pt else None
                    else:
                        t = self.find_training_button()
                        target = t if t else None
                    if not target:
                        time.sleep(0.4)
                if not target:
                    say("Couldn't find 'Clover Training' in the first menu."); return result
                self.human_click(*target[0], duration=0.15)
                self._park_mouse()
                time.sleep(self.after_training_wait())
            for step in range(MAX_MOVES + 3):
                if not self.running:
                    break
                buttons = self.wait_move_list(timeout=4 if mode == "image" else 12)
                if not buttons and mode != "image":
                    say("The move list didn't show up (only 'Skip' while the text was typing?) - try again.")
                    break
                seen.extend(b[2] for b in buttons if b[2] and b[2] not in seen and not self._is_skip(b[2]))
                for i in wanted:
                    if i in found:
                        continue
                    pic = mode == "image" and self.has_dialog_template(f"move_{i + 1}")
                    pt, how = self._move_hit(i, buttons, pic)
                    if pt:
                        found[i] = how
                        self.app.log(f"   {self.move_label(i)} found ({how}) - hovering, not clicking")
                        self.utils.mouse_move(*pt)
                        time.sleep(0.9)
                if all(i in found for i in wanted):
                    break
                if any("never" in (b[2] or "").lower() for b in buttons):
                    break
                self._scroll_list(buttons or self._list_anchor())
        finally:
            self.running = False
        import difflib
        for i in wanted:
            label = self.move_label(i)
            if i in found:
                say(f"{label}: found by {found[i]}")
                continue
            name = self.skill_name(i)
            has_pic = self.has_dialog_template(f"move_{i + 1}")
            if not name and not has_pic:
                say(f"{label}: no name{' or picture' if mode == 'image' else ''} set - nothing to look for")
                continue
            line = f"{label}: not found"
            options = [t for t in seen if t and "never" not in t.lower() and not self._is_skip(t)]
            close = difflib.get_close_matches(name, options, n=2, cutoff=0.35) if name else []
            if close:
                line += "  →  did you mean: " + " / ".join(f"'{c}'" for c in close) + " ?"
            elif options:
                line += "  (saw: " + ", ".join(f"'{t}'" for t in options[:6]) + ")"
            if mode == "image" and not has_pic:
                line += "  - no picture captured, so only the name was tried"
            say(line)
        result["ok"] = all(i in found for i in wanted)
        say("All ticked moves were found." if result["ok"] else "Some moves weren't found - see above.")
        self.app.log("(The dialogue was left open - nothing else was clicked.)")
        return result

    def test_path(self):
        if self.running:
            self.app.log("Stop the macro before testing the path.")
            return
        if not self.wait_focus_for_test():
            return
        self.app.log(f"--- Test Path: walking to the wisp (route '{self.active_route() or 'none'}') ---")
        self.running = True
        try:
            self.go_to_wisp()
            self.app.log("Arrived at the end of the recorded path.")
        except Exception as e:
            self.app.log(f"Test Path error: {e}")
        finally:
            self.running = False

    def test_color_detection(self):
        """Clover test = the live pipeline on one frame (playable area, colour + shape stages, priority),
        read-only: nothing is clicked or moved. An annotated picture goes to data/debug."""
        out = lr.diagnose(self, with_ocr=False)
        if out.get("ok") and out.get("path"):
            self.last_preview_path = out["path"]
        return out

    def test_current_minigame(self):
        """'Test Current Minigame': every detector incl. OCR on one frame, no inputs."""
        return lr.diagnose(self, with_ocr=True)

    def after_move_wait(self):
        try:
            return max(0.0, float(self.app.settings.get("after_move_wait", 1.0)))
        except (TypeError, ValueError):
            return 1.0

    # ---- minigame: kept names for old callers ----
    @staticmethod
    def is_score_word(text):
        return md.is_score_word(text)

    def score_showing(self):
        """True when the minigame is confirmed on one frame (numeric score / countdown / panel / close
        button / black bars - the word SCORE is no longer required)."""
        state, res = self.minigame_now(with_results=False)
        self._last_read = [res.summary()] if res is not None else []
        return state == md.STATE_ACTIVE

    def _what_was_read(self):
        words = [t for t in getattr(self, "_last_read", []) if t][:8]
        return ", ".join(f"'{t[:60]}'" for t in words) if words else "nothing"

    # ---- rounds ----
    def perform_clover_scoring(self, after_pick=True, resumed=False, prepaid=None, known=False,
                               may_repeat=True):
        """Play the minigame round(s) that follow a move pick (``after_pick``) or that are already
        running (``resumed``). Handles the results screen (Study Again variants / Leave / Max level).
        Returns True when a round was played, False when none started, None when stopped."""
        paid = after_pick and not resumed          # the macro itself just paid for this round
        cost = self._pending_cost if self._pending_cost is not None else self.GOLD_PER_TRAINING
        self._pending_cost = None
        played_any = False
        after_study_again = False
        self._known_move, self._may_repeat = known, may_repeat
        try:
            while self.running:
                run_id = self.run_id
                self.spell_seen = None
                if paid:
                    self.memory.set_pending(self.current_move_idx, cost)
                if paid and not after_study_again:
                    wait = self.after_move_wait()
                    if wait > 0:
                        self.app.log(f"Waiting {wait:g} s after picking the move...")
                        end = time.time() + wait
                        while self.alive(run_id) and time.time() < end:
                            time.sleep(0.05)
                if not self.alive(run_id):
                    return None
                limit = self.MINIGAME_START_LIMIT if not after_study_again else self.STUDY_AGAIN_START_LIMIT
                if not resumed:
                    self.app.log("Looking for the minigame (score panel / timer / black bars)...")
                out = lr.RoundRunner(self).run(start_timeout=8.0 if resumed else limit, expect_results=True,
                                               resumed=resumed)
                self._log_round(out)
                if not self.alive(run_id) or out.outcome == lr.STOPPED_OUT:
                    return None
                if out.outcome == lr.LOST:
                    self.app.log(f"Roblox window lost ({out.reason}).")
                    return played_any or False
                if out.outcome == lr.NO_START:
                    if paid:
                        self.memory.clear_pending()
                        self._dead_buys = getattr(self, "_dead_buys", 0) + 1
                        if self._dead_buys >= self.MAX_DEAD_BUYS:
                            self._give_up(f"{self._dead_buys} trainings in a row started no minigame - stopping so "
                                          f"no more gold is spent (check your gold).")
                            return None
                    if after_study_again:
                        self.app.log("Study Again was clicked but no new round started - not clicking anything "
                                     "else; starting the cycle again.")
                    elif not resumed:
                        self.app.log(f"The minigame didn't start ({out.reason}) - the move probably wasn't picked.")
                    return played_any or False
                if out.played:
                    played_any = True
                    self._troubles = self._dead_buys = 0
                    if paid:
                        self.record_gold(cost)
                        self.memory.clear_pending()
                        if self.spell_seen:
                            self.memory.learn(self.current_move_idx, self.spell_seen)
                    self.session["rounds"] += 1
                if resumed and prepaid is not None and out.outcome in (lr.ENDED, lr.RESULTS):
                    self.record_gold(prepaid)          # bought before the macro was restarted
                    self.memory.clear_pending()
                    prepaid = None
                if out.outcome == lr.ENDED:
                    action = self._after_round_end(after_pick=paid or after_study_again)
                else:
                    action = self._handle_results(out.results, after_pick=paid or after_study_again)
                if action == "again":
                    paid, after_study_again, resumed = True, True, False
                    cost = self._pending_cost if self._pending_cost is not None else self.GOLD_PER_TRAINING
                    self._pending_cost = None
                    continue
                return played_any or action in ("left", "ended")
            return None
        finally:
            self.minigame_running = False
            self.toggle_chat("show")
            if self.running:
                self.set_state(lr.IDLE)

    MINIGAME_START_LIMIT = 30.0
    STUDY_AGAIN_START_LIMIT = 15.0
    MINIGAME_LENGTH = 50.0
    SCORE_LOOK = 6.0

    def _log_round(self, out):
        c = out.clicks or {}
        if out.played:
            for k in ("gold", "silver", "bronze"):
                self.session[k] += int(c.get(k, 0) or 0)
            self.session["clicks"] += int(c.get("total", 0) or 0)
            skipped = c.get("skipped") or {}
            self.app.log(f"Round over ({out.outcome}: {out.reason}) - clicked {c.get('total', 0)} clover(s): "
                         f"gold {c.get('gold', 0)}, silver {c.get('silver', 0)}, bronze {c.get('bronze', 0)}"
                         + (f"; score {out.score[0]}/{out.score[1]}" if out.score else "")
                         + (f"; held back: " + ", ".join(f"{k} x{v}" for k, v in skipped.items()) if skipped else ""))

    def _results_now(self, seconds=2.0):
        """Match the results screen on fresh client frames for up to ``seconds``.
        Returns (results dict, frame)."""
        end = time.time() + seconds
        frame = None
        while self.running:
            frame = self._client_frame()
            if frame is not None:
                r = lr.match_results(self, frame.image)
                if r:
                    return r, frame
            if time.time() >= end:
                break
            time.sleep(0.15)
        return {}, frame

    def _click_client(self, frame, center, label):
        from utils import roblox_client
        hwnd, rect = roblox_client()
        if not rect or frame is None or hwnd != frame.hwnd or tuple(rect) != tuple(frame.rect):
            self.app.log(f"The Roblox window moved before clicking {label} - looking again.")
            return False
        if not self.running or not self.wait_for_roblox_focus():
            return False
        x, y = frame.to_screen(*center)
        with self.input_lock:
            if not self.running:
                return False
            # Roblox ignores a click from a cursor that jumped there (or never moved off the last one):
            # come from beside the button, then move off it again so its hover look can't hide it.
            RobloxInputDriver.move_to(x - 40, y - 25)
            if RobloxInputDriver.glide_click(x, y, settle=0.12, duration=0.05, glide=0.15) is False:
                return False                    # stopped while the cursor was on its way
            time.sleep(0.05)
            self._park_mouse()
        return True

    CLICK_TRIES = 3
    STUDY_TRIES = 2            # it costs gold, so it gets fewer second chances
    CLOSE_WAIT = 5.0

    def _results_closed(self, seconds):
        """True once no results button is on screen any more."""
        end = time.monotonic() + seconds
        while self.running:
            f = self._client_frame()
            if f is not None and not lr.match_results(self, f.image):
                return True
            if time.monotonic() >= end:
                break
            time.sleep(0.1)
        return False

    def _after_round_end(self, after_pick=True):
        """The minigame went away without a results template being seen."""
        self.set_state(lr.WAITING_RESULTS, "checking for the results screen")
        results, _ = self._results_now(3.0)
        if results:
            return self._handle_results(results, after_pick=after_pick)
        if self.hotbar_back() or not self.has_dialog_template("study_leave"):
            self.app.log("Minigame ended.")
            self.after_minigame()
            return "ended"
        self._trouble("The minigame ended but neither the hotbar nor a results screen is visible "
                      "(capture Study Again / Leave in Setup if they changed).")
        return "stop"

    def _study_again(self, results, frame):
        """Click Study Again. "again", "stop", or "stuck" when the screen never reacted. It is only clicked
        again while the results screen is still fully there, which means nothing was bought yet."""
        for attempt in range(1, self.STUDY_TRIES + 1):
            hit = results.get("study_again")
            if hit is None:
                return "stuck"
            v = hit["variant"]
            if not v.get("enabled"):      # can't happen (only enabled ones are matched) - never click it
                self.app.log(f"{v['name']} is turned off - leaving instead.")
                return "stuck"
            if not self._click_client(frame, hit["center"], v["name"]):
                return "stop"
            cost = self.variant_cost(v)
            self.app.log(f"Clicked {v['name']} ({cost} Gold).")
            if self._results_closed(self.CLOSE_WAIT):
                self._pending_cost = cost
                self.click_history = []
                return "again"
            if not self.running:
                return "stop"
            self.app.log(f"The screen didn't react (try {attempt} of {self.STUDY_TRIES}).")
            results, frame = self._results_now(1.0)
        return "stuck"

    def _handle_results(self, results, after_pick=True):
        """Results screen: Max level -> Leave; train-in-order / no Study Again enabled -> Leave;
        else click the highest-priority enabled Study Again variant (and confirm it closed)."""
        self.set_state(lr.WAITING_RESULTS, "results screen")
        results, frame = self._results_now(2.0) if self.running else ({}, None)
        if not self.running:
            return "stop"
        maxed = "study_maxed" in results
        enabled_again = self.enabled_variants("study_again")
        may_repeat = getattr(self, "_may_repeat", True)
        leave = maxed or self.app.settings.get("train_in_order", False) or not enabled_again or not may_repeat
        if maxed:
            self.app.log("Max level popup detected.")
        elif "study_again" in results:
            self.app.log(f"Study Finished popup detected ({results['study_again']['variant']['name']}).")
        if not may_repeat and enabled_again and not maxed:
            self.app.log("Leaving the results - not buying a repeat of this one.")
        if not leave and "study_again" not in results:
            report = tv.describe_report(tv.match(frame.image, enabled_again)[1]) if frame is not None else "no picture"
            self.app.log(f"No enabled Study Again option found (searched: {report}) - leaving instead, no purchase.")
            leave = True
        if not enabled_again and not maxed:
            self.app.log("Every Study Again option is turned off - leaving the results (no repeat purchase).")
        if not leave:
            outcome = self._study_again(results, frame)
            if outcome != "stuck":
                return outcome
            self.app.log("Study Again isn't taking clicks - leaving and starting over instead.")
            results, frame = self._results_now(2.0)
        for attempt in range(1, self.CLICK_TRIES + 1):
            hit = results.get("study_leave")
            if hit is None:
                results, frame = self._results_now(2.0)
                hit = results.get("study_leave")
            if hit is None and attempt > 1:
                break                       # it closed after all, just slowly
            if hit is None:
                self._trouble("Leave button not detected - capture Leave in Setup.")
                return "stop"
            if not self._click_client(frame, hit["center"], "Leave"):
                return "stop"
            if self._results_closed(self.CLOSE_WAIT):
                break
            self.app.log(f"Leave didn't take (try {attempt} of {self.CLICK_TRIES}).")
            results, frame = self._results_now(0)
        else:
            self._trouble("The results screen didn't close.")
            return "stop"
        end = time.monotonic() + 8
        while self.running and time.monotonic() < end:
            if self.hotbar_back():
                break
            time.sleep(0.1)
        if not self.running:
            return "stop"
        after_pick = after_pick or getattr(self, "_known_move", False)
        if maxed and not after_pick:
            self.app.log("Maxed spell from an already-running minigame; checking hotbar instead.")
        if maxed and after_pick:
            if not hasattr(self, "_maxed_this_run"):
                self._maxed_this_run = set()
            self._maxed_this_run.add(self.current_move_idx)
            self.app.log("Level 9 confirmed - current spell complete.")
        self.after_minigame()
        return "left"
