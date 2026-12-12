"""Dashboard, Detection and Clovers pages, Training/Study Again variant rows, Personalize / About.

Threading rule for everything here: Tk widgets are only touched on the main thread. Workers put
(callback, result) on ``self._ui_q``; the main-thread pump (every 100 ms) runs them. Log lines from
workers are queued the same way and drawn in batches.
"""
from __future__ import annotations

import collections
import os
import queue
import threading
import time

import customtkinter as ctk

from ui_style import FONT, CARD, help_box, fast_scroll_frame

GREEN, GREEN_H, GOLD, DIM, BAD, OK = "#1c8f52", "#16743f", "#e6b84f", "#a39d86", "#f08a7e", "#7ee0a6"


# --------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------

class ImageCache:
    """CTkImage per (path, mtime, size) so rebuilding a card doesn't reload pictures from disk."""

    def __init__(self, limit=64):
        self._d = collections.OrderedDict()
        self.limit = limit

    def get(self, path, max_w, max_h):
        try:
            mt = os.path.getmtime(path)
        except OSError:
            return None
        key = (path, mt, max_w, max_h)
        hit = self._d.get(key)
        if hit is not None:
            self._d.move_to_end(key)
            return hit
        try:
            from PIL import Image
            pic = Image.open(path).convert("RGB")
            pic.load()
        except Exception:
            return None
        img = self.from_pil(pic, max_w, max_h)
        self._d[key] = img
        while len(self._d) > self.limit:
            self._d.popitem(last=False)
        return img

    @staticmethod
    def from_pil(pic, max_w, max_h):
        w, h = pic.size
        s = min(max_w / max(1, w), max_h / max(1, h), 2.0)
        return ctk.CTkImage(light_image=pic, dark_image=pic, size=(max(1, int(w * s)), max(1, int(h * s))))

    @staticmethod
    def from_bgr(img, max_w, max_h):
        from PIL import Image
        return ImageCache.from_pil(Image.fromarray(img[:, :, ::-1].copy()), max_w, max_h)


IMAGES = ImageCache()


def _btn(parent, text, cmd, width=130, primary=True, **kw):
    return ctk.CTkButton(parent, text=text, width=width, height=28, command=cmd, font=(FONT, 12, "bold"),
                         fg_color=GREEN if primary else "#34463d", hover_color=GREEN_H if primary else "#2a3a33", **kw)


def _card(parent, title, hint=None):
    card = ctk.CTkFrame(parent, **CARD)
    card.pack(fill="x", padx=8, pady=4)
    t = ctk.CTkLabel(card, text=title, font=(FONT, 13, "bold"), anchor="w")
    t.pack(anchor="w", padx=8, pady=(6, 2))
    if hint:
        help_box(card, hint, t)
    return card


