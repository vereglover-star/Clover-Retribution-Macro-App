import sys

PY_MIN, PY_MAX = (3, 11), (3, 14)


def _python_ok():
    v = sys.version_info[:2]
    if PY_MIN <= v <= PY_MAX and sys.maxsize > 2 ** 32:
        return True
    bits = 64 if sys.maxsize > 2 ** 32 else 32
    msg = (f"This Python is {sys.version.split()[0]} ({bits}-bit), but the macro needs the 64-bit Python "
           f"{PY_MIN[0]}.{PY_MIN[1]} - {PY_MAX[0]}.{PY_MAX[1]}. Install Python 3.12 (Windows installer, 64-bit) "
           f"from python.org - it can sit next to your current Python - then start the macro with "
           f"Windows_Launcher.bat.")
    print(msg)
    try:
        import tkinter
        from tkinter import messagebox
        r = tkinter.Tk(); r.withdraw()
        messagebox.showerror("yeahhvere's Clover Macro - wrong Python", msg)
        r.destroy()
    except Exception:
        pass
    return False


if __name__ == "__main__" and not _python_ok():
    sys.exit(1)

import os
import ctypes
import time


def _start_logging():
    """Logging starts before the big imports so a broken package / startup error is in the log."""
    try:
        import applog
        applog.start(VERSION)
        return True
    except Exception as e:      # still show the error dialog below
        print(f"Logging couldn't start: {e}")
        return False


def _startup_error(exc):
    """Write the traceback to data/logs/macro.log and show it in a window (pythonw has no console)."""
    import traceback
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    print("STARTUP ERROR\n" + text)
    try:
        import applog
        where = applog.log_path()
    except Exception:
        where = "data/logs/macro.log"
    msg = (f"The macro couldn't start:\n\n{type(exc).__name__}: {exc}\n\nThe full error is in\n{where}\n\n"
           f"Run Setup_and_Repair.bat to reinstall the packages, or Debug_Launch.bat to see the console.")
    try:
        import tkinter
        from tkinter import messagebox
        r = tkinter.Tk(); r.withdraw()
        messagebox.showerror("Macro - startup error", msg)
        r.destroy()
    except Exception:
        try:
            ctypes.windll.user32.MessageBoxW(0, msg, "Macro - startup error", 0x10)
        except Exception:
            pass


def _fix_ui_scaling():
    """CustomTkinter rescales every widget when the window moves to a monitor with another DPI setting;
    with this many widgets that froze the app for ~6 s each way. Scale once, for the main monitor."""
    try:
        scale = max(1.0, min(2.0, ctypes.windll.user32.GetDpiForSystem() / 96.0))
    except Exception:
        scale = 1.0
    ctk.deactivate_automatic_dpi_awareness()
    ctk.set_widget_scaling(scale)
    ctk.set_window_scaling(scale)
    return scale


