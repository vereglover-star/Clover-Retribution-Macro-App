import os
import re
import copy
import glob
import shutil
import time
import threading
import difflib
import cv2
import numpy as np
import keyboard
import pywinctl
from pynput.mouse import Button, Controller as MouseController
from utils import SpatialUtils, RobloxInputDriver, is_roblox_title
from settings import get_base_path

from aimlock import AimLock

TEMPLATE_DIR = os.path.join(get_base_path(), "smart_templates")

DEFAULT_MOVE = {
    "enabled": True, "name": "", "key": "", "priority": 1,
    "repeat": 1, "repeat_delay": 0.15, "cooldown": 0.0,
    "mouse_mode": "none", "x": 0, "y": 0, "click": False, "m1_delay": 0.3,
    "click_btn": "m2",
    "after_click": 0.1,
    "delay_before": 0.0, "delay_after": 0.0,
    "box": None,
    "ready_at": 0.0,
}

MEDITATION_DEFAULT = {
    "enabled": False, "region": [0, 0, 0, 0],
    "out": "weapon",
    "weapon_key": "r", "grimoire_key": "g", "key": "n", "max_wait": 90,
    "below": 5,
    "stuck_after": 20,
    "key_delay": 1.0,
    "waits": {},
}

AIM_LOCK_DEFAULT = {"enabled": False, "settle": 1.0}
RETURN_HOME_DEFAULT = {"enabled": False}
ANTI_SHAKE_DEFAULT = {"enabled": False, "every": 30, "key": ",", "between": 1.0, "after": 0.5,
                      "check_region": [0, 0, 0, 0]}
# the skill tree is recognised by its "Skill Points" label and closed, if the key won't do it, by its red X
HUD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hud")
TREE_SETTLE = 1.0       # the tree needs this long to open or close before it can be judged

MANA_SKIN_DEFAULT = {"enabled": False, "every": 300, "between": 1.0}
RESET_LAG_DEFAULT = {"enabled": False, "every": 30, "text": "Main Menu", "wait": 1.0}
RESET_LAG_PIC = os.path.join(TEMPLATE_DIR, "reset_lag_menu_button.png")

# Devil union training. The purple bar is only on screen while the union is on, and the key is a toggle, so
# the macro only presses it when the bar is gone and the refill time has passed. "wait" is how long the
# macro waits for a full refill (measured at about seven and a half minutes).
UNION_DEFAULT = {"enabled": False, "key": "t", "wait": 480}

DEFAULT_SMART = {
    "hotkey": "f6",
    "only_when_focused": True,
    "union": dict(UNION_DEFAULT),
    "rotation": {
        "enabled": True, "region": [0, 0, 0, 0], "slot_count": 8,
        "threshold": 0.85, "tick": 0.1, "cast_delay": 0.25, "moves": [],
    },
    "combos": {"enabled": False, "list": []},
    "items": {"enabled": False, "region": [0, 0, 0, 0], "list": []},
    "target": {
        "enabled": False, "creature": "Creature 1", "creatures": {},
        "found_steps": [], "lost_steps": [],
        "start_delay": 0.5,
        "poll": 0.25, "seen_after": 2, "lost_after": 1.5,
    },
}


LOADOUT_SECTIONS = ("rotation", "combos", "items", "target")
DEFAULT_LOADOUT = "Default"


def loadout_dir(name):
    safe = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "_"
    return os.path.join(TEMPLATE_DIR, safe)