def _fmt_secs(s):
    s = int(max(0, s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


# --------------------------------------------------------------------------------------------------
# mixin
# --------------------------------------------------------------------------------------------------

class DetectionPages:

    # ---- main-thread pump: batched log lines, worker results, dashboard refresh ----
    def start_ui_pump(self):
        self._ui_q = queue.Queue()
        self._log_q = collections.deque()
        self._bg_running = set()
        self._last_dash = 0.0
        self._pump_id = None
        self._pump()

    def stop_ui_pump(self):
        pid = getattr(self, "_pump_id", None)
        if pid is not None:
            try:
                self.root.after_cancel(pid)
            except Exception:
                pass
        self._pump_id = None

    def _pump(self):
        try:
            if not self.root.winfo_exists():
                return
            self._drain_logs()
            for _ in range(20):
                try:
                    fn, res = self._ui_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(res)
                except Exception as e:
                    print(f"UI update error: {e}")
            now = time.monotonic()
            if now - self._last_dash >= 0.3:
                self._last_dash = now
                self._refresh_dashboard()
                self._refresh_capture_status()
        except Exception as e:
            print(f"UI pump: {e}")
        try:
            self._pump_id = self.root.after(100, self._pump)
        except Exception:
            self._pump_id = None

    def queue_log(self, msg, hold=0):
        q = getattr(self, "_log_q", None)
        if q is None:
            return False
        q.append((msg, hold))
        return True

    def _drain_logs(self):
        q = getattr(self, "_log_q", None)
        if not q:
            return
        batch = []
        while q and len(batch) < 200:
            batch.append(q.popleft())
        for msg, hold in batch:
            self._log_main(msg, hold)

    def on_macro_status(self, info):
        """Called from the macro thread: just remember it (the pump draws it)."""
        self._status_info = info

    def run_bg(self, key, fn, done=None, busy_msg=None):
        """Run ``fn()`` in a worker; ``done(result)`` later on the main thread. One task per key."""
        if key in self._bg_running:
            if busy_msg:
                self.log(busy_msg)
            return False
        self._bg_running.add(key)

        def work():
            try:
                res = fn()
            except Exception as e:
                import traceback
                traceback.print_exc()
                res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
            finally:
                self._bg_running.discard(key)
            if done:
                self._ui_q.put((done, res))
        threading.Thread(target=work, name=f"bg-{key}", daemon=True).start()
        return True

    # ---- dashboard (Library main page) ----
    def build_dashboard(self, tab):
        grid = ctk.CTkFrame(tab, fg_color="transparent")
        grid.pack(fill="x", padx=13, pady=(0, 6))
        tiles = (("spell", "Spell"), ("score", "Score / time"), ("clovers", "Clovers"), ("rounds", "Rounds"))
        for col, (key, label) in enumerate(tiles):
            tile = ctk.CTkFrame(grid, fg_color="#15201b", border_color="#2a3a33", border_width=1, corner_radius=8)
            tile.grid(row=0, column=col, sticky="nsew", padx=3)
            ctk.CTkLabel(tile, text=label.upper(), font=(FONT, 10, "bold"), text_color=DIM, anchor="w",
                         height=16).pack(fill="x", padx=9, pady=(6, 0))
            v = ctk.CTkLabel(tile, text="-", font=(FONT, 12, "bold"), text_color="#f3ecd8", anchor="nw",
                             justify="left", wraplength=96, width=1, height=36)
            v.pack(fill="x", padx=9, pady=(1, 6))
            self._dash[key] = v
        grid.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="tile")

        box = ctk.CTkFrame(tab, fg_color="#15201b", border_color="#2a3a33", border_width=1, corner_radius=10)
        box.pack(fill="x", padx=16, pady=(0, 8))
        head = ctk.CTkFrame(box, fg_color="transparent")
        head.pack(fill="x", padx=12, pady=(8, 2))
        ctk.CTkLabel(head, text="Training, in this order", font=(FONT, 12, "bold"), height=18).pack(side="left")
        ctk.CTkButton(head, text="Change", width=64, height=22, font=(FONT, 11), fg_color="#34463d",
                      hover_color="#2a3a33", command=lambda: self.tabview.set("Setup")).pack(side="right")
        self._train_box = ctk.CTkFrame(box, fg_color="transparent")
        self._train_box.pack(fill="x", padx=12, pady=(0, 8))
        self._train_rows, self._train_shown = [], None
        self._refresh_training()

    def training_list(self):
        """[(spell name, status)] of the ticked moves. status: "now", "done" or "next"."""
        lg = self.logic
        flags = lg.train_flags()
        names = lg.memory.names(lg.move_names())
        maxed = getattr(lg, "_maxed_this_run", set())
        running = bool(getattr(lg, "running", False))
        out = []
        for i, on in enumerate(flags):
            if not on:
                continue
            name = names.get(i, "")
            if sum(ch.isalpha() for ch in name) < 4:
                name = f"Move {i + 1}"
            was_maxed = not running and name in lg.memory.maxed_names()
            status = "done" if i in maxed or was_maxed else "now" if running and i == lg.current_move_idx else "next"
            out.append((name, status))
        return out

    def _refresh_training(self):
        if getattr(self, "_train_box", None) is None:
            return
        try:
            rows = self.training_list()
            if rows == self._train_shown or not self._train_box.winfo_exists():
                return
            self._train_shown = rows
            words = {"now": ("Training now", OK), "done": ("Maxed ✓", GOLD), "next": ("Waiting", DIM)}
            shown = rows[:5]
            if len(rows) > len(shown):
                shown[-1] = (f"and {len(rows) - 4} more", "next")
            if not shown:
                shown = [("No moves ticked yet - press Change.", "next")]
            while len(self._train_rows) < len(shown):
                row = ctk.CTkFrame(self._train_box, fg_color="transparent")
                name = ctk.CTkLabel(row, text="", font=(FONT, 12), anchor="w", height=20)
                name.pack(side="left")
                state = ctk.CTkLabel(row, text="", font=(FONT, 11, "bold"), anchor="e", height=20)
                state.pack(side="right")
                self._train_rows.append((row, name, state))
            for k, (row, name, state) in enumerate(self._train_rows):
                if k >= len(shown):
                    row.pack_forget()
                    continue
                text, color = words[shown[k][1]]
                name.configure(text=shown[k][0])
                state.configure(text=text if rows else "", text_color=color)
                if not row.winfo_manager():
                    row.pack(fill="x")
        except Exception as e:
            print(f"Training list: {e}")

    def _set_dash(self, key, text, color=None):
        lbl = getattr(self, "_dash", {}).get(key)
        if lbl is None:
            return
        val = (text, color)
        if self._dash_shown.get(key) == val:
            return
        self._dash_shown[key] = val
        try:
            lbl.configure(text=text, **({"text_color": color} if color else {}))
        except Exception:
            pass

    def _refresh_dashboard(self):
        if not getattr(self, "_dash", None):
            return
        lg = self.logic
        st = dict(getattr(lg, "status", {}) or {})
        running = bool(getattr(lg, "running", False))
        state = st.get("state") or ("Stopped" if not running else "-")
        detail = st.get("state_detail") or ""
        if not running and state == "Stopped":
            state, detail = ("Ready" if not st.get("state") else "Stopped"), ""
        self._refresh_training()
        color = {"Playing minigame": OK, "Paused": GOLD, "Detection error": BAD, "Stopped": DIM}.get(state)
        self._set_dash("state", state + (f" - {detail}" if detail and state != "Playing minigame" else ""), color)
        self._set_dash("spell", st.get("spell") or (lg.move_label(lg.current_move_idx)
                                                    if hasattr(lg, "move_label") and running else "-"))
        sc, secs = st.get("score"), st.get("seconds_left")
        self._set_dash("score", (f"{sc[0]} / {sc[1]}" if sc else "-") + (f"\n{secs} s left" if secs is not None else ""))
        ses = st.get("session") or getattr(lg, "session", {}) or {}
        playing = st.get("phase") == "playing"
        cl = (st.get("clicks") or {}) if playing else ses
        g, s, b = cl.get("gold", 0), cl.get("silver", 0), cl.get("bronze", 0)
        total = g + s + b if playing else ses.get("clicks", 0)
        self._set_dash("clovers", f"{total} {'this round' if playing else 'clicked'}\nG{g}  S{s}  B{b}")
        started = ses.get("started")
        self._set_dash("rounds", f"{ses.get('rounds', 0)} played" + (f"\n{_fmt_secs(time.time() - started)}"
                                                                    if started and running else ""))

    # ---- Detection page ----
    def setup_detection_tab(self):
        page = fast_scroll_frame(self.tabview.tab("Detection"), padx=4, pady=4)
        card = _card(page, "Test Current Minigame",
                     "Looks at the Roblox window once and shows what every detector sees: black bars, score panel, "
                     "Close button, the score / timer it reads, the results screen, and every clover with its "
                     "confidence (red = rejected, with the reason). It never clicks or presses anything. "
                     "The picture is also saved in data/debug.")
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=(2, 4))
        _btn(row, "Test Current Minigame", self.test_current_minigame, width=190).pack(side="left")
        _btn(row, "Open debug folder", self._open_debug_folder, width=140, primary=False).pack(side="left", padx=6)
        self._det_text = ctk.CTkLabel(card, text="", font=(FONT, 12), justify="left", anchor="w", wraplength=560)
        self._det_text.pack(fill="x", padx=10, pady=(0, 2))
        self._det_img = ctk.CTkLabel(card, text="")
        self._det_img.pack(padx=8, pady=(0, 8))

        card = _card(page, "Screen capture",
                     "Auto uses the normal screen copy and only switches to the compatibility copy (PrintWindow) when "
                     "the normal one keeps giving black pictures of the whole Roblox window - then it checks every "
                     "10 s and switches back as soon as it works. Compatibility capture can make the game flicker; "
                     "use it only if Standard shows black.")
        import capture
        seg = ctk.CTkSegmentedButton(card, values=["Auto", "Standard", "Compatibility"], font=(FONT, 12, "bold"),
                                     command=self._set_capture_mode)
        seg.set({"auto": "Auto", "screen": "Standard", "window": "Compatibility"}[capture.CAPTURE.mode])
        seg.pack(fill="x", padx=8, pady=(2, 4))
        self._cap_lbl = ctk.CTkLabel(card, text="", font=(FONT, 12), justify="left", anchor="w", wraplength=560)
        self._cap_lbl.pack(fill="x", padx=10, pady=(0, 6))

        card = _card(page, "Speed and load",
                     "Scan rate = pictures per second while a minigame runs (30 is plenty; lower it on a slow PC). "
                     "Low-impact mode: 15 per second, slower text reading, no badge over the game.")
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=(2, 2))
        ctk.CTkLabel(row, text="Scan rate", font=(FONT, 12)).pack(side="left")
        fps = ctk.CTkOptionMenu(row, values=["15", "20", "30", "45", "60"], width=70, height=26,
                                command=lambda v: self.settings.set("scan_fps", int(v)))
        fps.set(str(int(self.settings.get("scan_fps", 30) or 30)))
        fps.pack(side="left", padx=6)
        ctk.CTkLabel(row, text="per second", font=(FONT, 12), text_color=DIM).pack(side="left")
        low = ctk.CTkSwitch(card, text="Low-impact mode", font=(FONT, 12, "bold"),
                            command=lambda: self.settings.set("low_impact_mode", bool(low.get())))
        if self.settings.get("low_impact_mode"):
            low.select()
        low.pack(anchor="w", padx=10, pady=(2, 8))

        card = _card(page, "Report a problem",
                     "Saves a zip with the log, your settings (private fields removed), system info and the latest "
                     "debug pictures, to send with a bug report.")
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=(2, 8))
        _btn(row, "Export Debug Report", self.export_debug_report, width=170).pack(side="left")
        _btn(row, "Open log", self.open_log, width=100, primary=False).pack(side="left", padx=6)

    def _set_capture_mode(self, label):
        import capture
        mode = {"Auto": "auto", "Standard": "screen", "Compatibility": "window"}[label]
        self.settings.set("capture_mode", mode)
        capture.CAPTURE.set_mode(mode)

    def _refresh_capture_status(self):
        lbl = getattr(self, "_cap_lbl", None)
        if lbl is None:
            return
        try:
            if self.tabview.get() != "Detection":
                return
            import capture
            st = capture.CAPTURE.status()
            last = st["switches"][-1][1] if st["switches"] else "no switch so far"
            text = (f"Using: {st['backend']} capture ({st['label']})   latency {st['latency_ms']:.1f} ms\n"
                    f"Bad pictures in the last minute: {st['invalid_60s']}   compatibility pictures taken: "
                    f"{st['compat_calls']}\nLast change: {last}")
            if getattr(self, "_cap_text", None) != text:
                self._cap_text = text
                lbl.configure(text=text)
        except Exception:
            pass

    def test_current_minigame(self):
        if not hasattr(self.logic, "test_current_minigame"):
            return
        self._det_text.configure(text="Looking at the Roblox window... (no clicks)", text_color=DIM)
        self.run_bg("diagnose", self.logic.test_current_minigame, self._show_diagnosis,
                    busy_msg="The test is already running.")

    def _show_diagnosis(self, out):
        if not out or not out.get("ok"):
            self._det_text.configure(text=f"Test failed: {(out or {}).get('why', 'unknown')}", text_color=BAD)
            return
        res = out["result"]
        lines = [f"{res.state.upper()}  ({res.confidence:.2f})" + (f" - {res.reason}" if res.reason else "")]
        for n, s in res.signals.items():
            lines.append(f"{'✓' if s.present else '·'} {n}: {s.detail}")
        if out.get("results"):
            lines.append("Results screen: " + ", ".join(f"{h['variant']['name']} {h['score']:.2f}"
                                                         for h in out["results"].values()))
        cl = out.get("clovers")
        if cl is not None:
            lines.append(f"Clovers: {len(cl.accepted)} found, {len(cl.rejected)} rejected")
        t = out["timing"]
        lines.append(f"Timing: capture {t['capture']:.0f} ms, detector {t['detect']:.0f} ms, OCR {t['ocr']:.0f} ms, "
                     f"clovers {t['clovers']:.0f} ms")
        color = OK if res.state == "active" else (GOLD if res.state in ("uncertain", "results") else DIM)
        self._det_text.configure(text="\n".join(lines), text_color=color)
        try:
            img = ImageCache.from_bgr(out["preview"], 560, 320)
            self._det_img.configure(image=img)
            self._det_img._keep = img
        except Exception as e:
            print(f"preview: {e}")

    def _open_debug_folder(self):
        from settings import get_base_path
        d = os.path.join(get_base_path(), "debug")
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)
        except Exception:
            pass

    def export_debug_report(self):
        from tkinter import filedialog, messagebox
        import report
        from settings import SpatialSettings
        name = time.strftime("Clover_Macro_debug_report_%Y-%m-%d_%H%M.zip")
        path = filedialog.asksaveasfilename(parent=self.root, title="Save debug report", initialfile=name,
                                            defaultextension=".zip", filetypes=[("Zip file", "*.zip")],
                                            initialdir=os.path.join(os.path.expanduser("~"), "Desktop"))
        if not path:
            return
        try:
            from main import VERSION
        except Exception:
            VERSION = "?"
        try:
            put = report.save_report(path, SpatialSettings().settings, VERSION)
        except Exception as e:
            messagebox.showerror("Debug report", f"Couldn't save it: {e}", parent=self.root)
            return
        messagebox.showinfo("Debug report", "Saved: " + path + "\n\nIt has: " + ", ".join(put), parent=self.root)

    # ---- Clovers page (calibration) ----
    def setup_clovers_tab(self):
        import clover_detector as cd
        page = fast_scroll_frame(self.tabview.tab("Clovers"), padx=4, pady=4)
        vis = self.settings.settings.setdefault("clover_vision", {})
        card = _card(page, "Clover types",
                     "Turn types on or off and capture a few examples of each (with a minigame on screen: press "
                     "Capture, then click the clover). Examples make recognition stricter about what a clover "
                     "looks like. Priority: gold first, then silver, then bronze.")
        self._example_lbls = {}
        for t in cd.TYPES:
            row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=2)
            var = ctk.BooleanVar(value=bool((vis.get("enabled") or {}).get(t, True)))
            ctk.CTkCheckBox(row, text=t.capitalize(), variable=var, width=90, font=(FONT, 12, "bold"),
                            command=lambda t=t, v=var: self._set_vision("enabled", {
                                **(self.settings.settings["clover_vision"].get("enabled") or {}), t: bool(v.get())})
                            ).pack(side="left")
            rgb = (self.settings.get("clover_colors") or {}).get(t) or cd.DEFAULT_COLORS[t]
            ctk.CTkLabel(row, text="", width=22, height=18, corner_radius=4,
                         fg_color="#%02x%02x%02x" % tuple(int(c) for c in rgb[:3])).pack(side="left", padx=4)
            _btn(row, "Capture example", lambda t=t: self.capture_clover_example(t), width=120).pack(side="left", padx=4)
            _btn(row, "Clear", lambda t=t: self.clear_clover_examples(t), width=60, primary=False).pack(side="left")
            lbl = ctk.CTkLabel(row, text="", font=(FONT, 12), text_color=DIM)
            lbl.pack(side="left", padx=6)
            self._example_lbls[t] = lbl
        self._show_example_counts()

        card = _card(page, "Sensitivity",
                     "Colour sensitivity: higher finds faded / shaded clovers, lower avoids look-alike colours. "
                     "Minimum confidence: how sure the shape check must be before clicking (default 0.62). "
                     "Clover sizes are a share of the Roblox window height (defaults 0.035 and 0.14).")
        self._slider(card, "Colour sensitivity", "sensitivity", 0.0, 1.0, 0.5)
        self._slider(card, "Minimum confidence", "min_confidence", 0.40, 0.90, 0.62)
        self._slider(card, "Smallest clover size", "min_size", 0.015, 0.08, 0.035)
        self._slider(card, "Largest clover size", "max_size", 0.08, 0.30, 0.14)
        pr = ctk.CTkFrame(card, fg_color="transparent"); pr.pack(fill="x", padx=8, pady=(2, 6))
        ctk.CTkLabel(pr, text="Priority", font=(FONT, 12)).pack(side="left")
        orders = ["gold > silver > bronze", "gold > bronze > silver", "silver > gold > bronze",
                  "bronze > silver > gold"]
        om = ctk.CTkOptionMenu(pr, values=orders, width=200, height=26,
                               command=lambda v: self._set_vision("priority", [x.strip() for x in v.split(">")]))
        cur = " > ".join(vis.get("priority") or cd.TYPES)
        om.set(cur if cur in orders else orders[0])
        om.pack(side="left", padx=6)

        card = _card(page, "Preview and test",
                     "Preview = the live recognition on one picture of the Roblox window: blue = playable area, grey = "
                     "minigame UI that's never clicked, boxes = clovers (red = rejected and why). Nothing is clicked. "
                     "Auto-detect colours reads the clovers on screen now and stores their colours.")
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=(2, 4))
        _btn(row, "Preview / Test", self.preview_clovers, width=130).pack(side="left")
        _btn(row, "Auto-detect colours", self.auto_detect_clover_colors, width=150, primary=False).pack(side="left", padx=6)
        _btn(row, "Reset", self.reset_clover_vision, width=70, primary=False).pack(side="left")
        self._clv_text = ctk.CTkLabel(card, text="", font=(FONT, 12), justify="left", anchor="w", wraplength=560)
        self._clv_text.pack(fill="x", padx=10)
        self._clv_img = ctk.CTkLabel(card, text="")
        self._clv_img.pack(padx=8, pady=(0, 8))

    def _slider(self, card, text, key, lo, hi, default):
        vis = self.settings.settings.setdefault("clover_vision", {})
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=1)
        ctk.CTkLabel(row, text=text, font=(FONT, 12), width=190, anchor="w", wraplength=185,
                     justify="left").pack(side="left")
        val = ctk.CTkLabel(row, text="", font=(FONT, 12, "bold"), width=44)

        def changed(v):
            v = round(float(v), 3)
            val.configure(text=f"{v:.3f}" if v < 0.1 else f"{v:.2f}")
            self._set_vision(key, v)
        s = ctk.CTkSlider(row, from_=lo, to=hi, number_of_steps=50, width=140, command=changed)
        s.set(float(vis.get(key, default)))
        s.pack(side="left", padx=4)
        cur = float(vis.get(key, default))
        val.configure(text=f"{cur:.3f}" if cur < 0.1 else f"{cur:.2f}")
        val.pack(side="left")

    def _set_vision(self, key, value):
        self.settings.settings.setdefault("clover_vision", {})[key] = value
        self.settings.save()

    def _examples_dir(self, t):
        from settings import get_base_path
        return os.path.join(get_base_path(), "clover_examples", t)

    def _show_example_counts(self):
        for t, lbl in getattr(self, "_example_lbls", {}).items():
            d = self._examples_dir(t)
            n = len([f for f in os.listdir(d) if f.lower().endswith(".png")]) if os.path.isdir(d) else 0
            lbl.configure(text=f"{n} saved" if n else "none yet")

    def capture_clover_example(self, ctype):
        from overlay import PointSelector
        frame = self.logic._client_frame() if hasattr(self.logic, "_client_frame") else None
        if frame is None:
            self.log("Capture example: Roblox window not found.")
            return
        self._hide_for_pick()

        def done(x, y):
            self.root.deiconify()
            self.run_bg("clover_example", lambda: self._save_example(frame, ctype, x, y), self._example_saved)
        PointSelector(done)

    def _save_example(self, frame, ctype, x, y):
        import cv2
        import clover_detector as cd
        cx, cy = x - frame.rect[0], y - frame.rect[1]
        cand = cd.find_blob_near(frame.image, (cx, cy), ctype,
                                 cd.CloverConfig.from_settings(self.settings.settings))
        if cand is None:
            return {"ok": False, "why": f"no {ctype}-coloured clover near that spot"}
        x1, y1, x2, y2 = cand.bbox
        m = max(2, int((x2 - x1) * 0.1))
        crop = frame.image[max(0, y1 - m):y2 + m, max(0, x1 - m):x2 + m]
        d = self._examples_dir(ctype)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, time.strftime("%Y%m%d_%H%M%S") + ".png")
        cv2.imwrite(path, crop)
        return {"ok": True, "path": path, "conf": cand.confidence, "type": ctype}

    def _example_saved(self, out):
        if out.get("ok"):
            self.log(f"Saved a {out['type']} clover example (shape confidence {out['conf']:.2f}).")
        else:
            self.log(f"Capture example: {out.get('why')}.")
        self._show_example_counts()

    def clear_clover_examples(self, ctype):
        from tkinter import messagebox
        d = self._examples_dir(ctype)
        if not os.path.isdir(d) or not messagebox.askyesno(
                "Clear examples", f"Move the saved {ctype} examples to the recycle folder "
                                  f"(data/clover_examples/_removed)?", parent=self.root):
            return
        dest = os.path.join(os.path.dirname(d), "_removed", f"{ctype}_{time.strftime('%Y%m%d_%H%M%S')}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(d, dest)
        self._show_example_counts()

    def preview_clovers(self):
        self._clv_text.configure(text="Looking at the Roblox window... (no clicks)", text_color=DIM)
        self.run_bg("clover_preview", self.logic.test_color_detection, self._show_clover_preview,
                    busy_msg="The preview is already running.")

    def _show_clover_preview(self, out):
        if not out or not out.get("ok"):
            self._clv_text.configure(text=f"Preview failed: {(out or {}).get('why', 'unknown')}", text_color=BAD)
            return
        cl = out.get("clovers")
        res = out["result"]
        lines = [f"Minigame: {res.state} ({res.confidence:.2f})"]
        if cl is None:
            lines.append("No playable area (no minigame on screen?)")
        else:
            for c in cl.accepted:
                lines.append(f"✓ {c.type} {c.confidence:.2f} at {c.center}")
            for c in cl.rejected[:8]:
                lines.append(f"✗ {c.type} {c.confidence:.2f}: {c.reason}")
            lines.append(f"{cl.elapsed_ms:.0f} ms")
        self._clv_text.configure(text="\n".join(lines), text_color=OK if cl and cl.accepted else DIM)
        try:
            img = ImageCache.from_bgr(out["preview"], 560, 320)
            self._clv_img.configure(image=img)
            self._clv_img._keep = img
        except Exception:
            pass

    def auto_detect_clover_colors(self):
        def work():
            import clover_detector as cd
            frame = self.logic._client_frame()
            if frame is None:
                return {"ok": False, "why": "Roblox window not found"}
            cfg = cd.CloverConfig.from_settings(self.settings.settings)
            cfg.sensitivity, cfg.min_confidence = 0.9, 0.55
            res = cd.detect_clovers(frame.image, cfg)
            found = {}
            for c in res.accepted:
                if c.type in found:
                    continue
                rgb = cd.estimate_color(frame.image, c)
                if rgb:
                    found[c.type] = rgb
            return {"ok": True, "found": found}

        def done(out):
            if not out.get("ok"):
                self.log(f"Auto-detect: {out.get('why')}")
                return
            if not out["found"]:
                self.log("Auto-detect: no clover on screen right now - try while a minigame shows clovers.")
                return
            cols = self.settings.settings.setdefault("clover_colors", {})
            for t, rgb in out["found"].items():
                cols[t] = list(rgb)
            self.settings.save()
            self.log("Auto-detect: stored colours for " + ", ".join(f"{t} {tuple(v)}" for t, v in out["found"].items()))
        self.run_bg("clover_auto", work, done)

    def reset_clover_vision(self):
        import clover_detector as cd
        self.settings.settings["clover_vision"] = {}
        self.settings.settings["clover_colors"] = {k: list(v) for k, v in cd.DEFAULT_COLORS.items()}
        self.settings.save()
        self.log("Clover recognition reset to defaults (examples kept).")
        try:
            self.tabview.rebuild("Clovers")
        except Exception:
            pass

    # ---- Clover Training / Study Again variants ----
    def variant_rows(self, parent, kind):
        """Rows for every variant of ``kind``: enabled, name, picture (Capture / Recapture), Test,
        priority up/down, gold cost, Remove (custom only), plus Add custom."""
        import training_variants as tv
        holder = ctk.CTkFrame(parent, fg_color="transparent")
        holder.pack(fill="x", padx=4, pady=(2, 4))
        self._fill_variant_rows(holder, kind)
        return holder

    def _fill_variant_rows(self, holder, kind):
        import training_variants as tv
        for w in holder.winfo_children():
            w.destroy()
        label = tv.KIND_LABELS[kind]
        items = tv.variants(self.settings, kind)
        for i, v in enumerate(items):
            row = ctk.CTkFrame(holder, fg_color="transparent"); row.pack(fill="x", padx=4, pady=1)
            var = ctk.BooleanVar(value=bool(v.get("enabled")))
            ctk.CTkCheckBox(row, text="", variable=var, width=24,
                            command=lambda v=v, var=var: self._variant_set(v, "enabled", bool(var.get()), (holder, kind))
                            ).pack(side="left")
            name = ctk.CTkEntry(row, width=150, font=(FONT, 12))
            name.insert(0, v.get("name", ""))
            name.pack(side="left", padx=(0, 4))
            name.bind("<FocusOut>", lambda e, v=v, w=name: self._variant_set(v, "name", w.get().strip()[:40] or v["name"]))
            has = tv.has_template(v)
            _btn(row, "Recapture" if has else "Capture", lambda v=v, h=holder, k=kind: self._variant_capture(v, h, k),
                 width=80).pack(side="left")
            if has:
                img = IMAGES.get(tv.template_path(v), 150, 24)
                if img is not None:
                    ctk.CTkLabel(row, text="", image=img).pack(side="left", padx=4)
            else:
                ctk.CTkLabel(row, text="no picture", font=(FONT, 11), text_color=BAD).pack(side="left", padx=4)
            row2 = ctk.CTkFrame(holder, fg_color="transparent"); row2.pack(fill="x", padx=(32, 4), pady=(0, 4))
            ctk.CTkLabel(row2, text="Costs", font=(FONT, 11), text_color=DIM).pack(side="left")
            cost = ctk.CTkEntry(row2, width=64, height=24, font=(FONT, 12))
            cost.insert(0, str(v.get("cost", tv.DEFAULT_COST)))
            cost.pack(side="left", padx=4)
            cost.bind("<FocusOut>", lambda e, v=v, w=cost: self._variant_cost(v, w))
            ctk.CTkLabel(row2, text="gold", font=(FONT, 11), text_color=DIM).pack(side="left")
            _btn(row2, "Test", lambda v=v: self._variant_test(v), width=50, primary=False).pack(side="left", padx=(10, 2))
            ctk.CTkButton(row2, text="▲", width=26, height=24, fg_color="#34463d", hover_color="#2a3a33",
                          command=lambda v=v, h=holder, k=kind: (tv.move(self.settings, v["id"], -1), self.settings.save(),
                                                                 self._fill_variant_rows(h, k))).pack(side="left", padx=2)
            ctk.CTkButton(row2, text="▼", width=26, height=24, fg_color="#34463d", hover_color="#2a3a33",
                          command=lambda v=v, h=holder, k=kind: (tv.move(self.settings, v["id"], 1), self.settings.save(),
                                                                 self._fill_variant_rows(h, k))).pack(side="left")
            if not v.get("builtin"):
                ctk.CTkButton(row2, text="Remove", width=64, height=24, fg_color="#5a2a28", hover_color="#7a3430",
                              command=lambda v=v, h=holder, k=kind: self._variant_remove(v, h, k)).pack(side="left", padx=6)
        foot = ctk.CTkFrame(holder, fg_color="transparent"); foot.pack(fill="x", padx=4, pady=(2, 0))
        _btn(foot, f"+ Add custom {label}", lambda h=holder, k=kind: self._variant_add(h, k), width=200,
             primary=False).pack(side="left")
        on = [v["name"] for v in items if v.get("enabled")]
        ctk.CTkLabel(foot, text=("Used, in this order: " + ", ".join(on)) if on else f"Every {label} option is off",
                     font=(FONT, 11), text_color=DIM if on else BAD).pack(side="left", padx=6)

    def _variant_set(self, v, key, value, redraw=None):
        v[key] = value
        self.settings.save()
        if redraw:
            self.root.after_idle(lambda: redraw[0].winfo_exists() and self._fill_variant_rows(*redraw))

    def _variant_cost(self, v, w):
        try:
            v["cost"] = max(0, int(float(w.get())))
            self.settings.save()
        except ValueError:
            w.delete(0, "end")
            w.insert(0, str(v.get("cost", 250)))

    def _variant_capture(self, v, holder, kind):
        self._capture_box(lambda box: self.logic.capture_dialog_button(v["id"], box), f"{v['name']} captured.",
                          after=lambda: self._fill_variant_rows(holder, kind))

    def _variant_test(self, v):
        import training_variants as tv

        def work():
            if tv.TEMPLATE_DIR and not tv.has_template(v):
                return {"ok": False, "why": "no picture yet"}
            reg = self.logic.get_roblox_window_region()
            img = self.logic.utils.capture_screen_bgr(reg)
            hits, rep = tv.match(img, [dict(v, enabled=True)], 0.8)
            return {"ok": True, "hit": hits[0] if hits else None, "report": rep}

        def done(out):
            if not out.get("ok"):
                self.log(f"Test {v['name']}: {out.get('why')}")
            elif out["hit"]:
                self.log(f"Test {v['name']}: FOUND (match {out['hit']['score']:.2f})"
                         + ("" if v.get("enabled") else " - but it's turned off, so the macro won't use it"))
            else:
                self.log(f"Test {v['name']}: not on screen ({tv.describe_report(out['report'])}).")
        self.run_bg(f"vtest_{v['id']}", work, done)

    def _variant_add(self, holder, kind):
        import training_variants as tv
        name = self._ask(f"Add custom {tv.KIND_LABELS[kind]}", "Name of the option (e.g. the text on the button):")
        if not name:
            return
        tv.add_custom(self.settings, kind, name)
        self.settings.save()
        self._fill_variant_rows(holder, kind)

    def _variant_remove(self, v, holder, kind):
        from tkinter import messagebox
        import training_variants as tv
        if not messagebox.askyesno("Remove option", f"Remove '{v['name']}'? Its picture is kept as a .removed file.",
                                   parent=self.root):
            return
        tv.remove_custom(self.settings, v["id"])
        self.settings.save()
        self._fill_variant_rows(holder, kind)

    # ---- Personalize / About (General page) ----
    def build_personalize(self, parent):
        import branding
        b = branding.get(self.settings)
        card = _card(parent, "Personalize",
                     "Name shown in the window title and an icon (.ico). Colours: use Theme on the main menu "
                     "(charcoal / emerald / gold is the 'Green' theme).")
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=2)
        ctk.CTkLabel(row, text="App name", font=(FONT, 12), width=80, anchor="w").pack(side="left")
        e = ctk.CTkEntry(row, width=260, font=(FONT, 12))
        e.insert(0, b["app_name"])
        e.pack(side="left", padx=4)

        def save_name(_e=None):
            br = dict(self.settings.get("branding") or {})
            br["app_name"] = e.get().strip()[:40] or branding.APP_NAME
            self.settings.set("branding", br)
        e.bind("<FocusOut>", save_name)
        row = ctk.CTkFrame(card, fg_color="transparent"); row.pack(fill="x", padx=8, pady=(2, 8))
        ctk.CTkLabel(row, text="Icon", font=(FONT, 12), width=80, anchor="w").pack(side="left")
        icon_lbl = ctk.CTkLabel(row, text=os.path.basename(b["icon"]) if b["icon"] else "default", font=(FONT, 12),
                                text_color=DIM)

        def pick_icon():
            from tkinter import filedialog
            p = filedialog.askopenfilename(parent=self.root, title="Choose an icon",
                                           filetypes=[("Icon", "*.ico")])
            if not p:
                return
            br = dict(self.settings.get("branding") or {})
            br["icon"] = p
            self.settings.set("branding", br)
            icon_lbl.configure(text=os.path.basename(p))
            try:
                self.root.iconbitmap(p)
            except Exception:
                pass

        def reset_icon():
            br = dict(self.settings.get("branding") or {})
            br.pop("icon", None)
            self.settings.set("branding", br)
            icon_lbl.configure(text="default")
        _btn(row, "Choose...", pick_icon, width=90).pack(side="left", padx=4)
        _btn(row, "Default", reset_icon, width=70, primary=False).pack(side="left")
        icon_lbl.pack(side="left", padx=6)

        card = _card(parent, "About")
        ctk.CTkLabel(card, text=f"{b['app_name']} v{branding.VERSION}  -  based on {branding.BASED_ON}", font=(FONT, 12, "bold"),
                     anchor="w").pack(fill="x", padx=10)
        ctk.CTkLabel(card, text=branding.CREDITS, font=(FONT, 12), justify="left", anchor="w",
                     wraplength=540).pack(fill="x", padx=10, pady=(2, 2))
        link = ctk.CTkLabel(card, text=branding.ORIGINAL_REPO, font=(FONT, 12, "underline"), text_color="#4fd1c5",
                            cursor="hand2", anchor="w")
        link.pack(fill="x", padx=10, pady=(0, 8))

        def open_repo(_e=None):
            import webbrowser
            webbrowser.open(branding.ORIGINAL_REPO)
        link.bind("<Button-1>", open_repo)