def _dpi_aware():
    """Per-monitor DPI awareness (physical pixels everywhere: GetClientRect, mss, SendInput) - set
    before any window exists. Falls back to system awareness on old Windows."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return 2
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return 1
    except Exception:
        return 0


VERSION = "6.5.2"

def get_resource_path(relative_path):
    
    try:
        
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.dirname(os.path.abspath(__file__))

    return os.path.join(base_path, relative_path)

ctk = tk = SpatialGUI = MacroSelector = None


def _load_ui():
    global ctk, tk, SpatialGUI, MacroSelector
    import customtkinter as _ctk
    import tkinter as _tk
    from gui import SpatialGUI as _G, MacroSelector as _M
    ctk, tk, SpatialGUI, MacroSelector = _ctk, _tk, _G, _M


class SpatialApp:
    def __init__(self, root):
        self.root = root
        try:
            if MacroSelector.open_last(self.launch_macro):
                return
        except Exception as e:
            print(f"Couldn't open the last macro: {e}")
        self.show_selector()

    def clear_screen(self):
        sel = getattr(self, "selector", None)
        keep = sel.frame if sel is not None and sel.frame.winfo_exists() else None
        old = []
        for widget in self.root.winfo_children():
            if widget is keep:
                widget.pack_forget()
            elif getattr(widget, "_buried", False):
                continue
            elif isinstance(widget, tk.Toplevel):
                widget.destroy()
            else:
                for forget in (widget.pack_forget, widget.grid_forget, widget.place_forget):
                    try:
                        forget()
                    except Exception:
                        pass
                widget._buried = True
                old.append(widget)
        self._bury(old)
        return keep

    def _bury(self, widgets):
        stack = list(widgets)

        def chunk():
            t0 = time.perf_counter()
            while stack and time.perf_counter() - t0 < 0.01:
                w = stack[-1]
                try:
                    kids = w.winfo_children()
                except Exception:
                    stack.pop()
                    continue
                leaf = isinstance(w, ctk.windows.widgets.core_widget_classes.CTkBaseClass) and not isinstance(
                    w, (ctk.CTkFrame, ctk.CTkScrollableFrame))
                if kids and not leaf and not getattr(w, "_buried_kids", False):
                    w._buried_kids = True
                    for k in kids:
                        if isinstance(k, tk.Canvas):
                            try:
                                k.configure(yscrollcommand="", xscrollcommand="")
                            except Exception:
                                pass
                    stack.extend(kids)
                    continue
                stack.pop()
                try:
                    w.destroy()
                except Exception:
                    pass
            if stack:
                self.root.after(10, chunk)
        if stack:
            self.root.after(30, chunk)

    def show_selector(self):
        if self.clear_screen() is not None:
            self.selector.show()
        else:
            self.selector = MacroSelector(self.root, self.launch_macro, VERSION)

    def launch_macro(self, title, logic_class, tabs=None, tutorial_url="#", gui_class=None, spatial_class=None):
        # a plain cover while the new screen is put together, so it is never seen half drawn
        cover = None
        if self.root.winfo_viewable():
            cover = ctk.CTkFrame(self.root, fg_color="#0c1310", corner_radius=0)
            cover._buried = True
            cover.place(x=0, y=0, relwidth=1, relheight=1)
            cover.lift()
            self.root.update_idletasks()
        try:
            self._launch(title, logic_class, tabs, tutorial_url, gui_class, spatial_class)
            if cover is not None:
                cover.lift()
                self.root.update_idletasks()
        finally:
            if cover is not None:
                cover.destroy()

    def _launch(self, title, logic_class, tabs, tutorial_url, gui_class, spatial_class):
        self.clear_screen()
        if gui_class:
            self.app = gui_class(self.root, title=title, on_back=self.show_selector)
            return
        cls = spatial_class or SpatialGUI
        self.app = cls(self.root, title=title, logic_class=logic_class, on_back=self.show_selector, tabs=tabs,
                       tutorial_url=tutorial_url)

def _icon_path():
    """Local icon only (no download at startup). A custom icon can be chosen in Settings > Personalize."""
    try:
        from settings import SpatialSettings
        custom = (SpatialSettings().get("branding") or {}).get("icon")
        if custom and os.path.isfile(custom):
            return custom
    except Exception:
        pass
    p = get_resource_path("Vunoxoulia.ico")
    return p if os.path.exists(p) else None


def reveal(root, settle_ms=150):
    """Show the window once it has had a moment, still invisible, to lay itself out and paint. (No
    update() loop here: it runs every waiting timer too and could keep the window hidden for seconds.)"""
    root.update_idletasks()
    root.after(settle_ms, lambda: root.attributes("-alpha", 1.0))


def main():
    _start_logging()
    try:
        _dpi_aware()
        _load_ui()
        _fix_ui_scaling()
        import cv2
        cv2.setNumThreads(4)       # one thread per core makes the click loop and the checks fight each other
        import links
        links.refresh_async()      # at most once a day (see links.py), never blocks startup

        def warm_keyboard():
            try:
                import keyboard
                keyboard._listener.start_if_necessary()
            except Exception:
                pass
        import threading
        threading.Thread(target=warm_keyboard, daemon=True).start()

        root = ctk.CTk()
        root.attributes("-alpha", 0.0)      # stays invisible until the first screen is completely drawn
        from ui_style import faster_resizing
        faster_resizing(root)
        icon_path = _icon_path()
        if icon_path:
            try:
                root.iconbitmap(icon_path)
            except Exception as e:
                print(f"Could not load icon: {e}")
        try:
            import capture
            from settings import SpatialSettings
            capture.CAPTURE.set_mode(SpatialSettings().get("capture_mode", "auto"))
        except Exception as e:
            print(f"Capture setup: {e}")

        def report_tk_error(exc, val, tb):
            import traceback
            print("UI callback error:\n" + "".join(traceback.format_exception(exc, val, tb)))
        root.report_callback_exception = report_tk_error

        app = SpatialApp(root)
        reveal(root)
        from utils import SpatialUtils
        root.after(3500, SpatialUtils.preload_ocr)
    except Exception as e:
        _startup_error(e)
        sys.exit(2)
    root.mainloop()


if __name__ == "__main__":
    main()