class SmartMacroLogic:

    def __init__(self, app):
        self.app = app
        self.utils = SpatialUtils()
        self.running = False
        self._threads = []
        self._combo_hooks = []
        self._combo_busy = threading.Lock()
        self._templates = {}
        self.cast_count = {}
        self.last_cast = {}
        self._still = {}
        self._still_warned = {}
        self._testing = False

    @property
    def cfg(self):
        cfg = self.app.settings.get("smart_macro")
        if not cfg:
            import copy
            cfg = copy.deepcopy(DEFAULT_SMART)
            self.app.settings.settings["smart_macro"] = cfg
        for k, v in DEFAULT_SMART.items():
            if isinstance(v, dict):
                cfg.setdefault(k, {})
                for kk, vv in v.items():
                    cfg[k].setdefault(kk, vv)
            else:
                cfg.setdefault(k, v)
        return cfg

    def loadouts(self):
        st = self.app.settings.settings
        if not st.get("skill_loadouts"):
            st["skill_loadouts"] = {DEFAULT_LOADOUT: self._snapshot_sections()}
            st["skill_active_loadout"] = DEFAULT_LOADOUT
            os.makedirs(loadout_dir(DEFAULT_LOADOUT), exist_ok=True)
            for f in glob.glob(os.path.join(TEMPLATE_DIR, "slot_*.png")):
                shutil.move(f, os.path.join(loadout_dir(DEFAULT_LOADOUT), os.path.basename(f)))
            self.app.settings.save()
        return st["skill_loadouts"]

    def _fill_section(self, k, v):
        cur = self.cfg.get(k)
        if isinstance(cur, dict) and isinstance(v, dict):
            cur.clear()
            cur.update(v)
        else:
            self.cfg[k] = v

    def active_loadout(self):
        names = self.loadouts()
        active = self.app.settings.settings.get("skill_active_loadout")
        return active if active in names else next(iter(names))

    def _snapshot_sections(self):
        return {k: copy.deepcopy(self.cfg[k]) for k in LOADOUT_SECTIONS}

    def _store_active(self):
        self.loadouts()[self.active_loadout()] = self._snapshot_sections()

    def switch_loadout(self, name):
        if name not in self.loadouts() or name == self.active_loadout():
            return False
        self._store_active()
        saved = copy.deepcopy(self.loadouts()[name])
        for k in LOADOUT_SECTIONS:
            saved.setdefault(k, copy.deepcopy(DEFAULT_SMART[k]))
        for k, v in saved.items():
            self._fill_section(k, v)
        self.app.settings.settings["skill_active_loadout"] = name
        self._templates.clear()
        self.app.settings.save()
        return True

    def new_loadout(self, name):
        if not name or name in self.loadouts():
            return False
        self._store_active()
        fresh = {k: copy.deepcopy(DEFAULT_SMART[k]) for k in LOADOUT_SECTIONS}
        self.loadouts()[name] = copy.deepcopy(fresh)
        for k, v in fresh.items():
            self._fill_section(k, v)
        dst = loadout_dir(name)
        if os.path.isdir(dst):
            shutil.rmtree(dst, ignore_errors=True)
        self.app.settings.settings["skill_active_loadout"] = name
        self._templates.clear()
        self.app.settings.save()
        return True

    def rename_loadout(self, old, new):
        lo = self.loadouts()
        if not new or new in lo or old not in lo:
            return False
        if old == self.active_loadout():
            self._store_active()
        lo[new] = lo.pop(old)
        if os.path.isdir(loadout_dir(old)):
            shutil.move(loadout_dir(old), loadout_dir(new))
        if self.app.settings.settings.get("skill_active_loadout") == old:
            self.app.settings.settings["skill_active_loadout"] = new
        self._templates.clear()
        self.app.settings.save()
        return True

    def delete_loadout(self, name):
        lo = self.loadouts()
        if name not in lo or len(lo) == 1:
            return False
        was_active = name == self.active_loadout()
        del lo[name]
        shutil.rmtree(loadout_dir(name), ignore_errors=True)
        if was_active:
            first = next(iter(lo))
            for k, v in copy.deepcopy(lo[first]).items():
                self._fill_section(k, v)
            self.app.settings.settings["skill_active_loadout"] = first
            self._templates.clear()
        self.app.settings.save()
        return True

    def template_path(self, slot):
        return os.path.join(loadout_dir(self.active_loadout()), f"slot_{slot}.png")

    def setup_problems(self):
        rot = self.cfg["rotation"]
        out = []
        if rot.get("enabled") and not any(m.get("enabled", True) and m.get("key") for m in self.moves()):
            out.append({"id": "skill_no_keys", "block": False, "short": "No slot has a key", "go": ("Rotation", "skill_slots"),
                        "text": "Rotation is on but no slot has a key yet - type each move's key on its slot (Moves page)."})
        if self.target_on():
            if not rot.get("enabled"):
                out.append({"id": "skill_target_rot", "block": True, "short": "Target needs Rotation on",
                            "go": ("Target", "skill_target_on"),
                            "text": "Target is on, but it decides when the Rotation casts - turn Rotation on too."})
            if not (self.creature().get("color1")):
                out.append({"id": "skill_target_color", "block": True, "short": "No creature colour picked",
                            "go": ("Target", "skill_target_c1"),
                            "text": f"Target is on but '{self.target()['creature']}' has no colour picked (Target page)."})
        return out

    def target(self):
        return self.cfg["target"]

    def target_on(self):
        return bool(self.target().get("enabled"))

    def creature(self, name=None):
        from creature import DEFAULT_CREATURE
        t = self.target()
        name = name or t.get("creature") or "Creature 1"
        c = t.setdefault("creatures", {}).setdefault(name, copy.deepcopy(DEFAULT_CREATURE))
        for k, v in DEFAULT_CREATURE.items():
            c.setdefault(k, copy.deepcopy(v))
        return c

    def _target_settings(self):
        t = self.target()
        return {"creature": self.creature(), "poll": t.get("poll", 0.25), "seen_after": t.get("seen_after", 2),
                "lost_after": t.get("lost_after", 1.5)}

    def make_watcher(self):
        from creature import CreatureWatcher
        return CreatureWatcher(lambda r: self.utils.capture_screen_bgr(r), self._target_settings,
                               lambda: self.running, self._roblox_region, self.app.log)

    def test_target(self):
        w = self.make_watcher()
        ok, pos, info = w.look()
        name = self.target().get("creature")
        said = (f"Target '{name}': FOUND at {pos} ({info.get('how') or str(info.get('px', 0)) + ' px of colour 1'})" if ok
                else f"Target '{name}': not found - {info.get('why', '?')}")
        self.app.log(said)
        return (info.get("box") if ok else None), said

    def aims_at_target(self):
        t = self.target()
        steps = [st for c in self.cfg["combos"]["list"] for st in c.get("steps", [])] + \
            list(t.get("found_steps") or []) + list(t.get("lost_steps") or [])
        return any(m.get("mouse_mode") == "target" for m in self.moves() + steps)

    def target_pos(self):
        w = getattr(self, "_watcher", None)
        if w is None:
            return None
        if w.pos is not None and time.time() - getattr(w, "_last_hit", 0) <= 0.35:
            return w.pos
        try:
            ok, pos, _ = w.look()
        except Exception:
            return None
        if ok:
            w.pos, w._last_hit = pos, time.time()
            return pos
        return None

    def _target_step(self):
        w = self._watcher
        t = self.target()
        if not w.seen:
            if self._target_state == "fighting":
                self._target_state = "waiting"
                self.app.log("Target gone - stopped casting.")
                if t.get("lost_steps"):
                    self._sequence(self.play_steps, t["lost_steps"], "Target gone", lambda: True)
                self.app.log("Waiting for the target...")
            self._wait(max(0.05, float(t.get("poll", 0.25) or 0.25)))
            return False
        if self._target_state == "waiting":
            self._target_state = "fighting"
            self.app.log(f"Target '{t.get('creature')}' found at {w.pos}.")
            still_here = lambda: w.seen
            if t.get("found_steps"):
                self._sequence(self.play_steps, t["found_steps"], "Target found", still_here)
            if w.seen:
                self._wait(max(0.0, float(t.get("start_delay", 0.5) or 0)))
            return False
        return True

    def play_steps(self, steps, label, alive=lambda: True):
        go = lambda: self.running and alive()
        for num, step in enumerate(steps or [], start=1):
            if not go():
                return False
            self._aim(step.get("mouse_mode", "none"), step.get("x", 0), step.get("y", 0), step.get("aim_wait", 0.1))
            n = max(1, int(step.get("repeat", 1) or 1))
            for i in range(n):
                if not go():
                    return False
                wait = max(0.08, float(step.get("delay", 0) or 0))
                with RobloxInputDriver._lock:
                    self._press(step.get("key", ""))
                self.app.log(f"{label}: step {num} pressed {step.get('key', '')}" + (f" ({i + 1}/{n})" if n > 1 else ""))
                end = time.time() + wait
                while go() and time.time() < end:
                    time.sleep(0.02)
                if self.migrate_click(step).get("click") and go():
                    self._click(step.get("click_btn", "m2"))
                    self._wait(max(0.02, float(step.get("after_click", 0.1) or 0)))
        return True

    def moves(self):
        rot = self.cfg["rotation"]
        moves = rot["moves"]
        n = max(1, min(10, int(rot["slot_count"])))
        rot["slot_count"] = n
        while len(moves) < n:
            m = dict(DEFAULT_MOVE)
            m["key"] = str((len(moves) + 1) % 10)
            m["priority"] = len(moves) + 1
            moves.append(m)
        for m in moves:
            if "delay_before" not in m:
                m["delay_before"] = float(m.get("aim_wait", 0.1)) if m.get("mouse_mode", "none") != "none" else 0.0
                m["delay_after"] = float(m.get("anim") or 0)
            self.migrate_click(m)
            for old in ("aim_wait", "anim", "require_slot", "require_count"):
                m.pop(old, None)
            for k, v in DEFAULT_MOVE.items():
                m.setdefault(k, v)
        return moves[:n]

    def slot_cells(self):
        x1, y1, x2, y2 = self.cfg["rotation"]["region"]
        n = max(1, min(10, int(self.cfg["rotation"]["slot_count"])))
        if x2 - x1 < n or y2 <= y1:
            return []
        w = (x2 - x1) / n
        return [[int(x1 + i * w), y1, int(x1 + (i + 1) * w), y2] for i in range(n)]

    def clear_drawn_boxes(self, save=True):
        for m in self.cfg["rotation"].get("moves", []):
            m["box"] = None
        self._templates.clear()
        if save:
            self.app.settings.save()

    CENTER_X, CENTER_TOP, CENTER_BOTTOM = 0.15, 0.22, 0.12

    @classmethod
    def center_of(cls, box):
        x1, y1, x2, y2 = box
        w, h = x2 - x1, y2 - y1
        return [int(x1 + w * cls.CENTER_X), int(y1 + h * cls.CENTER_TOP),
                int(x2 - w * cls.CENTER_X), int(y2 - h * cls.CENTER_BOTTOM)]

    def _full_boxes(self):
        rot = self.cfg["rotation"]
        found = rot.get("slot_boxes") if rot.get("slot_boxes_for") == list(rot["region"]) else None
        out = []
        for i, (cx1, cy1, cx2, cy2) in enumerate(self.slot_cells()):
            if found and i < len(found):
                out.append([int(v) for v in found[i]])
            else:
                side = min(cx2 - cx1, cy2 - cy1)
                mx, my = (cx1 + cx2) // 2, (cy1 + cy2) // 2
                out.append([mx - side // 2, my - side // 2, mx - side // 2 + side, my - side // 2 + side])
        return out

    def slot_regions(self):
        cells = self.slot_cells()
        if not cells:
            return []
        rot = self.cfg["rotation"]
        found = rot.get("slot_boxes") if rot.get("slot_boxes_for") == list(rot["region"]) else None
        moves = rot.get("moves", [])
        out = []
        for i, (cx1, cy1, cx2, cy2) in enumerate(cells):
            own = moves[i].get("box") if i < len(moves) else None
            if own and own[2] > own[0] and own[3] > own[1]:
                out.append([int(v) for v in own])
            elif found and i < len(found):
                out.append(self.center_of([int(v) for v in found[i]]))
            else:
                side = min(cx2 - cx1, cy2 - cy1)
                mx, my = (cx1 + cx2) // 2, (cy1 + cy2) // 2
                out.append(self.center_of([mx - side // 2, my - side // 2, mx - side // 2 + side, my - side // 2 + side]))
        return out

    @staticmethod
    def inner_box(img):
        try:
            g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            mask = cv2.inRange(g, 30, 62)
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            n, _, st, _ = cv2.connectedComponentsWithStats(mask)
            if n <= 1:
                return None
            i = 1 + int(np.argmax(st[1:, 4]))
            x, y, w, h, a = (int(v) for v in st[i])
            H, W = g.shape
            if w < W * 0.45 or h < H * 0.45 or a < w * h * 0.4:
                return None
            m = 2
            x, y = max(0, x - m), max(0, y - m)
            return x, y, min(W - x, w + 2 * m), min(H - y, h + 2 * m)
        except Exception:
            return None

    def capture_templates(self, slots=None):
        regions = self.slot_regions()
        if not regions:
            return 0
        rot = self.cfg["rotation"]
        if rot.get("slot_boxes_for") != list(rot["region"]):
            rot["slot_boxes"], rot["slot_boxes_for"] = self._full_boxes(), list(rot["region"])
        boxes = rot["slot_boxes"]
        full = self._full_boxes()
        while len(boxes) < len(regions):
            boxes.append(list(full[len(boxes)]))
        moves = rot.get("moves", [])
        os.makedirs(loadout_dir(self.active_loadout()), exist_ok=True)
        x1, y1, x2, y2 = rot["region"]
        bar1 = self.utils.capture_screen_bgr([x1, y1, x2, y2])
        time.sleep(0.3)
        bar2 = self.utils.capture_screen_bgr([x1, y1, x2, y2])
        done = 0
        for i, r in enumerate(regions, start=1):
            if slots and i not in slots:
                continue
            own = i - 1 < len(moves) and moves[i - 1].get("box")
            if not own:
                cell = self.slot_cells()[i - 1]
                full = self.utils.capture_screen_bgr(cell)
                b = self.inner_box(full) if full is not None and full.size else None
                if b:
                    x, y, w, h = b
                    full_box = [cell[0] + x, cell[1] + y, cell[0] + x + w, cell[1] + y + h]
                    boxes[i - 1] = list(full_box)
                    r = self.center_of(full_box)
            img = self.utils.capture_screen_bgr(r)
            if img is not None and img.size:
                if (bar1 is not None and bar2 is not None and x1 <= r[0] and r[2] <= x2 and y1 <= r[1] and r[3] <= y2
                        and self.changed(bar1[r[1] - y1:r[3] - y1, r[0] - x1:r[2] - x1],
                                         bar2[r[1] - y1:r[3] - y1, r[0] - x1:r[2] - x1])):
                    self.app.log(f"Slot {i}: it's still counting down - retake its snapshot once it's ready.")
                cv2.imwrite(self.template_path(i), img)
                if i - 1 < len(moves):
                    moves[i - 1]["snap_center"] = not own
                done += 1
        self._templates.clear()
        self.app.settings.save()
        return done

    def has_template(self, slot):
        return os.path.exists(self.template_path(slot))

    def _template(self, slot):
        if slot not in self._templates:
            img = cv2.imread(self.template_path(slot)) if self.has_template(slot) else None
            moves = self.cfg["rotation"].get("moves", [])
            m = moves[slot - 1] if 0 < slot <= len(moves) else {}
            if img is not None and not m.get("box") and not m.get("snap_center"):
                full = self._full_boxes()
                h, w = img.shape[:2]
                if 0 < slot <= len(full):
                    fw, fh = full[slot - 1][2] - full[slot - 1][0], full[slot - 1][3] - full[slot - 1][1]
                    if fh > 0 and w > h * fw / fh * 1.15:
                        keep = max(1, int(h * fw / fh))
                        img = img[:, (w - keep) // 2:(w - keep) // 2 + keep]
                        h, w = img.shape[:2]
                x1, y1, x2, y2 = self.center_of([0, 0, w, h])
                img = img[y1:y2, x1:x2]
            self._templates[slot] = img
        return self._templates[slot]

    def slot_score(self, slot, frame, around=None):
        if around is not None:
            v = self.search(around, self._template(slot))
            if v is not None:
                return v
        return self.compare(frame, self._template(slot))

    SCALES = (1.0, 0.9, 1.1, 0.8, 1.25)

    @staticmethod
    def search(area, tpl):
        if tpl is None or area is None or not area.size:
            return None
        a = cv2.GaussianBlur(cv2.cvtColor(area, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        b0 = cv2.GaussianBlur(cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        best = None
        for sc in SmartMacroLogic.SCALES:
            b = b0 if sc == 1.0 else cv2.resize(b0, None, fx=sc, fy=sc)
            h, w = b.shape
            if h > a.shape[0] or w > a.shape[1] or b.std() <= 1:
                continue
            res = cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)
            _, corr, _, (x, y) = cv2.minMaxLoc(res)
            if best is None or corr > best[0]:
                best = (float(corr), a[y:y + h, x:x + w], b)
            if best is not None and best[0] >= 0.93:
                break                       # already a clear match: don't try the other sizes
        if best is None:
            return None
        corr, win, b = best
        bright = 1.0 - min(1.0, abs(win.mean() - b.mean()) / max(b.mean(), 1.0))
        return min(corr, bright)

    @staticmethod
    def compare(frame, tpl):
        if tpl is None or frame is None or not frame.size:
            return None
        if frame.shape[:2] != tpl.shape[:2]:
            frame = cv2.resize(frame, (tpl.shape[1], tpl.shape[0]))
        a = cv2.GaussianBlur(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        b = cv2.GaussianBlur(cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
        h, w = b.shape
        my, mx = max(1, h // 12), max(1, w // 12)
        inner = b[my:h - my, mx:w - mx]
        if inner.size and inner.std() > 1:
            corr = float(cv2.matchTemplate(a, inner, cv2.TM_CCOEFF_NORMED).max())
        else:
            corr = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0][0])
        bright = 1.0 - min(1.0, abs(a.mean() - b.mean()) / max(b.mean(), 1.0))
        return min(corr, bright)

    @staticmethod
    def _slot_row(boxes, bottom_aligned):
        best = []
        for b in boxes:
            ref = b[1] + b[3] if bottom_aligned else b[1] + b[3] / 2
            row = sorted(o for o in boxes
                         if abs((o[1] + o[3] if bottom_aligned else o[1] + o[3] / 2) - ref) < max(6, b[3] * 0.2)
                         and abs(o[2] - b[2]) < b[2] * 0.25)
            ded = []
            for o in row:
                if not ded or o[0] - ded[-1][0] > o[2] * 0.5:
                    ded.append(o)
            if len(ded) >= 3:
                gaps = np.diff([o[0] for o in ded])
                if gaps.min() > b[2] * 0.8 and gaps.std() < gaps.mean() * 0.15 and len(ded) > len(best):
                    best = ded
        return best

    @classmethod
    def find_hotbar_slots(cls, img_bgr):
        H, W = img_bgr.shape[:2]
        y0 = int(H * 0.55)
        gray = cv2.cvtColor(img_bgr[y0:], cv2.COLOR_BGR2GRAY)
        best = []
        for lo, hi in ((30, 62), (34, 56)):
            _, _, stats, _ = cv2.connectedComponentsWithStats(cv2.inRange(gray, lo, hi), connectivity=4)
            boxes = [(int(x), int(y) + y0, int(w), int(h)) for x, y, w, h, _ in stats[1:]
                     if W * 0.025 <= w <= W * 0.09 and 0.6 <= w / h <= 1.6]
            row = cls._slot_row(boxes, bottom_aligned=True)
            if len(row) > len(best):
                pad = lambda b: (b[0] - max(1, round(b[2] * 0.05)), b[1] - max(1, round(b[3] * 0.05)),
                                 b[2] + 2 * max(1, round(b[2] * 0.05)), b[3] + 2 * max(1, round(b[3] * 0.05)))
                best = [pad(b) for b in row]
        for t in (22, 28, 34):
            mask = cv2.morphologyEx(cv2.inRange(gray, t, 255), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
            boxes = [(int(x), int(y) + y0, int(w), int(h)) for x, y, w, h, _ in stats[1:]
                     if W * 0.025 <= w <= W * 0.09 and 0.6 <= w / h <= 1.5]
            row = cls._slot_row(boxes, bottom_aligned=True)
            if len(row) > len(best):
                best = row
        if len(best) < 3:
            edges = cv2.dilate(cv2.Canny(gray, 40, 120), np.ones((3, 3), np.uint8))
            cnts, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            boxes = []
            for c in cnts:
                x, y, w, h = cv2.boundingRect(c)
                if W * 0.02 <= w <= W * 0.09 and 0.75 <= w / h <= 1.3:
                    boxes.append((x, y + y0, w, h))
            best = cls._slot_row(boxes, bottom_aligned=False)
        if not best:
            return []
        side = int(np.median([b[2] for b in best]))
        bottom = int(np.median([b[1] + b[3] for b in best]))
        out = []
        for x, _, w, _ in best:
            y = bottom - side
            inner = cv2.cvtColor(img_bgr[y + side // 5:y + side * 4 // 5, x + w // 5:x + w * 4 // 5],
                                 cv2.COLOR_BGR2GRAY)
            out.append((x, y, w, side, bool(inner.size and inner.std() > 10)))
        return out

    def auto_find_hotbar(self):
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
        slots = self.find_hotbar_slots(img) if img is not None else []
        if not slots:
            self.app.log("Auto-find: couldn't see the hotbar - use Draw it on the Moves page instead.")
            return None
        filled = max((i for i, s in enumerate(slots, start=1) if s[4]), default=0)
        if not filled:
            self.app.log("Auto-find: the hotbar looks empty.")
            return None
        n = min(10, filled)
        pitch = (slots[-1][0] - slots[0][0]) / max(1, len(slots) - 1) if len(slots) > 1 else slots[0][2]
        x1 = reg[0] + slots[0][0] - (pitch - slots[0][2]) / 2
        top = reg[1] + min(s[1] for s in slots[:n])
        bottom = reg[1] + max(s[1] + s[3] for s in slots[:n])
        rot = self.cfg["rotation"]
        rot["region"] = [int(x1), int(top), int(x1 + pitch * n), int(bottom)]
        rot["slot_count"] = n
        rot["slot_boxes"] = [[reg[0] + x, reg[1] + y, reg[0] + x + w, reg[1] + y + h] for x, y, w, h, _ in slots[:n]]
        rot["slot_boxes_for"] = list(rot["region"])
        self.clear_drawn_boxes(save=False)
        self.moves()
        self.app.settings.save()
        self.app.log(f"Auto-find: hotbar found ({len(slots)} slots, using the {n} filled one(s)).")
        return n, len(slots)

    def slot_threshold(self, slot):
        moves = self.moves()
        own = float(moves[slot - 1].get("ready_at") or 0) if 0 < slot <= len(moves) else 0
        return own if own > 0 else float(self.cfg["rotation"]["threshold"])

    def slot_image(self, slot):
        regions = self.slot_regions()
        if not 0 < slot <= len(regions):
            return None
        return self.utils.capture_screen_bgr(regions[slot - 1])

    def wait_until_ready(self, slot, alive, timeout=60.0):
        end = time.time() + timeout
        prev = self.slot_image(slot)
        while alive() and time.time() < end:
            time.sleep(1.0)
            cur = self.slot_image(slot)
            score = self.compare(cur, prev)
            if score is not None and score >= 0.97:
                return cur
            prev = cur
        return None

    def auto_tune(self, slots=None, alive=lambda: True):
        results = {}
        if not self.slot_regions():
            return results
        os.makedirs(loadout_dir(self.active_loadout()), exist_ok=True)

        def sample(slot, n, gap):
            vals = []
            for _ in range(n):
                v = self.slot_score(slot, self.slot_image(slot))
                if v is not None:
                    vals.append(v)
                time.sleep(gap)
            return vals

        for slot, m in enumerate(self.moves(), start=1):
            if slots and slot not in slots:
                continue
            if not alive():
                break
            name = m["name"] or f"slot {slot}"
            if not m["key"]:
                results[slot] = ("skip", "no key")
                continue
            self.app.log(f"Auto-tune {name}: waiting for it to be ready…")
            ready_img = self.wait_until_ready(slot, alive)
            if ready_img is None:
                results[slot] = ("busy", "never stopped changing")
                self.app.log(f"Auto-tune {name}: its icon never stopped changing (animated?) - set 'Ready at' by hand")
                continue
            cv2.imwrite(self.template_path(slot), ready_img)
            self._templates.pop(slot, None)
            ready = sample(slot, 6, 0.1)
            lo = min(ready) if ready else 0.0
            with RobloxInputDriver._lock:
                self._press(m["key"])
            time.sleep(max(0.6, float(self.cfg["rotation"]["cast_delay"])))
            cd = sample(slot, 5, 0.1)
            hi = max(cd) if cd else lo
            if lo - hi < 0.06:
                results[slot] = ("same", f"ready {lo:.2f} / after cast {hi:.2f}")
                self.app.log(f"Auto-tune {name}: nothing changed after pressing {m['key']} - did it cast? "
                             "(no target / wrong key?) Give it a manual Cooldown instead")
                continue
            thr = round(hi + (lo - hi) * 0.5, 2)
            m["ready_at"] = thr
            results[slot] = ("ok", f"ready {lo:.2f} / cd {hi:.2f} → {thr:.2f}")
            self.app.log(f"Auto-tune {name}: ready {lo:.2f}, cooldown {hi:.2f} → Ready at {thr:.2f}")
        self.app.settings.save()
        return results

    def read_slots(self, only=None):
        """{slot: match score}. `only` limits the (costly) matching to those slot numbers."""
        regions = self.slot_regions()
        if not regions:
            return {}
        pad = max(8, int(max(r[2] - r[0] for r in regions) * 0.4))
        x1 = max(0, min(r[0] for r in regions) - pad); y1 = max(0, min(r[1] for r in regions) - pad)
        x2 = max(r[2] for r in regions) + pad; y2 = max(r[3] for r in regions) + pad
        bar = self.utils.capture_screen_bgr([x1, y1, x2, y2])
        out = {}
        for i, r in enumerate(regions, start=1):
            if only is not None and i not in only:
                continue
            crop = around = None
            if bar is not None:
                crop = bar[r[1] - y1:r[3] - y1, r[0] - x1:r[2] - x1]
                around = bar[max(0, r[1] - pad - y1):r[3] + pad - y1, max(0, r[0] - pad - x1):r[2] + pad - x1]
            out[i] = self.slot_score(i, crop, around)
            self._track_still(i, crop)
        if only is None or len(out) > 1:
            self._check_hotbar_moved(out)
        return out

    def _check_hotbar_moved(self, scores):
        vals = [v for v in scores.values() if v is not None]
        if not vals or max(vals) >= 0.3:
            self._lost_since = None
            return
        now = time.time()
        if getattr(self, "_lost_since", None) is None:
            self._lost_since = now
        elif now - self._lost_since > 10 and now - getattr(self, "_lost_warned", 0) > 120:
            self._lost_warned = now
            self.app.log("None of the slots look like their snapshots - the hotbar moved or changed size "
                         "(window size / display scaling?). Press Find it on the Moves page, then retake the pictures.")

    STILL_READY = 2.5

    @staticmethod
    def changed(a, b):
        if a is None or b is None or a.shape != b.shape or not a.size:
            return True
        d = cv2.absdiff(cv2.GaussianBlur(a, (3, 3), 0), cv2.GaussianBlur(b, (3, 3), 0)).max(axis=2)
        return float((d > 40).mean()) > 0.003

    def _track_still(self, slot, crop):
        prev = self._still.get(slot)
        if crop is None or not crop.size:
            self._still.pop(slot, None)
        elif prev is None or self.changed(crop, prev[0]):
            self._still[slot] = (crop.copy(), time.time())

    def still_for(self, slot):
        prev = self._still.get(slot)
        return time.time() - prev[1] if prev else 0.0

    def is_ready(self, slot, move, scores):
        score = scores.get(slot)
        if score is not None:
            if score >= self.slot_threshold(slot):
                return True
            if self.still_for(slot) >= self.STILL_READY:
                if time.time() - self._still_warned.get(slot, 0) > 120:
                    self._still_warned[slot] = time.time()
                    self.app.log(f"{move['name'] or 'Slot ' + str(slot)}: doesn't match its snapshot but isn't "
                                 "counting down - treating it as ready. Retake its snapshot while it's ready.")
                return True
            return False
        cd = float(move["cooldown"] or 0)
        return cd > 0 and time.time() - self.last_cast.get(slot, 0) >= cd

    def toggle(self):
        self.stop() if self.running else self.start()

    def _warn_if_roblox_admin(self):
        from utils import roblox_admin_problem
        msg = roblox_admin_problem()
        if not msg:
            return
        self.app.log("Roblox is running as administrator - the macro's keys can't reach it.")
        try:
            from tkinter import messagebox
            self.app.root.after(0, lambda: messagebox.showwarning("Roblox runs as administrator", msg,
                                                                  parent=self.app.root))
        except Exception:
            pass

    def start(self):
        if self.running:
            return
        old = [t for t in getattr(self, "_threads", []) if t.is_alive() and t is not threading.current_thread()]
        if old:
            if getattr(self, "_start_waiting", False):
                return
            self._start_waiting = True
            self.app.log("Waiting for the last run to finish stopping...")

            def later():
                for t in old:
                    t.join(timeout=20)
                self._start_waiting = False
                if any(t.is_alive() for t in old):
                    self.app.log("The last run is still busy - press Start again in a moment.")
                else:
                    self.start()
            threading.Thread(target=later, daemon=True).start()
            return
        self.running = True
        self._last_shake = self._last_mana_skin = self._last_reset_lag = 0
        # the aim lock takes its picture at the first cast: by then Roblox is in front and you've aimed
        self._lock_view, self._lock_last, self._lock_lost = None, None, 0
        self._home_view, self._home_next, self._home_misses = None, 0, 0
        ok = self._popup_logic()
        if ok is not None:
            ok.popup_up = False
        threading.Thread(target=self._warn_if_roblox_admin, daemon=True).start()
        from utils import foreground_roblox, roblox_windows
        self._roblox_hwnd = foreground_roblox() or next((h for h, _ in roblox_windows()), 0)
        cfg = self.cfg
        self._threads = []
        parts = []
        # union training comes first: nothing is cast until the union is on (the union loop lets go)
        self._union_first = bool(cfg["union"]["enabled"])
        if cfg["rotation"]["enabled"] or (cfg["union"]["enabled"]):
            try:
                self.follow_window()
            except Exception as e:
                self.app.log(f"Couldn't check the hotbar position: {e}")
        self._watcher = None
        if self.target_on() or self.aims_at_target():
            self._watcher = self.make_watcher()
            self._watcher.start()
        if cfg["rotation"]["enabled"]:
            if not self.slot_regions():
                self.app.log("Rotation: set the hotbar region first.")
            else:
                self._spawn(self._rotation_loop); parts.append("Rotation")
        if cfg["items"]["enabled"]:
            if not self.items_region():
                self.app.log("Items: set the hotbar (Moves page) or a scan area first.")
            else:
                self._spawn(self._items_loop); parts.append("Items")
        if cfg["combos"]["enabled"]:
            self._hook_combos(); parts.append("Combos")
        self.union_state = ("off", "")
        if cfg["union"]["enabled"]:
            self._spawn(self._union_loop); parts.append("Devil union")
        self._spawn(self._ok_loop)
        self.app.log(f"Running: {', '.join(parts) or 'nothing enabled'}")
        self.app.on_state_change(True)

    def stop(self):
        if not self.running:
            return
        self.running = False
        self._unhook_combos()
        for t in self._threads:
            t.join(timeout=1.0)
        self._threads = []
        try:
            from utils import release_all_keys
            release_all_keys()
        except Exception:
            pass
        self.app.log("Stopped")
        self.app.on_state_change(False)

    def _ok_loop(self):
        ok = getattr(getattr(self.app, "ok_page", None), "logic", None)
        if ok is None:
            return
        while self.running:
            self._wait_not_busy()
            took = 0.0
            if ok._ok_scanner_lock.acquire(blocking=False):
                t0 = time.perf_counter()
                try:
                    ok.handle_ok_popup()
                except Exception as e:
                    self.app.log(f"OK check error: {e}")
                finally:
                    ok._ok_scanner_lock.release()
                took = time.perf_counter() - t0
            end = time.perf_counter() + ok._ok_wait(took)
            while time.perf_counter() < end:
                if not self.running:
                    return
                time.sleep(0.25)

    # ---- devil union -------------------------------------------------------------------------
    UNION_HEIGHT = 0.098            # the bar's full height, as a share of the Roblox window's height

    def union_progress(self):
        """0..1 for the screen: the bar while the union is on, the estimated refill while it's off."""
        fill = getattr(self, "union_fill_seen", None)
        if fill is not None:
            return fill
        off = getattr(self, "_union_st", {}).get("off_since")
        return min(1.0, (time.time() - off) / float(self.union()["wait"])) if off else 0.0

    def union(self):
        d = self.cfg["union"]
        for k, v in UNION_DEFAULT.items():
            d.setdefault(k, v)
        return d

    @classmethod
    def union_fill_in(cls, img, window_h):
        """How full the purple union bar is (0..1) in a picture of the area right of the health bar,
        or None when there's no bar. The HUD scales with the window height, so sizes are shares of it."""
        if img is None or not img.size or window_h <= 0:
            return None
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        mask = ((hsv[..., 0] >= 122) & (hsv[..., 0] <= 140) &
                (hsv[..., 1] >= 150) & (hsv[..., 2] >= 45)).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 3), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        best = None
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            # a narrow upright bar: the right width, solid, and not wider than it is tall unless nearly empty
            if not (0.009 * window_h <= w <= 0.024 * window_h) or h > 0.115 * window_h or area < w * h * 0.7:
                continue
            if best is None or area > best[4]:
                best = (x, y, w, h, area)
        if best is None:
            return 0.0 if cls._union_track_in(hsv, window_h) else None
        return min(1.0, best[3] / (cls.UNION_HEIGHT * window_h))

    @staticmethod
    def _union_track_in(hsv, window_h):
        """True when the bar's empty grey track is there: a tall, narrow, plain grey upright shape."""
        grey = ((hsv[..., 1] <= 20) & (hsv[..., 2] >= 72) & (hsv[..., 2] <= 90)).astype(np.uint8)
        n, _, stats, _ = cv2.connectedComponentsWithStats(grey)
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            if 0.009 * window_h <= w <= 0.024 * window_h and 0.075 * window_h <= h <= 0.115 * window_h \
                    and area >= w * h * 0.75:
                return True
        return False

    def union_region(self, rect):
        l, t, r, b = rect
        h, cx = b - t, (l + r) // 2
        return [int(cx + 0.22 * h), int(b - 0.26 * h), int(cx + 0.34 * h), int(b - 0.07 * h)]

    def union_reading(self):
        from utils import _roblox_rects
        rects = dict(_roblox_rects())
        if not rects:
            return None
        rect = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()))
        return self.union_fill_in(self.utils.capture_screen_bgr(self.union_region(rect)), rect[3] - rect[1])

    @staticmethod
    def hud_in(img):
        """True when the red health bar is where it should be, so a missing union bar really means "off"."""
        if img is None or not img.size:
            return False
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        red = ((hsv[..., 0] <= 8) | (hsv[..., 0] >= 170)) & (hsv[..., 1] >= 90) & (hsv[..., 2] >= 70)
        return float(red.mean(axis=1).max()) >= 0.6

    @staticmethod
    def hud_frame_in(img, window_h):
        """True when a gold end of the health bar's frame is in the strip across the bottom middle of the
        window. The frame looks the same however much health is left."""
        if img is None or not img.size or window_h <= 0:
            return False
        scale = 991.0 / window_h                  # the pictures were taken from a 991 px high window
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        half = img.shape[1] // 2
        for name, part in (("left", img[:, :half]), ("right", img[:, half:])):
            cap = cv2.imread(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hud", f"health_{name}.png"))
            if cap is None or part.shape[0] < cap.shape[0] or part.shape[1] < cap.shape[1]:
                continue
            if cv2.matchTemplate(part, cap, cv2.TM_CCOEFF_NORMED).max() >= 0.7:
                return True
        return False

    def hud_visible(self):
        from utils import _roblox_rects
        rects = dict(_roblox_rects())
        if not rects:
            return False
        l, t, r, b = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()))
        h, cx = b - t, (l + r) // 2
        if self.hud_frame_in(self.utils.capture_screen_bgr(
                [int(cx - 0.29 * h), int(b - 0.20 * h), int(cx + 0.29 * h), int(b - 0.13 * h)]), h):
            return True
        return self.hud_in(self.utils.capture_screen_bgr(
            [int(cx - 0.22 * h), int(b - 0.19 * h), int(cx - 0.02 * h), int(b - 0.14 * h)]))

    # a press the game ignored (it can do that mid-move) is tried again quickly, then once a minute
    UNION_QUICK_TRIES, UNION_RETRY, UNION_SLOW_RETRY = 4, 6, 60
    UNION_DRAIN = 220               # seconds a full bar lasts
    UNION_NO_HUD = 30               # after this long, stop waiting to recognise the health bar
    UNION_FIRST_LIMIT = 60          # the longest the moves are held back at Start
    UNION_CAST_GAP = 3.0            # the game ignores the key while a move is still animating

    def union_step(self, now, fill, st, hud=True):
        """Decide what to do from one reading. `st` carries what happened between calls.
        Returns (press the key?, state, note). Never presses while the bar is on screen."""
        d = self.union()
        key = str(d["key"]).upper()
        since_press = now - st["pressed"] if st.get("pressed") is not None else None
        if fill is not None:
            st.pop("hidden", None)
            st["glimpses"] = st.get("glimpses", 0) + 1
            # while refilling, one purple flash from a spell must not restart the whole wait
            if "off_since" in st and (since_press is None or since_press > 10) and st["glimpses"] < 3:
                return False, "unsure", "checking the union bar"
            st.pop("off_since", None)
            st.pop("blind", None)
            st["seen"], st["tries"], st["early"] = True, 0, False
            st["last_fill"], st["seen_at"] = fill, now
            return False, "on", f"on - {fill * 100:.0f}% left"
        st["glimpses"] = 0
        if hud:
            st.pop("blind", None)
        elif now - st.setdefault("blind", now) < self.UNION_NO_HUD:
            # death screen, loading or a menu; low health also looks like this, so don't wait for ever
            st.pop("hidden", None)
            return False, "unsure", "can't see the health bar - waiting"
        hidden = st.setdefault("hidden", now)
        if now - hidden < (5 if st.get("seen") or st.get("tries") else 2):
            return False, "unsure", "looking for the union bar"
        if st.get("seen") and "off_since" not in st:
            left = st.get("last_fill", 0) * self.UNION_DRAIN - (hidden - st.get("seen_at", hidden))
            if left > 20:           # it can't have run out: you died, or it was switched off
                st["seen"], st["early"], st["tries"] = False, True, 0
            else:
                st["off_since"] = hidden
        if since_press is not None and since_press < self.UNION_RETRY:
            return False, "starting", f"pressed {key} - waiting for the bar"
        off = st.get("off_since")
        if off is not None:
            left = float(d["wait"]) - (now - off)
            if left > 0:
                return False, "refilling", f"refilling - about {self._clock(left)} left"
        tries = st.get("tries", 0)
        gap = 0 if not tries else self.UNION_RETRY if tries < self.UNION_QUICK_TRIES else self.UNION_SLOW_RETRY
        if since_press is None or since_press >= gap:
            first = "union stopped early - switching it back on" if st.get("early") else "switching the union on"
            note = first if not tries else f"no bar yet - pressing again (try {tries + 1})"
            return True, "starting", note
        return False, "waiting", f"no bar after pressing {key} - trying again in {self._clock(gap - since_press)}"

    @staticmethod
    def _clock(seconds):
        return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"

    def _union_press(self, key):
        """Hold the moves back for a moment so the game isn't busy casting when the key arrives."""
        self._union_pressing = True
        try:
            self._wait(0.5)
            with RobloxInputDriver._lock:           # let a move that is being cast finish
                pass
            left = self.UNION_CAST_GAP - (time.time() - getattr(self, "_cast_ended", 0))
            if left > 0:
                self._wait(min(left, self.UNION_CAST_GAP))
            self._wait_not_busy()
            if not self.running or getattr(self, "_meditating", False):
                return False
            with RobloxInputDriver._lock:
                self._press(key)
            self._wait(0.5)
            return True
        finally:
            self._union_pressing = False

    def _union_loop(self):
        st, was_on, said_off = {}, False, None
        self._union_st = st
        self._union_pressing = False
        held_since = None
        while self.running:
            try:
                if not self._focused():
                    self.union_state = ("paused", "waiting for Roblox to be in front")
                    st.pop("hidden", None)
                    self._wait(1.0); continue
                if self.popup_up():
                    st.pop("hidden", None)
                    self._wait(1.0); continue
                self.union_fill_seen = self.union_reading()
                hud = self.union_fill_seen is not None or self.hud_visible()
                press, state, note = self.union_step(time.time(), self.union_fill_seen, st, hud)
                if press and not getattr(self, "_meditating", False):
                    key = self.union()["key"]
                    if self._union_press(key):
                        st["pressed"], st["tries"] = time.time(), st.get("tries", 0) + 1
                        self.app.log(f"Devil union: {note} [{str(key).upper()}]")
                        was_on = False          # say so again once the bar is back
                if state == "on" and not was_on:
                    self.app.log(f"Devil union is on ({self.union_fill_seen * 100:.0f}% full).")
                    was_on = True
                if st.get("off_since") is not None and st["off_since"] != said_off:
                    said_off, was_on = st["off_since"], False
                    self.app.log(f"Devil union ran out - switching it on again in about "
                                 f"{self._clock(self.union()['wait'])}.")
                self.union_state = (state, note)
                if getattr(self, "_union_first", False):
                    held_since = held_since or time.time()
                    gave_up = (st.get("tries", 0) >= self.UNION_QUICK_TRIES and state == "waiting") \
                        or time.time() - held_since >= self.UNION_FIRST_LIMIT
                    if state == "on" or gave_up:
                        self._union_first = False
                        if gave_up and state != "on":
                            self.app.log("Devil union wouldn't switch on (it may still be refilling) - starting "
                                         "your moves, and it keeps trying.")
                self._wait(1.0)
            except Exception as e:
                self.app.log(f"Devil union error: {e}")
                self._union_first = False          # never leave the moves stuck behind an error
                self._wait(5.0)

    # ---- follow the hotbar when the window changes (laptops, other resolutions) ----------------
    def follow_window(self):
        """If none of the saved slot pictures match where the hotbar was set, look for the hotbar in the
        Roblox window again and move the saved areas with it. Nothing changes unless the match improves."""
        rot = self.cfg["rotation"]
        if not rot.get("enabled") or not self.slot_regions():
            return False
        slots = [i for i in range(1, len(self.moves()) + 1) if self.has_template(i)]
        if not slots:
            return False

        def score():
            return sum(1 for v in self.read_slots(slots).values() if v is not None and v >= 0.7)
        before = score()
        if before >= max(1, len(slots) // 2):
            return False
        from utils import _roblox_rects
        rects = dict(_roblox_rects())
        rect = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()), None)
        if rect is None:
            return False
        img = self.utils.capture_screen_bgr(list(rect))
        found = self.find_hotbar_slots(img) if img is not None else []
        n = len(self.moves())
        if len(found) < n:
            return False
        old = self._full_boxes()
        new = [[rect[0] + x, rect[1] + y, rect[0] + x + w, rect[1] + y + h] for x, y, w, h, _ in found[:n]]
        pitch = (new[-1][0] - new[0][0]) / max(1, n - 1) if n > 1 else new[0][2] - new[0][0]
        width = new[0][2] - new[0][0]
        saved = copy.deepcopy((rot.get("region"), rot.get("slot_boxes"), rot.get("slot_boxes_for"),
                               [m.get("box") for m in rot["moves"]]))
        x1 = new[0][0] - (pitch - width) / 2
        rot["region"] = [int(x1), int(min(b[1] for b in new)), int(x1 + pitch * n), int(max(b[3] for b in new))]
        rot["slot_boxes"], rot["slot_boxes_for"] = new, list(rot["region"])
        for m in rot["moves"]:
            m["box"] = None
        self._templates.clear()
        if score() <= before:
            rot["region"], rot["slot_boxes"], rot["slot_boxes_for"] = saved[0], saved[1], saved[2]
            for m, box in zip(rot["moves"], saved[3]):
                m["box"] = box
            self._templates.clear()
            return False
        self.app.settings.save()
        self.app.log("The hotbar had moved (window size changed) - found it again.")
        return True

    def _sequence(self, fn, *a):
        busy = self.__dict__.setdefault("_busy", threading.Event())
        busy.set()
        try:
            return fn(*a)
        finally:
            busy.clear()

    def _wait_not_busy(self):
        busy = self.__dict__.get("_busy")
        while self.running and busy is not None and busy.is_set():
            time.sleep(0.1)

    def _spawn(self, fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        self._threads = [x for x in self._threads if x.is_alive()] + [t]

    def _focused(self):
        if not self.cfg.get("only_when_focused", True):
            return True
        try:
            w = pywinctl.getActiveWindow()
            if w and is_roblox_title(w.title):
                return True
        except Exception:
            return True
        if self.running and self.app.settings.get("force_roblox_focus", False)                 and time.time() - getattr(self, "_focus_try", 0) > 2.0:
            self._focus_try = time.time()
            from utils import focus_roblox
            if focus_roblox(getattr(self, "_roblox_hwnd", 0)):
                self.app.log("Brought Roblox back to the front.")
                return True
        return False

    def _wait(self, seconds):
        end = time.time() + seconds
        while self.running and time.time() < end:
            time.sleep(min(0.02, max(0.0, end - time.time())))
        return self.running

    @staticmethod
    def migrate_click(d):
        if "click" not in d:
            d["click"] = float(d.get("hold_click") or 0) > 0 or d.get("mouse_mode") == "click"
        if d.get("mouse_mode") == "click":
            d["mouse_mode"] = "move"
        d.pop("hold_click", None)
        d.setdefault("click_btn", "m2")
        if not d.get("m1_v2"):
            if float(d.get("m1_delay", 0.15) or 0) == 0.15:
                d["m1_delay"] = 0.3
            d["m1_v2"] = True
        return d

    def _aim(self, mode, x, y, wait=0.1):
        if mode == "target":
            pos = self.target_pos()
            if pos is None:
                if time.time() - getattr(self, "_no_target_logged", 0) > 10:
                    self._no_target_logged = time.time()
                    self.app.log("Aim at target: no target on screen - casting where the mouse is.")
                return
            RobloxInputDriver.glide_to(int(pos[0]), int(pos[1]))
        elif mode in ("move", "click"):
            RobloxInputDriver.glide_to(int(x), int(y))
        else:
            return
        if wait:
            self._wait(float(wait))

    def _m1_after(self, d):
        if self.migrate_click(d).get("click"):
            time.sleep(max(0.0, float(d.get("m1_delay", 0.3) or 0)))
            self._click(d.get("click_btn", "m2"))
            time.sleep(max(0.0, float(d.get("after_click", 0.1) or 0)))

    @staticmethod
    def click_name(d):
        return "M1" if d.get("click_btn", "m2") == "m1" else "M2"

    def _click(self, btn="m1"):
        button = Button.right if btn == "m2" else Button.left
        mouse = MouseController()
        with RobloxInputDriver._lock:
            mouse.press(button)
            time.sleep(0.04)
            mouse.release(button)

    def use_item(self, item):
        with RobloxInputDriver._lock:
            self._press(item["key"])
            if item.get("click", True):
                time.sleep(max(0.05, float(item.get("click_delay", 0.3) or 0.3)))
                self._click()
        self.app.log(f"Item '{item['name']}' seen -> pressed {item['key']}" + (" + M1" if item.get("click", True) else ""))

    def _press(self, key):
        if not key:
            return
        keys = [k.strip() for k in str(key).split("+") if k.strip()] if len(str(key)) > 1 else [key]
        if len(keys) < 2:
            self.utils.send_key(keys[0] if keys else key, 0.04)
            return
        from utils import press_key
        held = []
        try:
            for k in keys[:-1]:
                press_key(k, True)
                held.append(k)
                time.sleep(0.05)
            self.utils.send_key(keys[-1], 0.05)
            time.sleep(0.05)
        finally:
            for k in reversed(held):
                press_key(k, False)

    def anti_shake(self):
        d = self.cfg["rotation"].setdefault("anti_shake", {})
        for k, v in ANTI_SHAKE_DEFAULT.items():
            d.setdefault(k, v)
        return d

    def mana_skin(self):
        d = self.cfg["rotation"].setdefault("mana_skin", {})
        for k, v in MANA_SKIN_DEFAULT.items():
            d.setdefault(k, v)
        return d

    def _ctrl_t(self):
        from utils import scan_key
        with RobloxInputDriver._lock:
            scan_key(0x1D, True)
            time.sleep(0.05)
            self._press("t")
            time.sleep(0.05)
            scan_key(0x1D, False)

    def do_mana_skin(self):
        d = self.mana_skin()
        self.app.log("Mana skin: Ctrl+T")
        self._ctrl_t()
        self._wait(max(0.0, float(d.get("between", 1.0) or 0)))
        self._ctrl_t()
        self._wait(0.5)
        self._last_mana_skin = time.time()

    def reset_lag(self):
        d = self.cfg["rotation"].setdefault("reset_lag", {})
        for k, v in RESET_LAG_DEFAULT.items():
            d.setdefault(k, v)
        return d

    def _roblox_region(self):
        try:
            w = pywinctl.getActiveWindow()
            if w and is_roblox_title(w.title):
                return [w.left, w.top, w.left + w.width, w.top + w.height]
        except Exception:
            pass
        return None

    def capture_reset_lag_button(self, region):
        img = self.utils.capture_screen_bgr(region)
        if img is None or img.size == 0 or min(img.shape[:2]) < 6:
            return False
        os.makedirs(TEMPLATE_DIR, exist_ok=True)
        return cv2.imwrite(RESET_LAG_PIC, img)

    def find_reset_lag_button(self):
        reg = self._roblox_region()
        tpl = cv2.imread(RESET_LAG_PIC) if os.path.exists(RESET_LAG_PIC) else None
        if reg is None or tpl is None:
            return None
        img = self.utils.capture_screen_bgr(reg)
        if img is None or img.shape[0] < tpl.shape[0] or img.shape[1] < tpl.shape[1]:
            return None
        res = cv2.matchTemplate(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY),
                                cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(res)
        return (reg[0] + x + tpl.shape[1] // 2, reg[1] + y + tpl.shape[0] // 2) if score >= 0.8 else None

    def find_reset_lag_text(self):
        want = self._norm(self.reset_lag().get("text") or "Main Menu")
        reg = self._roblox_region()
        if not want or reg is None:
            return None
        for box, text, conf in self.utils.get_text_from_region(reg, upscale=1):
            if want in self._norm(text):
                return (int(reg[0] + sum(p[0] for p in box) / 4), int(reg[1] + sum(p[1] for p in box) / 4))
        return None

    def _wait_any(self, seconds):
        end = time.time() + seconds
        while time.time() < end and self._reset_lag_alive():
            time.sleep(0.05)

    def _reset_lag_alive(self):
        return self.running or getattr(self, "_testing_reset_lag", False)

    def _find_for(self, find, seconds=3.0):
        end = time.time() + seconds
        while time.time() < end and self._reset_lag_alive():
            hit = find()
            if hit:
                return hit
            time.sleep(0.25)
        return None

    def do_reset_lag(self):
        d = self.reset_lag()
        wait = max(0.0, float(d.get("wait", 1.0) or 0))
        self._last_reset_lag = time.time()
        self.app.log("Reset lag: opening the menu...")
        hit = self._find_for(self.find_reset_lag_button)
        if not self._reset_lag_alive():
            return False
        if not hit:
            self.app.log("Reset lag: menu button not found (capture it in Settings, Timers) - skipped.")
            return False
        RobloxInputDriver.glide_click(*hit)
        self._wait_any(wait)
        hit = self._find_for(self.find_reset_lag_text)
        if not self._reset_lag_alive():
            return False
        if not hit:
            self.app.log(f"Reset lag: '{d.get('text') or 'Main Menu'}' not found - skipped.")
            return False
        RobloxInputDriver.glide_click(*hit)
        self._wait_any(wait)
        ok = getattr(getattr(self.app, "ok_page", None), "logic", None)
        end = time.time() + 10.0
        while ok is not None and time.time() < end and self._reset_lag_alive():
            if ok.find_ok_button():
                if ok._ok_scanner_lock.acquire(timeout=5):
                    try:
                        ok.handle_ok_popup()
                    finally:
                        ok._ok_scanner_lock.release()
                self._wait_any(wait)
                hit = self._find_for(self.find_reset_lag_button)
                if hit and self._reset_lag_alive():
                    RobloxInputDriver.glide_click(*hit)
                    self.app.log("Reset lag: done (menu closed).")
                else:
                    self.app.log("Reset lag: done (menu button not found to close the menu).")
                return True
            time.sleep(0.25)
        self.app.log("Reset lag: the OK didn't show up (or the OK button isn't captured on the Pop Up page).")
        return False

    def do_anti_shake(self):
        d = self.anti_shake()
        key = (d.get("key") or ",").strip() or ","
        self.app.log(f"Anti screen-shake: pressing '{key}' (camera reset)")
        with RobloxInputDriver._lock:
            self._press(key)
        self._wait(max(0.0, float(d.get("between", 1.0) or 0)))
        with RobloxInputDriver._lock:
            self._press(key)
        self._wait(max(TREE_SETTLE, float(d.get("after", 0.5) or 0)))
        self.close_skill_tree()
        self._last_shake = time.time()

    @staticmethod
    def skill_tree_in(img, window_h):
        """Look for the skill tree in a picture of the top of the Roblox window.
        Returns (it is open, where its X is in the picture, or None)."""
        if img is None or not img.size or window_h <= 0:
            return False, None
        scale = 991.0 / window_h                  # the pictures were taken from a 991 px high window
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        w = img.shape[1]

        def find(name, x1, x2):
            pic = cv2.imread(os.path.join(HUD_DIR, name))
            part = img[:, max(0, x1):x2]
            if pic is None or part.shape[0] < pic.shape[0] or part.shape[1] < pic.shape[1]:
                return None
            _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(part, pic, cv2.TM_CCOEFF_NORMED))
            if score < 0.75:
                return None
            return (int((x + max(0, x1) + pic.shape[1] / 2) / scale), int((y + pic.shape[0] / 2) / scale))

        if find("skill_points.png", w // 2 - 160, w // 2 + 160) is None:
            return False, None
        return True, find("skill_close.png", w - 200, w)

    def _see_skill_tree(self):
        """(open, where its X is on the screen); open is None when the window can't be seen."""
        from utils import _roblox_rects
        rects = dict(_roblox_rects())
        if not rects:
            return None, None
        l, t, r, b = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()))
        img = self.utils.capture_screen_bgr([l, t, r, t + int((b - t) * 0.16)])
        if img is None or not img.size:
            return None, None
        up, x = self.skill_tree_in(img, b - t)
        return up, None if x is None else (l + x[0], t + x[1])

    def in_skill_tree(self):
        return self._see_skill_tree()[0]

    def close_skill_tree(self):
        """Make sure the skill tree is shut. The game can ignore the key mid-move, so it is checked and
        pressed again, and after that its X is clicked. Returns False if it is still open."""
        d = self.anti_shake()
        key = (d.get("key") or ",").strip() or ","
        settle = max(TREE_SETTLE, float(d.get("after", 0.5) or 0))
        for attempt in range(4):
            up, x = self._see_skill_tree()
            if up is not True:
                return True
            if attempt < 2 or x is None:
                self.app.log(f"Skill tree is open - pressing '{key}' to close it.")
                with RobloxInputDriver._lock:
                    self._press(key)
            else:
                self.app.log("Skill tree is still open - clicking its X.")
                with RobloxInputDriver._lock:
                    RobloxInputDriver.glide_click(*x)
            time.sleep(settle)
        if self.in_skill_tree() is not True:
            return True
        self.app.log("The skill tree would not close.")
        return False

    def leave_skill_tree(self):
        if not self.anti_shake().get("enabled"):
            return False
        if time.time() - getattr(self, "_tree_check", 0) < 0.5:
            return False
        if self.in_skill_tree() is not True:
            self._tree_check = time.time()          # only "shut" is remembered: an open tree is looked at again
            return False
        self.close_skill_tree()
        return True

    def _popup_logic(self):
        return getattr(getattr(self.app, "ok_page", None), "logic", None)

    def popup_up(self, look=False):
        ok = self._popup_logic()
        if ok is None:
            return False
        if ok.ok_busy.is_set() or getattr(ok, "popup_up", False):
            return True
        if not look:
            return False
        try:
            return bool(ok.find_ok_button(fast=True) or ok.find_custom_popup(fast=True))
        except Exception:
            return False

    def anti_shake_back_to_normal(self):
        t = self.in_skill_tree()
        return None if t is None else not t

    def med(self):
        """Meditation settings. Your keys and what you hold don't change with your magic, so all loadouts
        share them (they used to be saved per loadout, and switching silently changed them)."""
        d = self.cfg.get("meditation")
        if d is None:
            d = self.cfg["meditation"] = copy.deepcopy(self.cfg["rotation"].get("meditation") or {})
        for k, v in MEDITATION_DEFAULT.items():
            d.setdefault(k, copy.deepcopy(v))
        return d

    def auto_mana_region(self):
        """Where the mana bar is on the standard HUD (it scales with the window height)."""
        from utils import _roblox_rects
        rects = dict(_roblox_rects())
        if not rects:
            return None
        l, t, r, b = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()))
        h, cx = b - t, (l + r) // 2
        return [int(cx - 0.196 * h), int(b - 0.133 * h), int(cx + 0.2 * h), int(b - 0.115 * h)]

    def mana_region(self):
        """The area you drew if it still sits on the mana bar, otherwise the standard place (so a
        changed window size doesn't leave the macro reading the wrong spot)."""
        own, auto = self.med()["region"], self.auto_mana_region()
        drawn = own[2] > own[0] and own[3] > own[1]
        if auto is None:
            return own if drawn else None
        if drawn:
            w = min(own[2], auto[2]) - max(own[0], auto[0])
            h = min(own[3], auto[3]) - max(own[1], auto[1])
            if w > 0.7 * (auto[2] - auto[0]) and h > 0:
                return own
        return auto

    def mana_reading(self):
        # while another window covers Roblox the screen shows that window, which reads as "no mana"
        if self.cfg.get("only_when_focused", True) and not self._focused():
            return None
        r = self.mana_region()
        if r is None:
            return None
        img = self.utils.capture_screen_bgr(r)
        if img is None or not img.size:
            return None
        h = img.shape[0]
        band = cv2.cvtColor(img[int(h * 0.3):max(int(h * 0.3) + 1, int(h * 0.7))], cv2.COLOR_BGR2HSV)
        blue = ((band[:, :, 0] >= 95) & (band[:, :, 0] <= 112) & (band[:, :, 1] >= 70) & (band[:, :, 2] >= 140))
        cols = blue.mean(axis=0) >= 0.5
        n = len(cols)
        edge = max(1, n // 20)
        dim = ((band[:, :, 0] >= 95) & (band[:, :, 0] <= 112) & (band[:, :, 1] >= 70) & (band[:, :, 2] >= 35))
        grey = ((band[:, :, 1] < 60) & (band[:, :, 2] >= 15) & (band[:, :, 2] <= 150)).mean(axis=0) >= 0.5
        left_blue = cols[:edge].mean() >= 0.5
        if not left_blue:
            if (dim.mean(axis=0) >= 0.5)[:edge].mean() >= 0.5:
                return None
            if grey[:edge].mean() < 0.5:
                return None
        need = max(3, n // 50)
        fill, run = 0.0, 0
        for i, c in enumerate(cols.tolist() + [False]):
            if c:
                run += 1
            else:
                if run >= need or (run and i == run):
                    fill = i / n
                run = 0
        if left_blue and fill < 0.95:
            rest = grey[int(fill * n):]
            if rest.size and rest.mean() < 0.5:
                return None
        # a loading or teleport screen is dark too: only believe "low" while the health bar is on screen
        if fill < 0.5 and self.auto_mana_region() is not None and not self.hud_visible():
            return None
        return fill, bool(left_blue), bool(cols[-edge:].mean() >= 0.5) or fill >= 0.97

    def mana_empty(self):
        r = self.mana_reading()
        if not r:
            return False
        below = max(0.0, float(self.med().get("below", 5) or 0)) / 100.0
        return (not r[1]) or r[0] <= below

    MANA_SLACK = 0.05
    MANA_LOOKS = 4

    def mana_really_low(self):
        if time.time() < getattr(self, "_mana_settle", 0):
            return False
        near = max(0.0, float(self.med().get("below", 5) or 0)) / 100.0 + self.MANA_SLACK
        for n in range(self.MANA_LOOKS + 1):
            if self.popup_up(look=True):
                self._mana_settle = time.time() + 1.0
                return False
            if n == self.MANA_LOOKS:
                break
            r = self.mana_reading()
            if r is None:
                return False
            if r[0] > near:
                if time.time() - getattr(self, "_mana_false_logged", 0) > 30:
                    self._mana_false_logged = time.time()
                    self.app.log(f"Mana read low, but it's really about {r[0] * 100:.0f}% - not meditating.")
                return False
            self._wait(0.3)
        return self.running

    def mana_full(self):
        r = self.mana_reading()
        return bool(r) and r[2]

    def meditation_steps(self):
        d = self.med()
        out = d.get("out", "weapon")
        away, back = [], []
        if out in ("weapon", "both"):
            away.append((d["weapon_key"], "store_weapon"))
        if out in ("grimoire", "both"):
            away.append((d["grimoire_key"], "store_grimoire"))
        if out in ("grimoire", "both"):
            back.append((d["grimoire_key"], "draw_grimoire"))
        if out in ("weapon", "both"):
            back.append((d["weapon_key"], "draw_weapon"))
        return {"away": away, "back": back}

    def med_wait(self, name):
        d = self.med()
        v = d.get("waits", {}).get(name)
        return max(0.0, float(v if v not in (None, "") else d.get("key_delay", 1.0)))

    # The weapon and grimoire keys are switches: pressing one puts the item away OR takes it out, and
    # nothing on screen says which. So meditation checks the result instead of trusting the key presses:
    # did the mana start rising? If not, try the other combinations, and afterwards undo exactly what
    # was pressed, which puts your hands back the way they were.
    # Mana also comes back while you just stand (about 0.3% a second); meditating is about 1.7%. So it's the
    # speed that shows you're sitting, not the fact that mana goes up.
    RISE_RATE = 0.007           # mana a second that only meditating gives
    RISE_WINDOW = 7.0           # seconds to see it (mana ticks up every 3 s or so)

    def hand_keys(self):
        d = self.med()
        return [("weapon", d["weapon_key"]), ("grimoire", d["grimoire_key"])]

    def hand_orders(self):
        """Which hand keys to press before sitting, in the order to try them."""
        d = self.med()
        first = {"weapon": {"weapon"}, "grimoire": {"grimoire"}, "both": {"weapon", "grimoire"}}.get(
            d.get("out", "weapon"), {"weapon"})
        orders = [first, {"weapon", "grimoire"}, {"grimoire"}, set(), {"weapon"}]
        if d.get("hands") is not None:
            orders.insert(0, set(d["hands"]))       # what worked last time
        out = []
        for o in orders:
            if o not in out:
                out.append(o)
        return out

    def _tap(self, key, wait):
        """Press a key once Roblox is in front (so it can't go to another window), then wait."""
        while self.running and not self._focused():
            self._wait(0.5)
        if not self.running:
            return False
        with RobloxInputDriver._lock:
            self._press(key)
        return self._wait(wait)

    def _set_hands(self, pressed, want):
        """Press the hand keys that differ between `pressed` (what we've switched) and `want`."""
        for name, key in self.hand_keys():
            if (name in pressed) != (name in want):
                if not self._tap(key, self.med_wait(("store_" if name in want else "draw_") + name)):
                    return
                pressed.symmetric_difference_update({name})

    def _mana_rising(self, window=None):
        window = window or self.RISE_WINDOW
        start, end = None, time.time() + window
        need = max(0.035, self.RISE_RATE * window)
        while self.running and time.time() < end:
            r = self.mana_reading()
            if r:
                if start is None or r[0] < start:
                    start = r[0]
                if r[2] or r[0] - start >= need:
                    return True
            self._wait(0.4)
        return False

    def _sit(self, pressed):
        d = self.med()
        if self._mana_rising(3.5):                  # still sitting from before: press nothing
            return True
        for want in self.hand_orders():
            self._set_hands(pressed, want)
            # twice: if you were already sitting, the first press stood you up
            for again in (False, True):
                if not self._tap(d["key"], self.med_wait("sit")):
                    return False
                if self._mana_rising():
                    return True
            if not self.running:
                return False
            self.app.log("   mana isn't rising - trying your weapon / grimoire the other way")
        return False

    def _fill_up(self):
        """Wait, sitting, until the mana is full. Sits down again if something stood you up."""
        d = self.med()
        hard_end = time.time() + max(300.0, float(d.get("max_wait", 90) or 90))
        best, best_t, resat = 0.0, time.time(), 0
        mark = None                              # (time, mana) the speed is measured from
        while self.running and time.time() < hard_end:
            r = self.mana_reading()
            now = time.time()
            if r is None:                        # covered window or pop-up: don't count this time
                best_t, mark = now, None
            else:
                if r[2]:
                    return True
                if r[0] > best + 0.005:
                    best, best_t = r[0], now
                elif now - best_t > 4 and best >= 0.9:
                    return True
                if mark is None:
                    mark = (now, r[0])
                elif now - mark[0] >= 12:
                    if r[0] - mark[1] < self.RISE_RATE * 12 and r[0] < 0.9:
                        if resat >= 3:
                            break
                        resat += 1
                        self.app.log("   you're not meditating any more - sitting down again")
                        self._tap(d["key"], self.med_wait("sit"))
                    mark = None
            self._wait(0.4)
        r = self.mana_reading()
        return bool(r and r[0] >= 0.9)

    def meditate(self):
        d = self.med()
        self._same_slot, self._same_n = None, 0
        self.app.log("Mana low → meditating…")
        if self.anti_shake().get("enabled"):
            self.close_skill_tree()             # the meditate key does nothing with the skill tree up
        self._wait(self.med_wait("start"))
        pressed = set()
        sat = self._sit(pressed)
        full = False
        if sat:
            if pressed or d.get("hands") is None:
                d["hands"] = sorted(pressed)
                self.app.settings.save()
            busy = self.__dict__.get("_busy")
            if busy is not None:
                busy.clear()
            try:
                full = self._fill_up()
            finally:
                if busy is not None:
                    busy.set()
            if not self.running:
                return
            self._tap(d["key"], self.med_wait("stand"))
        if not self.running:
            return
        self._set_hands(pressed, set())          # put your hands back the way they were
        self._same_slot, self._same_n = None, 0
        if not sat:
            self._med_retry_at = time.time() + 90
            self.app.log("Couldn't get your character to meditate - carrying on, will try again in 90 s. "
                         "Check the Meditate key on the Meditation page.")
            return
        self.ensure_can_cast()
        self.app.log("Mana full - back to the rotation." if full else
                     "Stopped meditating before the mana was full - back to the rotation.")

    # ---- aim lock ---------------------------------------------------------
    def aim_lock(self):
        d = self.cfg["rotation"].setdefault("aim_lock", {})
        for k, v in AIM_LOCK_DEFAULT.items():
            d.setdefault(k, v)
        return d

    def _window_shot(self):
        """(picture of the Roblox window, its rect), or (None, None) while something covers it."""
        from utils import _roblox_rects
        if self.cfg.get("only_when_focused", True) and not self._focused():
            return None, None
        rects = dict(_roblox_rects())
        if not rects:
            return None, None
        rect = rects.get(getattr(self, "_roblox_hwnd", 0)) or next(iter(rects.values()))
        return self.utils.capture_screen_bgr(list(rect)), rect

    def aim_lock_remember(self):
        """Remember the view as it is now: the spot your moves aim at in it is what stays locked."""
        img, _ = self._window_shot()
        if img is None or (self.anti_shake().get("enabled") and self.in_skill_tree()):
            return False                        # never lock on to the skill tree's picture
        if getattr(self, "_lock_view", None) is None:
            self._lock_view = AimLock()
        ok = self._lock_view.remember(img)
        self._lock_last, self._lock_lost = None, 0
        return ok

    # ---- walking back to the start spot ------------------------------------
    WALK_SPEED = 190.0          # screen pixels a second of walking, in a window 991 pixels tall

    def return_home_cfg(self):
        d = self.cfg["rotation"].setdefault("return_home", {})
        for k, v in RETURN_HOME_DEFAULT.items():
            d.setdefault(k, v)
        return d

    def home_remember(self):
        """Remember where you stand now, as the place to walk back to."""
        img, _ = self._window_shot()
        if img is None:
            return False
        view = AimLock(walking=True)
        if not view.remember(img):
            return False
        self._home_view = view
        return True

    def drift(self):
        """How far the ground around your character has shifted on screen since the start view:
        (dx, dy, window height), or None when the view isn't recognised or the camera was turned."""
        view = getattr(self, "_home_view", None)
        if view is None:
            return None
        img, rect = self._window_shot()
        m = view.movement(img) if img is not None else None
        if m is None:
            return None
        h, w = rect[3] - rect[1], rect[2] - rect[0]
        cx, cy = w / 2.0, h * 0.5
        return (float(m[0, 0] * cx + m[0, 1] * cy + m[0, 2] - cx),
                float(m[1, 0] * cx + m[1, 1] * cy + m[1, 2] - cy), h)

    def _walk(self, key, seconds):
        from utils import press_key
        with RobloxInputDriver._lock:
            try:
                press_key(key, True)
                self._wait(seconds)
            finally:
                press_key(key, False)

    def return_home(self):
        """If something has moved you off your start spot, walk back with short taps, looking after each
        one. It never walks blind, and gives up as soon as a step makes things worse."""
        now = time.time()
        if now < getattr(self, "_home_next", 0):
            return
        self._home_next = now + 1.5
        if getattr(self, "_home_view", None) is None:
            if self._focused():
                if self.home_remember():
                    self.app.log("Start spot remembered.")
                else:
                    self._home_next = now + 20
                    self.app.log("Not enough to see here to remember your start spot (too dark, or mostly sky).")
            return
        d = self.drift()
        if d is None:
            self._home_misses = getattr(self, "_home_misses", 0) + 1
            if self._home_misses == 5:
                self.app.log("Can't see your start spot from here (moved too far, the camera turned, or "
                             "it got dark), so it isn't walking anywhere. Walk back and it will pick it up again.")
            return
        self._home_misses = 0
        slack = max(24.0, d[2] * 0.03)
        if max(abs(d[0]), abs(d[1])) <= slack:
            self._home_next = now + 3.0          # still there: look less often, it costs some CPU
            return
        slack *= 0.65                            # once it does walk, get properly close
        self._wait(0.35)                         # a second look, so a screen shake never makes it walk
        again = self.drift()
        if again is None or abs(again[0] - d[0]) > slack or abs(again[1] - d[1]) > slack:
            self._home_next = time.time() + 0.3
            return
        d, stalls = again, 0
        self.app.log("You were moved - walking back to your start spot.")
        for _ in range(10):
            dx, dy, h = d
            if not self.running or not self._focused():
                return
            if abs(dy) >= abs(dx):
                key, amount = ("s" if dy > 0 else "w"), abs(dy)
            else:
                key, amount = ("d" if dx > 0 else "a"), abs(dx)
            speed = self.WALK_SPEED * h / 991.0
            self._walk(key, max(0.06, min(0.25, 0.8 * amount / speed)))
            self._wait(0.45)
            new = self.drift() or (self._wait(0.5) and self.drift())
            if not new:
                break
            if np.hypot(new[0] - d[0], new[1] - d[1]) > speed * 0.25 * 2 + 30:
                break                            # a jump no tap could cause: don't trust the reading
            if abs(new[0] - d[0] if key in "ws" else new[1] - d[1]) > 45.0 * h / 991.0:
                break                            # it "moved" sideways of the key pressed: a false reading
            before, after = np.hypot(d[0], d[1]), np.hypot(new[0], new[1])
            d = new
            if max(abs(d[0]), abs(d[1])) <= slack:
                self.app.log("Back on your start spot.")
                self._home_next = time.time() + 1.5
                return
            stalls = stalls + 1 if after > before - 6 else 0
            if after > before + 25 or stalls >= 2:
                break
        self._home_next = time.time() + 30
        self.app.log("Couldn't get back to the start spot (something in the way, or out of sight). Trying again "
                     "in 30 s.")

    def locked_point(self, x, y, settle=0.0):
        """Screen point to use so the cast lands where (x, y) was when the view was remembered. With
        `settle`, waits up to that long for the shaking to stop. (x, y) unchanged if it can't tell."""
        lock = getattr(self, "_lock_view", None)
        if lock is None or lock.ref is None:
            return x, y
        end, previous, point = time.time() + settle, None, None
        while True:
            img, rect = self._window_shot()
            matrix = lock.movement(img) if img is not None else None
            if matrix is not None:
                size = (rect[2] - rect[0], rect[3] - rect[1])
                px, py = lock.moved_point(matrix, x - rect[0], y - rect[1], size)
                point = (px + rect[0], py + rect[1])
                if previous and abs(point[0] - previous[0]) <= 4 and abs(point[1] - previous[1]) <= 4:
                    break                                   # two looks agree: the screen is still
                previous = point
            if time.time() >= end or not self.running and settle:
                break
            self._wait(0.05)
        if point is not None:
            self._lock_last, self._lock_lost = (time.time(), point[0] - x, point[1] - y), 0
            return point
        last = getattr(self, "_lock_last", None)
        if last and time.time() - last[0] < 3.0:          # hidden by a flash for a moment
            return x + last[1], y + last[2]
        self._lock_lost = getattr(self, "_lock_lost", 0) + 1
        if self._lock_lost == 1:
            self._lock_lost_since = time.time()
        elif (self._lock_lost >= 4 and time.time() - self._lock_lost_since >= 8.0
              and not self.return_home_cfg()["enabled"] and self.aim_lock_remember()):
            # gone for good (a dash or a door carried you off): hold the shake steady from here instead
            self.app.log("Aim lock: your character was moved, so your old spot can't be found. Locked on to "
                         "the new view - if the aim is off now, aim again and press Start.")
        return x, y

    def _cast(self, m):
        with RobloxInputDriver._lock:
            x, y = m["x"], m["y"]
            locked = m["mouse_mode"] in ("move", "click") and self.aim_lock()["enabled"]
            if locked:
                view = getattr(self, "_lock_view", None)
                if view is None or view.ref is None:
                    if self.aim_lock_remember():
                        self.app.log("Aim lock: locked on to your view.")
                    elif time.time() - getattr(self, "_lock_logged", 0) > 30:
                        self._lock_logged = time.time()
                        self.app.log("Aim lock: not enough scenery in view to lock on to - aiming as usual.")
                x, y = self.locked_point(x, y, float(self.aim_lock().get("settle", 1.0) or 0))
            self._aim(m["mouse_mode"], x, y, 0)
            self._wait(float(m.get("delay_before") or 0))
            self._press(m["key"])
            if locked and self.migrate_click(m).get("click"):
                # the click is what fires the move, so look once more right before it
                time.sleep(max(0.0, float(m.get("m1_delay", 0.3) or 0) - 0.15))
                RobloxInputDriver.move_to(*self.locked_point(m["x"], m["y"]))
                time.sleep(0.08)
                self._click(m.get("click_btn", "m2"))
                time.sleep(max(0.0, float(m.get("after_click", 0.1) or 0)))
            else:
                self._m1_after(m)
            self._cast_ended = time.time()

    def _test_move(self):
        """(slot, move) of a ready move with a picture, to prove that casting works."""
        moves = list(enumerate(self.moves(), start=1))
        slots = {i for i, m in moves if m["enabled"] and m["key"] and self.has_template(i)}
        scores = self.read_slots(slots) if slots else {}
        for i, m in moves:
            if i in slots and scores.get(i) is not None and scores[i] >= self.slot_threshold(i):
                return i, m
        return None

    def _casts(self, slot, m):
        self._cast(m)
        self._wait(max(float(m.get("delay_after") or 0), float(self.cfg["rotation"]["cast_delay"])) + 0.4)
        score = self.read_slots({slot}).get(slot)
        return score is not None and score < self.slot_threshold(slot)

    def ensure_can_cast(self):
        """After meditating (or when a move keeps failing): cast one move, and if nothing happens, switch
        the grimoire / weapon until it does. Returns False only if nothing helped."""
        pick = self._test_move()
        if pick is None:
            self.app.log("Couldn't test casting: none of your move pictures match the hotbar. Pick the loadout "
                         "for the magic you're using, or take the pictures again (Moves page).")
            return True                                  # nothing to check with
        slot, m = pick
        if self._casts(slot, m):
            self.cast_count[slot] = self.cast_count.get(slot, 0) + 1
            self.last_cast[slot] = time.time()
            return True
        pressed = set()
        for want in ({"grimoire"}, {"grimoire", "weapon"}, {"weapon"}):
            self.app.log("   moves aren't casting - switching your grimoire / weapon")
            self._set_hands(pressed, want)
            if not self.running:
                return False
            if self._casts(slot, m):
                self.cast_count[slot] = self.cast_count.get(slot, 0) + 1
                self.last_cast[slot] = time.time()
                return True
        self._set_hands(pressed, set())
        self.app.log("Moves still don't cast. In Scarlet Awakening (vampire) form normal spells can't be used - "
                     "press it again to leave the form.")
        return False

    def stuck_check(self, slot):
        d = self.med()
        limit = int(float(d.get("stuck_after", 20) or 0))
        if not d.get("enabled") or limit <= 0:
            return
        if slot != getattr(self, "_same_slot", None):
            self._same_slot, self._same_n = slot, 0
        self._same_n += 1
        if self._same_n < limit:
            return
        self._same_n = 0
        self.app.log(f"Same move {limit} times in a row - checking your grimoire / weapon.")
        if not self.ensure_can_cast() and self.running:
            # last thing: you may still be sitting
            self._tap(d["key"], self.med_wait("stand"))

    def pick_move(self, scores):
        best = None
        for slot, m in enumerate(self.moves(), start=1):
            if not m["enabled"] or not m["key"]:
                continue
            if not self.is_ready(slot, m, scores):
                continue
            if best is None or int(m["priority"]) < int(best[1]["priority"]):
                best = (slot, m)
        return best

    def timer_due_in(self, kind):
        d, last, unit = {"anti_shake": (self.anti_shake(), "_last_shake", 1),
                         "mana_skin": (self.mana_skin(), "_last_mana_skin", 1),
                         "reset_lag": (self.reset_lag(), "_last_reset_lag", 60)}[kind]
        if not self.running or not d.get("enabled"):
            return None
        default = 30 if kind == "anti_shake" else 0
        every = max(1.0, float(d.get("every") or default)) * unit
        since = getattr(self, last, 0)
        if not since:
            return every
        return max(0.0, every - (time.time() - since))

    def _rotation_loop(self):
        self.cast_count, self.last_cast, self._still = {}, {}, {}
        self._same_slot = None
        self._target_state = "waiting"
        if self.target_on() and getattr(self, "_watcher", None) is None:
            self._watcher = self.make_watcher()
            self._watcher.start()
        if self.target_on():
            self.app.log(f"Target on: waiting for '{self.target().get('creature')}' - nothing is cast until it's seen.")
        while self.running:
            try:
                rot = self.cfg["rotation"]
                if not self._focused() or getattr(self, "_union_first", False):
                    self._wait(0.3); continue
                if (self.med()["enabled"] and time.time() >= getattr(self, "_med_retry_at", 0)
                        and self.mana_empty() and self.mana_really_low()):
                    self._meditating = True
                    try:
                        self._sequence(self.meditate)
                    finally:
                        self._meditating = False
                    continue
                for d, last, run in ((self.mana_skin(), "_last_mana_skin", self.do_mana_skin),
                                     (self.reset_lag(), "_last_reset_lag", self.do_reset_lag)):
                    every = max(1.0, float(d.get("every") or 0)) * (60 if run == self.do_reset_lag else 1)
                    if d.get("enabled"):
                        if not getattr(self, last, 0):
                            setattr(self, last, time.time())
                        elif time.time() - getattr(self, last) >= every:
                            self._sequence(run)
                sh = self.anti_shake()
                if sh["enabled"]:
                    if not getattr(self, "_last_shake", 0):
                        self._last_shake = time.time()
                    elif time.time() - self._last_shake >= max(1.0, float(sh.get("every", 30) or 30)):
                        self._sequence(self.do_anti_shake)
                        continue
                if self.popup_up():
                    if not getattr(self, "_popup_wait_logged", False):
                        self.app.log("A pop up is on screen - waiting for it to be clicked before casting.")
                        self._popup_wait_logged = True
                    self._same_slot, self._same_n = None, 0
                    self._wait(0.2)
                    continue
                self._popup_wait_logged = False
                if getattr(self, "_union_pressing", False):
                    self._wait(0.1); continue
                if self.leave_skill_tree():
                    continue
                if self.target_on() and getattr(self, "_watcher", None) is not None and not self._target_step():
                    self._same_slot, self._same_n = None, 0
                    continue
                if self.return_home_cfg()["enabled"]:
                    self._sequence(self.return_home)
                watched = {i for i, mv in enumerate(self.moves(), start=1) if mv["enabled"] and mv["key"]}
                pick = self.pick_move(self.read_slots(watched))
                if not pick:
                    # nothing ready: look less often, so a slow PC isn't kept busy by the waiting
                    self._wait(max(float(rot["tick"]), 0.2)); continue
                slot, m = pick
                self._sequence(self.stuck_check, slot)
                for n in range(max(1, int(m["repeat"]))):
                    if not self.running:
                        return
                    self._cast(m)
                    if n < int(m["repeat"]) - 1:
                        self._wait(max(0.05, float(m.get("repeat_delay") or 0.15)))
                self._wait(max(float(m.get("delay_after") or 0), float(rot["cast_delay"])))
                score = self.read_slots({slot}).get(slot)
                if score is not None and score >= self.slot_threshold(slot):
                    self.app.log(f"{m['name'] or 'Slot ' + str(slot)}: still ready, retrying")
                    continue
                self.last_cast[slot] = time.time()
                self._same_slot, self._same_n = None, 0
                self.cast_count[slot] = self.cast_count.get(slot, 0) + 1
                self.app.log(f"Cast {m['name'] or 'slot ' + str(slot)} [{m['key']}]")
            except Exception as e:
                if time.time() - getattr(self, "_error_logged", 0) > 10:
                    self._error_logged = time.time()
                    self.app.log(f"Rotation error: {e}")
                self._wait(0.5)

    def _hook_combos(self):
        self._unhook_combos()
        for combo in self.cfg["combos"]["list"]:
            trig = (combo.get("trigger") or "").strip().lower()
            if not trig or not combo.get("enabled", True) or not combo.get("steps"):
                continue
            try:
                from utils import on_key
                h = on_key(trig, lambda e, c=combo: self._fire_combo(c),
                           suppress=not combo.get("passthrough", True))
                self._combo_hooks.append(h)
            except Exception as e:
                self.app.log(f"Combo hook error ({trig}): {e}")

    def _unhook_combos(self):
        from utils import remove_key
        for h in self._combo_hooks:
            remove_key(h)
        self._combo_hooks = []

    def _fire_combo(self, combo):
        if not self.running or not self._combo_busy.acquire(blocking=False):
            return
        threading.Thread(target=self._run_combo, args=(combo,), daemon=True).start()

    def _run_combo(self, combo):
        try:
            trig = (combo.get("trigger") or "").strip().lower()
            if not self._focused():
                self.app.log(f"Combo [{trig}]: skipped — Roblox isn't the focused window")
                return
            end = time.time() + 1.0
            while self.running and time.time() < end and keyboard.is_pressed(trig):
                time.sleep(0.01)
            time.sleep(0.03)
            self.play_steps(combo.get("steps", []), f"Combo [{trig}]")
        except Exception as e:
            self.app.log(f"Combo error: {e}")
        finally:
            time.sleep(0.05)
            self._combo_busy.release()

    @staticmethod
    def _norm(s):
        return "".join(ch for ch in s.lower() if ch.isalnum())

    def items_region(self):
        r = self.cfg["items"]["region"]
        return r if r[2] > r[0] and r[3] > r[1] else None

    def match_items(self, texts):
        hits = []
        for item in self.cfg["items"]["list"]:
            name = self._norm(item.get("name", ""))
            if not name or not item.get("key") or not item.get("enabled", True):
                continue
            for t in texts:
                t = self._norm(t)
                if name in t or difflib.SequenceMatcher(None, name, t).ratio() >= 0.8 or \
                        any(difflib.SequenceMatcher(None, name, t[i:i + len(name)]).ratio() >= 0.8
                            for i in range(0, max(1, len(t) - len(name) + 1))):
                    hits.append(item); break
        return hits

    def read_items(self):
        region = self.items_region()
        if not region:
            return []
        small = self.utils.capture_screen_bgr(region)
        prev = getattr(self, "_items_prev", None)
        if (prev is not None and small is not None and prev[0] is not None and prev[0].shape == small.shape
                and time.time() - prev[2] < 2.0 and float(cv2.absdiff(prev[0], small).mean()) < 2.0):
            return prev[1]
        res = self.utils.get_text_from_region(region)
        if self.utils.ocr_reader is False:
            self.app.log(self.utils.ocr_error or "Text reading (OCR) couldn't start.")
        texts = [text for _, text, conf in res if conf > 0.4]
        self._items_prev = (small, texts, time.time())
        return texts

    def _items_loop(self):
        showing, last_used = set(), {}
        while self.running:
            try:
                if not self._focused() or getattr(self, "_union_first", False):
                    self._wait(0.3); continue
                self._wait_not_busy()
                hits = self.match_items(self.read_items())
                now = {id(i) for i in hits}
                for item in hits:
                    cd = float(item.get("cooldown") or 0)
                    if id(item) not in showing and time.time() - last_used.get(id(item), 0) >= cd:
                        self.use_item(item)
                        last_used[id(item)] = time.time()
                showing = now
                self._wait(0.05)
            except Exception as e:
                self.app.log(f"Items error: {e}")
                self._wait(0.5)
