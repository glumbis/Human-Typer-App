"""customtkinter GUI for Human Typer: retro ASCII terminal skin."""
import os
import queue
import threading
import time
import tkinter as tk

import customtkinter as ctk

from . import __version__
from . import config
from . import plat
from .backends import make_backend
from .engine import Settings, TypingEngine
from .hotkeys import GlobalHotkeys, make_guard
from .parser import parse
from . import review
from .ui import art
from .ui import macutil
from .ui import theme as T
from .ui.background import PROBE_CHARS, GalaxyBackground
from .ui.widgets import (AsciiView, CanvasArt, GBox, GButton, GLabel, GToggle, GWindow, Panel,
                         PermBanner, TextButton)
from .ui.overlay import StatsOverlay
from .ui.stats import Stats
from .ui.winutil import fit_to_workarea

HK_START, HK_PAUSE = macutil.hotkey_labels()      # "F8"/"F9", or "fn+F8"/"fn+F9" on a Mac
HK_REVIEW = macutil.review_hotkey_label()          # "F10" / "fn+F10"
READY = f"READY — click into any app and press {HK_START}"
MODES = {"RANDOM": "random", "END": "end"}
LOCATE = ("auto", "clipboard", "count")
REVIEW_MODES = ("hands-free", "window")    # F10 REVIEW: no window at all, or the REVIEW window
TYPE_SOURCES = ("paste box", "clipboard")  # what F8 / START types
MENU_ROWS = 12
BAR_W = 30
STREAM_W = 26
LOG_N = 6


def _clip(s, n=28):
    """Short one-line quote of an edit for the LOG."""
    s = s.replace("\n", "⏎")
    return '"' + (s if len(s) <= n else s[:n - 1] + "…") + '"'


class HumanTyperApp(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        super().__init__()
        T.init_fonts(self)
        self.title("HUMAN TYPER")
        self.geometry("800x772")
        self.minsize(760, 732)
        self.configure(fg_color=T.BG)
        self._set_icon()

        self.cfg = config.load()
        # KEYBOARD GUARD (+ focus guard): fed by the hotkey hook, driven by the engine
        self._own_rects = []        # macOS: our window rectangles (global points) for click checks
        self._guard_t = 0.0
        self._guard_warned = set()
        self.guard = make_guard(bool(self.cfg.get("keyboard_guard", False)), lambda: self._own_rects)
        self.events: "queue.Queue" = queue.Queue()
        self.st = "idle"            # idle | starting | countdown | typing
        self.engine = None
        self.backend = None
        self._after_id = None
        self._anim_id = None
        self._pct = 0
        self._kind = "typing"
        self._phase = 0
        self._hue = 0.0
        self._cursor_on = True
        self._status_color = T.ACCENT
        self._stream = ""
        self._stream_dirty = False
        self._t0 = 0.0
        self._nchars = 0
        self._ntypos = 0
        self._last_epoch = 0
        self._face = art.Face()
        self.stats = Stats()
        self.overlay = None
        self._ov_dirty = True
        self._ov_last = 0.0
        self._ov_result = ""        # "DONE" / "STOPPED" shown until the next run
        self._countdown_n = 0
        self._face_p = 0.0
        self._status_text = ""
        self._minimized = False
        self._click_hold = None     # engine held by a mouse-down on the overlay (macOS)
        self._hold_kept = False
        self._resume_id = None      # main-window RESUME countdown
        # REVIEW FIELD: None | "countdown" | "grab" | "improve" | "window"
        self._review = None
        self._review_id = None      # countdown after-id
        self._review_token = 0      # stale AI results are ignored
        self._review_cancel = False
        self._review_orig = ""
        self._review_win = None
        self._review_note = ""      # short REVIEW line for the overlay (hands-free mode)
        self._note_until = 0.0      # ... shown until then once REVIEW is idle again
        self._edit_job = None       # armed edits: {"original", "edits"} -> next START / F8 applies them
        self._run_mode = "type"     # "type" (paste box) | "edit" (REVIEW edits)

        self._build()
        self._fit_to_screen()
        self.attributes("-topmost", bool(self.cfg["always_on_top"]))
        self._build_overlay()
        self._draw_banner()
        self._draw_face()
        self._set_status(READY)
        self._perm_banner = None
        self._perm_dismissed = False
        self._setup = None
        self._hotkeys_failed = False
        if plat.IS_MAC:
            self._check_permissions(prompt=True)

        self.hotkeys = GlobalHotkeys(lambda: self.events.put(("hotkey", "f8")),
                                     lambda: self.events.put(("hotkey", "f9")), guard=self.guard,
                                     on_f10=lambda: self.events.put(("hotkey", "f10")))
        self._hk_mode = None
        self._hk_upgrade_tried = False
        try:
            self.hotkeys.start()
        except Exception as e:  # pragma: no cover
            self._set_status(f"Hotkeys unavailable: {e}", T.ERR)
            if plat.IS_MAC:
                self._hotkeys_failed = True
                self._log("hotkeys OFF: " + macutil.INPUT_MON_TEXT, "err")
                self._show_perm_banner(macutil.INPUT_MON_TEXT, macutil.PANE_INPUT_MONITORING)
        self._hotkeys_changed(log=False)
        if plat.IS_MAC:
            self._app_nap = macutil.disable_app_nap()     # keep timers + typing thread at full speed
            self.after(3000, self._hotkey_retry)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(40, self._poll)
        self.after(530, self._blink)
        self.bind("<Unmap>", self._on_unmap, add="+")
        self.bind("<Map>", self._on_map, add="+")
        self.after(250, self._kick_anim)

    def _fit_to_screen(self):
        try:
            # macOS draws the fonts 1.25x larger (T.MAC_SIZE_FACTOR), so the window grows with them;
            # at 800x700 the command menu ran into the face column there. Identity on Windows.
            k = T.size_factor()
            fit_to_workarea(self, int(800 * k), int(772 * k), int(760 * k), int(632 * k),
                            ctk.ScalingTracker.get_window_scaling(self))
        except Exception:
            pass

    # ---- macOS permissions -------------------------------------------
    def _check_permissions(self, prompt=False):
        """Accessibility is needed to type; Input Monitoring for F8/F9. If one is missing: banner +
        the guided SETUP window (first launch, or whenever macOS reports a permission missing)."""
        status = macutil.permission_status()
        if status.get("accessibility") is False:
            self._log("macOS: Accessibility permission missing - typing will not work until it is "
                      "granted (System Settings > Privacy & Security > Accessibility)", "err")
            if prompt:
                macutil.ax_trusted(prompt=True)          # ask the system to show its own prompt once
        if any(v is False for v in status.values()):
            self._show_perm_banner(macutil.PERM_TEXT, macutil.PANE_ACCESSIBILITY)
            self.after(700, self.open_setup)
            self.after(3000, self._recheck_permissions)

    def open_setup(self):
        """Open (or raise) the guided permission SETUP window (macOS)."""
        if not plat.IS_MAC:
            return
        try:
            if self._setup is not None and self._setup.winfo_exists():
                self._setup.deiconify()
                self._setup.lift()
                return
        except tk.TclError:
            pass
        from .ui.setup_window import SetupWindow

        def retry():
            self._hotkey_retry(reschedule=False)

        def closed():
            self._setup = None
            if self._perm_banner is not None and macutil.ax_trusted() is not False and self.hotkeys.ok:
                self._perm_banner.hide()
        try:
            self._setup = SetupWindow(self, lambda: self.hotkeys.ok, retry, self._relaunch, on_closed=closed)
        except Exception as e:
            self._setup = None
            self._log(f"setup window failed: {e}", "err")

    def _relaunch(self):
        """[ RESTART HUMAN TYPER ]: start a fresh copy (macOS re-reads the permissions), quit this one."""
        import subprocess
        import sys
        try:
            subprocess.Popen(macutil.relaunch_command(sys.executable, sys.argv, getattr(sys, "frozen", False)))
        except Exception as e:
            self._log(f"restart failed: {e}", "err")
            return
        self.after(300, self._on_close)

    def _recheck_permissions(self):
        if self._perm_banner is None or not self._perm_banner.shown():
            return
        if macutil.ax_trusted() and not self.hotkeys.ok:
            self._hotkey_retry(reschedule=False)          # granted just now: switch hotkeys on at once
        if macutil.ax_trusted() is not False and not self._hotkeys_failed:
            self._perm_banner.hide()
            self._log("macOS: Accessibility permission granted", "ok")
        else:
            self.after(3000, self._recheck_permissions)

    # ---- hotkeys on/off (macOS: retried until the permission is granted) -----
    def _hotkey_retry(self, reschedule=True):
        """macOS: the event tap can only be created once Accessibility or Input Monitoring is granted.
        Try again every 3 s (and right away when the permission banner sees the grant), so hotkeys
        start working without restarting the app; also upgrade a listen-only tap to an active one."""
        hk = self.hotkeys
        try:
            if not hk.ok:
                hk.retry()
            elif hk.mode == "listen" and not self._hk_upgrade_tried and macutil.ax_trusted():
                self._hk_upgrade_tried = True
                hk.retry(upgrade=True)
        except Exception:
            pass
        self._hotkeys_changed()
        if reschedule:
            self.after(3000, self._hotkey_retry)

    def _hotkeys_changed(self, log=True):
        """Refresh the HOTKEYS ON/OFF indicator; log and clear the error when they came on."""
        mode = self.hotkeys.mode
        if mode == self._hk_mode and log:
            return
        was, self._hk_mode = self._hk_mode, mode
        on = mode is not None
        self.hk_lbl.configure(text=f"HOTKEYS: {'ON' if on else 'OFF'}" +
                              (" (needs permission)" if not on and plat.IS_MAC else ""),
                              fg=T.CYAN if on else T.ERR)
        self._ov_dirty = True
        if not log:
            return
        if on:
            self._log(f"hotkeys ON ({HK_START} / {HK_PAUSE})" + (" - listen-only" if mode == "listen" else ""), "ok")
            if self._hotkeys_failed:
                self._hotkeys_failed = False
                if self.st == "idle":
                    self._set_status(READY)
                if self._perm_banner is not None and macutil.ax_trusted() is not False:
                    self._perm_banner.hide()
        elif was is not None:
            self._log("hotkeys OFF", "err")

    def _show_perm_banner(self, text, pane):
        if self._perm_dismissed:
            return
        try:
            if self._perm_banner is None:
                self._perm_banner = PermBanner(self, text, self.open_setup,
                                               on_dismiss=lambda: setattr(self, "_perm_dismissed", True),
                                               open_text="[ OPEN SETUP ]")
            self._perm_pane = pane
            self._perm_banner.set_text(text)
            self._perm_banner.show()
        except Exception:
            pass

    def _set_icon(self):
        if plat.IS_MAC:
            macutil.set_icon(self, T.resource_path(os.path.join("assets", "icon.png")), True)
            return
        path = T.resource_path(os.path.join("assets", "icon.ico"))
        if not os.path.exists(path):
            return
        try:
            self.iconbitmap(path)
            # customtkinter installs its own icon shortly after start-up; set ours again after that
            self.after(300, lambda: self.iconbitmap(path))
        except Exception:
            pass

    # ---- UI -----------------------------------------------------------
    def _build(self):
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=0)
        self.rowconfigure(1, weight=1)
        f9, f10 = T.font(9), T.font(10)
        glyphs = T.unmeasured_ok(self, T.font(8), list(".·˙'`,+*✦⋆") + list(PROBE_CHARS))
        self.bg = GalaxyBackground(self, T.font(8), glyphs)
        cv = self.bg.canvas
        self._cv = cv

        # banner: painted straight onto the galaxy ----------------------
        self.banner = art.Banner("HUMAN TYPER", glyph_ok=glyphs, density=0.07)
        self.banner_view = CanvasArt(cv, T.font(7), 14, 12, art.Banner.tag_colors(), "bn", self.banner.rows)
        sub_y = 12 + self.banner_view.height() + 2
        self.sub_lbl = GLabel(cv, f"// human-like keystroke engine  ::  v{__version__}  ::  "
                                  f"{HK_START} start/stop  {HK_PAUSE} pause //", f9, T.DIM)
        self.sub_lbl.moveto(14, sub_y)
        self.hk_lbl = GLabel(cv, "HOTKEYS: --", f9, T.DIM)
        # macOS: reopen the permission SETUP window any time
        self.setup_btn = GButton(cv, "[ SETUP ]", self.open_setup, fnt=f9, color=T.PINK) if plat.IS_MAC else None
        self._sub_y = sub_y
        self.rowconfigure(0, minsize=int(sub_y + f9.metrics("linespace") + 8))
        self.ai_top_btn = GButton(cv, "[ ✦ AI WRITE ]", self._open_ai, fnt=T.font(10, True), color=T.PINK)

        # left column: input (opaque) ------------------------------------
        inp = self.inp_panel = Panel(self, "PASTE TEXT // [first][revised] = later revision", f9, bg=T.PANEL)
        inp.grid(row=1, column=0, sticky="nsew", padx=(10, 4))
        self.textbox = ctk.CTkTextbox(
            inp.body, wrap="word", font=ctk.CTkFont(family=T.font().actual("family"), size=T.scale_size(13)),
            fg_color=T.INPUT_BG, text_color=T.TEXT, border_width=1, border_color=T.LINE,
            corner_radius=0, scrollbar_button_color=T.LINE, scrollbar_button_hover_color=T.VIOLET,
            height=90)
        self.textbox.pack(fill="both", expand=True)
        self.textbox._textbox.configure(insertbackground=T.CYAN, insertwidth=2,
                                        selectbackground=T.VIOLET, selectforeground=T.WHITE)
        if self.cfg.get("last_text"):
            self.textbox.insert("1.0", self.cfg["last_text"])
        # AI WRITE right on the paste box (title line) and a hint inside it while it is empty
        ai_tb = TextButton(inp, "[ ✦ AI WRITE ]", self._open_ai, fnt=T.font(10, True), color=T.PINK)
        ai_tb.default_bg = T.PANEL
        ai_tb.configure(bg=T.PANEL)
        ai_tb.place(relx=1.0, x=-14, y=-2, anchor="ne")
        hint = self._hint = tk.Frame(self.textbox, bg=T.INPUT_BG)
        for txt, col in (("paste or type the text to be typed here", T.DIM), ("— or —", T.LINE)):
            lb = tk.Label(hint, text=txt, font=T.font(10), fg=col, bg=T.INPUT_BG)
            lb.pack(pady=3)
            lb.bind("<Button-1>", lambda e: self.textbox.focus_set())
        hb = TextButton(hint, "[ ✦ AI WRITE ]  let a local AI write it", self._open_ai,
                        fnt=T.font(11, True), color=T.PINK)
        hb.default_bg = T.INPUT_BG
        hb.configure(bg=T.INPUT_BG)
        hb.pack(pady=3)
        hint.bind("<Button-1>", lambda e: self.textbox.focus_set())
        self._hint_shown = False

        # command menu: ghost widgets on the galaxy ------------------------
        self._row_h = 24
        self._menu_top = f9.metrics("linespace") + 12
        self.rowconfigure(2, minsize=8 + self._menu_top + MENU_ROWS * self._row_h + 10)
        self.menu_box = GBox(cv, "COMMAND MENU", f9)
        self._menu_items = []          # (ghost, col_x, row)
        lab_w = f10.measure("M") * 22

        def add(g, col, row):
            self._menu_items.append((g, col, row))
            return g

        add(GLabel(cv, "1)", f10, T.DIM), 0, 0)
        self.paste_btn = add(GButton(cv, "[ PASTE ]", self._paste), f10.measure("M") * 3, 0)
        add(GLabel(cv, "2)", f10, T.DIM), f10.measure("M") * 15, 0)
        self.clear_btn = add(GButton(cv, "[ CLEAR ]", self._clear), f10.measure("M") * 18, 0)
        add(GButton(cv, "[ ✦ AI WRITE ]", self._open_ai, color=T.PINK), f10.measure("M") * 30, 0)

        self.wpm_var = ctk.DoubleVar(value=float(self.cfg["wpm"]))
        self.typo_var = ctk.DoubleVar(value=float(self.cfg["typo_rate"]))
        self.wpm_lbl = self._slider(add, 1, "3) WPM", self.wpm_var, 10, 200, 190, self._wpm_text, lab_w)
        self.typo_lbl = self._slider(add, 2, "4) TYPO RATE", self.typo_var, 0, 10, 100, self._typo_text, lab_w)

        cur = next((k for k, v in MODES.items() if v == self.cfg["revise_mode"]), "RANDOM")
        self.mode_btn = GToggle(cv, list(MODES), cur)
        self._menu_row(add, 3, "5) REVISE", self.mode_btn, lab_w)

        loc = self.cfg.get("locate_mode", "auto")
        self.locate_btn = GToggle(cv, LOCATE, loc if loc in LOCATE else "auto")
        self._menu_row(add, 4, "6) LOCATE", self.locate_btn, lab_w)

        self.guard_btn = GToggle(cv, ["yes", "no"], "yes" if self.cfg.get("keyboard_guard", False) else "no",
                                 command=lambda v: self._set_guard(v == "yes"))
        self._menu_row(add, 5, "7) KEYBOARD GUARD", self.guard_btn, lab_w)

        self.top_btn = GToggle(cv, ["yes", "no"], "yes" if self.cfg["always_on_top"] else "no",
                               command=lambda v: self.attributes("-topmost", v == "yes"))
        self._menu_row(add, 6, "8) ALWAYS ON TOP", self.top_btn, lab_w)

        self.overlay_btn = GToggle(cv, ["yes", "no"], "yes" if self.cfg.get("overlay", True) else "no",
                                   command=lambda v: self._set_overlay(v == "yes"))
        self._menu_row(add, 7, "9) OVERLAY", self.overlay_btn, lab_w)

        self.ai_btn = GButton(cv, "[ OPEN ]", self._open_ai, color=T.PINK)
        self._menu_row(add, 8, "10) AI WRITE", self.ai_btn, lab_w)
        # REVIEW FIELD: the AI improves the text you wrote in another app, then edits it there
        self.review_btn = add(GButton(cv, f"[ {HK_REVIEW} REVIEW FIELD ]", self._review_button, color=T.LAVENDER),
                              lab_w + f10.measure("M") * 10, 8)

        self.anim_btn = GToggle(cv, ["on", "off"], "on" if self.cfg.get("animation", True) else "off",
                                command=lambda v: self._set_animation(v == "on"))
        self._menu_row(add, 9, "11) ANIMATION", self.anim_btn, lab_w)

        # 12) F10 REVIEW: HANDS-FREE = no window (F10 reads + improves, F10 again applies, F9 discards)
        rm = self.cfg.get("review_mode", "hands-free")
        self.review_mode_btn = GToggle(cv, REVIEW_MODES, rm if rm in REVIEW_MODES else "hands-free",
                                       command=lambda v: self._save_cfg())
        self._menu_row(add, 10, f"12) {HK_REVIEW} REVIEW", self.review_mode_btn, lab_w)

        # 13) F8 TYPES: the paste box, or whatever is on the clipboard right now
        src = self.cfg.get("type_source", "paste box")
        self.source_btn = GToggle(cv, TYPE_SOURCES, src if src in TYPE_SOURCES else "paste box",
                                  command=lambda v: self._source_changed(v))
        self._menu_row(add, 11, f"13) {HK_START} TYPES", self.source_btn, lab_w)

        # right column: face + log drawn straight on the galaxy ------------
        f6, f8 = T.font(6), T.font(8)
        self._face_w = art.FW * f6.measure("M")
        self.columnconfigure(1, minsize=self._face_w + 44)
        self.face_box = GBox(cv, "SUBJECT_00", f9)
        self.face_view = CanvasArt(cv, f6, 0, 0, art.Face.tag_colors(), "face", art.FH, squeeze=0)
        self.face_cap = GLabel(cv, "", f8, T.DIM)
        self.log_box = GBox(cv, "LOG", f9)
        self._log_colors = {"dim": T.DIM, "ok": T.CYAN, "warn": T.PINK, "err": T.ERR,
                            "rev": T.LAVENDER, "hi": T.ICE, None: T.TEXT}
        self._log_lines = []                       # (stamp, text, tag)
        self._log_items = [(GLabel(cv, "", f8, T.DIM), GLabel(cv, "", f8, T.TEXT)) for _ in range(LOG_N)]
        self.stream_lbl = GLabel(cv, "", T.font(8, True), T.ACCENT)
        self._base_trects, self._opaque = [], []

        # bottom: status + buttons, ghost too -----------------------------
        f11 = T.font(11, True)
        self.rowconfigure(3, minsize=f9.metrics("linespace") + 10 + f11.metrics("linespace") * 2 + 34)
        self.status_box = GBox(cv, "STATUS", f9)
        self.status_pre = GLabel(cv, "STATUS >", f11, T.DIM)
        self.status = GLabel(cv, "", f11, T.ACCENT)
        self.bar = GLabel(cv, "", f10, T.ACCENT)
        self.start_btn = GButton(cv, f"[ {HK_START} START ]", self._start_button, fnt=f11)
        self.pause_btn = GButton(cv, f"[ {HK_PAUSE} PAUSE ]", self._pause_button, fnt=f11, color=T.WARN)
        self.stop_btn = GButton(cv, "[ STOP ]", self._stop, fnt=f11, color=T.ERR)
        self.pause_btn.set_enabled(False)
        self.stop_btn.set_enabled(False)
        self._set_progress(0)
        self._wpm_text(self.wpm_var.get())
        self._typo_text(self.typo_var.get())
        self._lay_id = None
        self._lay_tries = 0
        cv.bind("<Configure>", self._schedule_layout, add="+")
        # Do not rely on a later <Configure> alone: on macOS the canvas already got its final size
        # while the widgets above were built (before this binding existed) and, as the window size
        # never changes after that, no further event arrives -> the ghost layout never ran and only
        # the opaque paste box was visible (v1.4.1).
        self._schedule_layout()

    def _menu_row(self, add, r, name, widget, lab_w):
        add(GLabel(self._cv, self._dots(name), T.font(10), T.TEXT), 0, r)
        add(widget, lab_w, r)

    @staticmethod
    def _dots(name, width=20):
        return (name + " ").ljust(width, ".") + " "

    def _slider(self, add, r, name, var, lo, hi, steps, fmt, lab_w):
        add(GLabel(self._cv, self._dots(name), T.font(10), T.TEXT), 0, r)
        s = ctk.CTkSlider(self._cv, from_=lo, to=hi, number_of_steps=steps, variable=var, command=fmt,
                          height=14, width=170, corner_radius=0, button_corner_radius=0, button_length=6,
                          fg_color=T.BG3, progress_color=T.VIOLET, button_color=T.CYAN,
                          button_hover_color=T.PINK, bg_color=T.BG, border_width=0)
        win = self._cv.create_window(0, 0, window=s, anchor="nw", width=170, height=16)
        add(GWindow(self._cv, win), lab_w, r)
        lbl = GLabel(self._cv, "", T.font(10), T.ACCENT)
        add(lbl, lab_w + 182, r)
        return lbl

    # ---- ghost layout --------------------------------------------------
    def _schedule_layout(self, _e=None):
        if self._lay_id is None:
            self._lay_id = self.after(30, self._layout)

    def _layout(self):
        self._lay_id = None
        try:
            mx, my, mw, mh = self.grid_bbox(0, 2)
            sx, sy, sw, sh = self.grid_bbox(0, 3, 1, 3)
        except Exception as e:
            self._layout_skip = f"grid_bbox failed: {e!r}"
            return
        self._layout_bbox = ((mx, my, mw, mh), (sx, sy, sw, sh))
        if mw < 50 or sw < 50:
            self._layout_skip = f"grid too small: menu={mw} status={sw}"
            if self._lay_tries < 50:               # not laid out yet: try again shortly
                self._lay_tries += 1
                self._lay_id = self.after(100, self._layout)
            return
        self._lay_tries = 0
        self._layout_skip = None
        self._layout_runs = getattr(self, "_layout_runs", 0) + 1
        f9 = T.font(9)
        cv = self._cv
        x0, y0 = mx + 10, my + 8
        for g, cx, r in self._menu_items:
            g.moveto(x0 + 16 + cx, y0 + self._menu_top - 4 + r * self._row_h + (3 if isinstance(g, GWindow) else 0))
        trects = []
        for g, _cx, _r in self._menu_items:
            b = cv.bbox(g.item if isinstance(g, GWindow) else g.tag)
            if b:
                trects.append(b)
        x1 = max([b[2] for b in trects] + [x0 + 200]) + 22
        y1 = my + mh - 8
        self.menu_box.draw(x0, y0, x1, y1)
        trects.append((x0, y0, x1, y0 + f9.metrics("linespace") + 4))          # box title
        # status box
        bx0, by0, bx1, by1 = sx + 10, sy + 2, sx + sw - 10, sy + sh - 10
        self.status_box.draw(bx0, by0, bx1, by1)
        ly = by0 + f9.metrics("linespace") + 8
        self.status_pre.moveto(bx0 + 16, ly)
        self.status.moveto(bx0 + 16 + self.status_pre.width() + 8, ly)
        self._status_room = bx1 - 12 - (bx0 + 16 + self.status_pre.width() + 8)
        self._render_status()
        lh = T.font(11, True).metrics("linespace")
        by = ly + lh + 8
        self.bar.moveto(bx0 + 16, by + 2)
        x = bx1 - 14
        for b in (self.stop_btn, self.pause_btn, self.start_btn):
            x -= b.width() + 4
            b.moveto(x, by)
            x -= 10
        trects.append((bx0, by0, bx0 + 150, by0 + f9.metrics("linespace") + 4))
        trects.append((bx0 + 10, ly - 2, bx1 - 10, ly + lh + 2))
        bb = cv.bbox(self.bar.tag)
        if bb:
            trects.append(bb)
        bb = cv.bbox(self.start_btn.tag)
        if bb:
            trects.append((x + 10, bb[1], bx1, bb[3]))
        bw = self.banner_view
        trects.append((bw.x + self.banner.PAD_X * bw.cw, bw.y, bw.x + (self.banner.PAD_X + self.banner.fw) * bw.cw,
                       bw.y + bw.height()))
        sb = cv.bbox(self.sub_lbl.tag)
        if sb:
            trects.append(sb)
            self.hk_lbl.moveto(sb[2] + 12, sb[1])
            hb = self.hk_lbl.bbox()
            if hb:
                trects.append(hb)
                if self.setup_btn is not None:
                    self.setup_btn.moveto(hb[2] + 10, hb[1])
                    trects.append(self.setup_btn.bbox() or hb)
        wdg = self.inp_panel
        opaque = [(wdg.winfo_x(), wdg.winfo_y(), wdg.winfo_x() + wdg.winfo_width(),
                   wdg.winfo_y() + wdg.winfo_height())]
        W = self.winfo_width()
        ab = self.ai_top_btn
        ab.moveto(W - ab.width() - 14, self._sub_y - 4)
        b = ab.bbox()
        if b:
            trects.append(b)
        # right column: face box on top, log box below, both painted on the galaxy
        rx0, rx1 = opaque[0][2] + 8, W - 10
        ry0 = opaque[0][1] - 2
        f6, f8 = T.font(6), T.font(8)
        fx = rx0 + max(8, (rx1 - rx0 - self._face_w) // 2)
        fy = ry0 + f9.metrics("linespace") + 6
        fv = self.face_view
        if (fv.x, fv.y) != (fx, fy):
            fv.x, fv.y = fx, fy
            fv._last = [None] * fv.rows
            cv.delete("face")
            self._draw_face()          # repaint now: with ANIMATION off nothing else would
        face_h = fv.height()
        self.face_cap.moveto(fx, fy + face_h + 4)
        fy1 = fy + face_h + 6 + f8.metrics("linespace") + 6
        self.face_box.draw(rx0, ry0, rx1, fy1)
        trects.append((fx, fy, fx + self._face_w, fy + face_h))
        trects.append((rx0, ry0, rx0 + 150, ry0 + f9.metrics("linespace") + 4))
        cb = self.face_cap.bbox()
        trects.append((fx, fy + face_h + 2, fx + self._face_w, (cb[3] if cb else fy1)))
        ly0, ly1 = fy1 + 10, by0 - 6
        self.log_box.draw(rx0, ly0, rx1, ly1)
        trects.append((rx0, ly0, rx0 + 90, ly0 + f9.metrics("linespace") + 4))
        lh = f8.metrics("linespace") + 2
        tx = rx0 + 12
        self._log_geom = (tx, ly0 + f9.metrics("linespace") + 6, lh, rx1 - 12)
        self.stream_lbl.moveto(tx, ly1 - lh - 4)
        trects.append((tx, ly1 - lh - 6, rx1 - 10, ly1 - 2))
        self._log_cols = max(10, (rx1 - tx - 12) // max(1, f8.measure("M")))
        self._base_trects, self._opaque = trects, opaque
        log_free = ly0 + f9.metrics("linespace") + 6 + LOG_N * lh
        self.bg.set_focus(((rx0 + rx1) / 2.0, (log_free + ly1 - lh) / 2.0 + 6),
                          ((bw.x + (self.banner.PAD_X + self.banner.fw) * bw.cw + W) / 2.0 + 10, bw.y + bw.height() / 2.0))
        self._render_log()
        self.bg.set_zones([(0, 0, W, bw.y + bw.height()), (x1, y0, rx0, y1), (rx0, log_free, W, ly1),
                           (0, y1, W, by0 + 20)])

    def _wpm_text(self, v):
        v = int(round(float(v)))
        self.wpm_lbl.configure(text=f"{T.ascii_bar(v, 10, 200, 10)} {v}")

    def _typo_text(self, v):
        v = float(v)
        val = "OFF" if v < 0.05 else f"{v:.1f}%"
        self.typo_lbl.configure(text=f"{T.ascii_bar(v, 0, 10, 10)} {val}")

    # ---- AI writer hook ------------------------------------------------
    def _open_ai(self):
        try:
            from .ui.ai_window import open_ai_window
        except Exception as e:
            self._log(f"AI module unavailable: {e}", "err")
            return
        try:
            open_ai_window(self, on_use_text=self._use_ai_text, on_review=self._review_button)
        except Exception as e:
            self._log(f"AI window failed: {e}", "err")

    def _use_ai_text(self, text):
        if self.st != "idle":
            self._log("Cannot replace text while typing", "warn")
            return
        self.textbox.delete("1.0", "end")
        self.textbox.insert("1.0", text)

    # ---- REVIEW FIELD -------------------------------------------------
    # F10 (or [ REVIEW FIELD ] + 3 s countdown) reads the text the user wrote in another app, the
    # local AI improves it, the REVIEW window shows the changes; APPLY IN FIELD arms an edit run
    # that the next START / F8 applies in that field (engine.run_edit). Nothing in the field
    # changes before that.
    def _review_blocks_start(self):
        """No typing while REVIEW reads the field (both would send keys)."""
        if self._review in ("countdown", "grab"):
            self._set_status("REVIEW is reading the field — wait a moment", T.WARN)
            return True
        return False

    def _review_ready(self):
        if self.st != "idle":
            self._log("REVIEW: not while typing — stop it first", "warn")
            return False
        if self._review in ("countdown", "grab", "improve"):
            self._log("REVIEW: already working on it", "dim")
            return False
        return True

    def _hands_free(self):
        """12) F10 REVIEW = HANDS-FREE: no REVIEW window. F10 reads + improves the field, the edits
        are armed by themselves, F10 again applies them and F9 discards them."""
        btn = getattr(self, "review_mode_btn", None)
        return btn is None or btn.get() == "hands-free"

    def _review_hotkey(self):
        """F10 pressed in the target app: read the focused field (once F10 is released). Hands-free:
        with edits armed F10 applies them, while the AI is working F10 cancels it."""
        if self._hands_free() and self.st == "idle":
            if self._edit_job and self._review is None:
                self._log(f"REVIEW: {HK_REVIEW} — applying the edits", "dim")
                self._hotkey_start()
                return
            if self._review == "improve":
                self._review_cancel_ai()
                self._review_token += 1
                self._log(f"REVIEW: cancelled ({HK_REVIEW})", "warn")
                self._review_reset("REVIEW cancelled", T.WARN)
                self._ov_note("cancelled", "CANCEL")
                return
        if not self._review_ready():
            return
        self._review_begin()
        self._review_note = "reading the field..."
        self._set_status("REVIEW — reading the field...", T.WARN)
        self._review_id = self.after(250, self._review_grab)

    def _ov_note(self, note, state=None, secs=5.0):
        """Show a short REVIEW line (and optionally a state word) on the overlay for a few seconds."""
        self._review_note = note
        self._note_until = time.time() + secs
        if state and self.overlay is not None:
            self.overlay.flash(state, secs)
        self._ov_dirty = True

    def _overlay_note(self):
        """The overlay's bottom line while REVIEW is busy / edits are armed / F8 types the clipboard."""
        if self.st != "idle":
            return None
        if self._edit_job:
            n = len(self._edit_job["edits"])
            if self._hands_free():
                return f"{n} EDIT{'S' if n != 1 else ''}: {HK_REVIEW} APPLY · {HK_PAUSE} DISCARD"
            return f"{n} EDIT{'S' if n != 1 else ''}: {HK_START} APPLY · {HK_PAUSE} DISCARD"
        if self._review in ("countdown", "grab", "improve"):
            return self._review_note or None
        if self._review_note and time.time() < self._note_until:
            return self._review_note
        if self._clip_source() and not self._ov_result:
            return f"{HK_START} TYPES THE CLIPBOARD"
        return None

    def _review_button(self):
        """[ REVIEW FIELD ] in the main window / AI window: 3 s to click into the field, then read it."""
        if not self._review_ready():
            return
        self._review_begin()
        self._review = "countdown"
        self.stop_btn.set_enabled(True)
        self._review_countdown(3)

    def _review_begin(self):
        if self._edit_job:
            self._disarm_edits(None)
        self._close_review_win()
        self._review_token += 1
        self._review = "grab"

    def _review_countdown(self, n):
        self._review_id = None
        if self._review != "countdown":
            return
        if n <= 0:
            self._review = "grab"
            self._review_grab()
            return
        self._review_note = f"T-{n}: click into your text"
        self._set_status(f"REVIEW — T-{n}... click into the text you want reviewed", T.WARN)
        self._ov_dirty = True
        self._review_id = self.after(1000, lambda: self._review_countdown(n - 1))

    def _own_window_front(self):
        """True when one of our windows is in front (then select-all/copy would hit our own text)."""
        try:
            if plat.IS_MAC:
                fr = self.overlay.focus_ret if self.overlay is not None else None
                return bool(fr is not None and fr.self_front() is True)
            if os.name == "nt":
                from .hotkeys import win_front
                f = win_front()
                return bool(f and f[1] == os.getpid())
        except Exception:
            pass
        return False

    def _review_grab(self):
        self._review_id = None
        if self._review != "grab":
            return
        if self.st == "idle" and not self._edit_job:
            self.stop_btn.set_enabled(False)
        if self._own_window_front():
            self._review_reset(f"REVIEW — click into your text field first (or press {HK_REVIEW} there)", T.WARN)
            self._ov_note("click into your text field first", "ERROR")
            return
        if self.backend is None:
            try:
                self.backend = make_backend()
            except Exception as e:
                self._review_reset(f"REVIEW — cannot send keys: {e}", T.ERR)
                return
        self._set_status("REVIEW — reading the field...", T.WARN)
        b = self.backend

        def work():
            try:
                g = review.grab_field(b)
            except Exception as e:
                g = review.Grab("", "", f"Reading the field failed: {e}")
            self.events.put(("review_grab", (g,)))
        threading.Thread(target=work, daemon=True, name="ht-review-grab").start()

    def _ev_review_grab(self, g):
        if self._review != "grab":
            return
        if not g.ok:
            self._log(f"REVIEW: {g.error}", "warn")
            self._review_reset("REVIEW — " + g.error, T.WARN)
            if self._hands_free():
                self._ov_note(g.error if len(g.error) <= 40 else g.error[:39] + "…", "ERROR", 8.0)
            return
        self._log(f"REVIEW: read {len(g.text)} chars from the field ({g.method})", "ok")
        self._review_orig = g.text
        self._review_improve(None)

    def _review_improve(self, style):
        """Let the local AI improve the grabbed text in a worker thread (style None: the AI
        settings' improve_style). Model and language are the AI window's."""
        try:
            from .ai import engine as ai_eng
            from .ai import prompts
            from .ai import rewrite
            from .ai import settings as ai_settings
        except Exception as e:
            self._review_fail(f"AI module unavailable: {e}")
            return
        eng = ai_eng.get_engine()
        cfg = eng.settings
        style = style or cfg.get("improve_style") or "clearer"
        if style not in prompts.IMPROVE_STYLES:
            style = "clearer"
        lang = cfg.get("language", "auto")
        lang = prompts.LEGACY_LANG.get(lang, lang)
        if lang not in prompts.LANGUAGES:
            lang = "auto"
        if not eng.available():
            self._review_fail(ai_eng.MISSING_MSG)
            return
        path, name = review.resolve_model(cfg)
        if not path:
            self._review_fail("No AI model installed yet — open AI WRITE > [ MODELS ] and install one.")
            return
        if eng.generating():
            self._review_fail("The AI is busy (AI WRITE window) — try again when it is done.")
            return
        cfg["improve_style"] = style
        try:
            ai_settings.save(cfg)
        except Exception:
            pass
        self._review = "improve"
        self._review_cancel = False
        self._review_token += 1
        tok, text = self._review_token, self._review_orig
        self._review_note = "AI starting..." + (f" ({HK_REVIEW} cancels)" if self._hands_free() else "")
        self._set_status("REVIEW — starting the AI...", T.LAVENDER)
        self._log(f"REVIEW: improving ({style}) with {name or 'the local model'}", "dim")
        q = self.events

        def work():
            stats = {}
            try:
                out = rewrite.improve_text(
                    eng, path, text, style, lang, name,
                    cancelled=lambda: self._review_cancel or tok != self._review_token,
                    on_progress=lambda k, n, _so_far: q.put(("review_progress", (tok, k, n))), stats=stats)
                q.put(("review_done", (tok, style, out, stats, "")))
            except ai_eng.EngineError as e:
                q.put(("review_done", (tok, style, "", {}, str(e))))
            except Exception as e:
                q.put(("review_done", (tok, style, "", {}, f"the AI failed: {e}")))
        threading.Thread(target=work, daemon=True, name="ht-review-ai").start()

    def _ev_review_progress(self, tok, k, n):
        if tok != self._review_token or self._review != "improve" or k >= n:
            return
        msg = f"improving paragraph {k + 1}/{n}..."
        self._review_note = f"AI: paragraph {k + 1}/{n}" + (f" ({HK_REVIEW} cancels)" if self._hands_free() else "")
        self._set_status("REVIEW — " + msg, T.LAVENDER)
        self._log("REVIEW: " + msg, "dim")
        if self._review_win is not None:
            self._review_win.set_busy(True, msg)

    def _ev_review_done(self, tok, style, out, stats, err):
        if tok != self._review_token or self._review != "improve":
            return
        if err:
            self._review_fail(err)
            return
        n = len(review.compute_edits(self._review_orig, out))
        total, done, kept = stats.get("paragraphs", 0), stats.get("done", 0), stats.get("kept", 0)
        if not total:
            msg = "Nothing to improve (needs at least a few words)."
        elif not n:
            msg = ("The model's answers were unusable, nothing changed. Try REDO or another model."
                   if done and kept == done else
                   "No changes suggested — the text already looks fine in this style. Try another STYLE + REDO.")
        else:
            msg = (f"{n} edit{'s' if n != 1 else ''} suggested. Change the improved text if you like, "
                   "then APPLY IN FIELD.")
            if kept:
                msg += f" ({kept} paragraph{'s' if kept != 1 else ''} kept as you wrote {'them' if kept != 1 else 'it'}.)"
        if self._hands_free() and (self._review_win is None or self._review_win._closed):
            self._review_hands_free_done(out, n, msg, style)
            return
        self._review = "window"
        self._log(f"REVIEW: {n} edit{'s' if n != 1 else ''} suggested ({style})", "ok")
        self._set_status(f"REVIEW — {n} edit{'s' if n != 1 else ''} suggested, see the REVIEW window", T.LAVENDER)
        self._open_review_win(out, style, msg)

    def _review_hands_free_done(self, improved, n, msg, style):
        """Hands-free: no window. Arm the edits right away; F10 (or F8) in the field applies them."""
        if not n:
            self._log("REVIEW: " + msg, "dim")
            self._review_reset("REVIEW — " + msg, T.WARN)
            self._ov_note("no changes suggested", "NO EDITS")
            return
        self._log(f"REVIEW: {n} edit{'s' if n != 1 else ''} suggested ({style})", "ok")
        from .locator import normalize
        err = self._arm_edits(normalize(improved), hands_free=True)
        if err:
            self._review_reset("REVIEW — " + err, T.WARN)
            self._ov_note(err[:40], "NO EDITS")

    def _review_fail(self, msg):
        self._log("REVIEW: " + msg, "err")
        if self._hands_free() and (self._review_win is None or self._review_win._closed):
            self._review_reset("REVIEW — " + msg, T.ERR)
            short = msg if len(msg) <= 40 else msg[:39] + "…"
            self._ov_note(short, "ERROR", 8.0)
            return
        w = self._review_win
        if w is not None and not w._closed:
            self._review = "window"
            w.set_busy(False)
            w._info(msg, T.ERR)
            self._set_status("REVIEW — " + msg, T.ERR)
        else:
            self._review_reset("REVIEW — " + msg, T.ERR)

    def _open_review_win(self, improved, style, msg):
        from .ui.review_window import ReviewWindow
        w = self._review_win
        if w is not None and not w._closed:
            w.set_result(improved, msg)
            w._raise_above_master()
            return
        self._review_win = ReviewWindow(self, self._review_orig, improved, style, on_apply=self._review_apply,
                                        on_redo=self._review_redo, on_close=self._review_closed, message=msg,
                                        hotkey=HK_START)

    def _review_redo(self, style):
        if self._review == "improve":
            return
        self._review_improve(style)

    def _review_apply(self, text):
        """APPLY IN FIELD: arm the edits; the next START / F8 applies them. -> error text or None."""
        if self.st != "idle":
            return "Wait until the typing has finished (or STOP it)."
        if self._review == "improve":
            return "The AI is still working."
        from .locator import normalize
        return self._arm_edits(normalize(text))

    def _arm_edits(self, text, hands_free=False):
        """Arm the edits that turn the grabbed text into `text`; the next START / F8 (hands-free:
        also F10) applies them. -> error text or None."""
        edits = review.compute_edits(self._review_orig, text)
        if not edits:
            return "Nothing to change — the improved text is the same as yours."
        self._edit_job = {"original": self._review_orig, "edits": edits}
        self._close_review_win()
        self._review = None
        n = len(edits)
        self.stop_btn.set_enabled(True)
        for s, e, r in edits[:12]:            # what will change, so it can be checked in the LOG
            self._log(f"  {_clip(self._review_orig[s:e])} -> {_clip(r)}", "rev")
        if n > 12:
            self._log(f"  ... and {n - 12} more", "rev")
        if hands_free:
            self._log(f"REVIEW: {n} edit{'s' if n != 1 else ''} ready — {HK_REVIEW} in the field applies them, "
                      f"{HK_PAUSE} discards them", "hi")
        else:
            self._log(f"REVIEW: {n} edit{'s' if n != 1 else ''} ready — click into the field, press {HK_START}", "hi")
        if any("\n" in self._review_orig[s:e] or "\n" in r for s, e, r in edits):
            self._log("REVIEW: some edits retype line breaks with Enter — careful in chat apps, "
                      "where Enter sends the message", "warn")
        if hands_free:
            self._set_status(f"EDITS READY ({n}) — press {HK_REVIEW} in the field to apply, {HK_PAUSE} to discard",
                             T.LAVENDER)
        else:
            self._set_status(f"EDITS READY ({n}) — click into the field and press {HK_START} (or START)", T.LAVENDER)
        if self.overlay is not None:
            self.overlay.flash("EDITS", 3.0)
        self._ov_dirty = True
        return None

    def _review_closed(self):
        """REVIEW window CANCEL / closed: drop the proposal (and stop the AI if it is working)."""
        self._review_win = None
        if self._review == "improve":
            self._review_cancel_ai()
        self._review_token += 1
        self._review = None
        if self.st == "idle" and not self._edit_job:
            self._set_status(READY)

    def _review_cancel_ai(self):
        self._review_cancel = True
        try:
            from .ai import engine as ai_eng
            ai_eng.get_engine().cancel()
        except Exception:
            pass

    def _close_review_win(self):
        w, self._review_win = self._review_win, None
        if w is not None:
            w.close()

    def _disarm_edits(self, msg):
        self._edit_job = None
        if self.st == "idle":
            self.stop_btn.set_enabled(False)
        self._ov_dirty = True
        if msg:
            self._log(msg, "dim")
            self._set_status(READY)

    def _review_reset(self, msg, color=T.WARN):
        if self._review_id is not None:
            try:
                self.after_cancel(self._review_id)
            except Exception:
                pass
            self._review_id = None
        self._review = None
        if self.st == "idle" and not self._edit_job:
            self.stop_btn.set_enabled(False)
        self._ov_dirty = True
        self._set_status(msg, color)

    # ---- overlay ------------------------------------------------------
    def _build_overlay(self):
        pos = (self.cfg.get("overlay_x"), self.cfg.get("overlay_y"))
        self.overlay = StatsOverlay(
            self, pos=pos, on_start=self._overlay_start, on_pause=self._overlay_pause, on_stop=self._stop,
            on_home=self._raise_main, on_close=lambda: self._set_overlay(False), on_moved=self._save_cfg,
            on_press=self._overlay_press, on_release=self._overlay_release)
        if self.cfg.get("overlay", True):
            self.overlay.show()

    def _set_overlay(self, on):
        self.overlay_btn.set("yes" if on else "no")
        if on:
            self.overlay.show()
            self._ov_dirty = True
        else:
            self.overlay.hide()
        self._save_cfg()

    def _raise_main(self):
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def _overlay_start(self):
        """Overlay START. Windows: focus stays in the target app, a short delay suffices. macOS: a click
        on the overlay can move the focus away from the target app for a moment (FocusReturn hands it
        back), so typing starts once another app is frontmost again. Without pyobjc fall back to the
        3 second countdown so the user can click back into the app."""
        if self.st != "idle":
            return
        if plat.IS_MAC:
            if self.overlay is not None and self.overlay.can_return_focus():
                if self._hotkey_start(delay=None):
                    def go():
                        if self.st == "starting":
                            self._begin_typing()

                    def give_up():                # focus never came back: let the user click into it
                        if self.st == "starting":
                            self.st = "countdown"
                            self._countdown(3)
                    self._after_id = self.after(150, lambda: self._after_target_focus(go, give_up))
            else:
                self._start_button()
            return
        self._hotkey_start(delay=300)

    def _overlay_press(self):
        """macOS, mouse-down anywhere on the overlay while typing: hold the typing. The click activates
        Human Typer for a moment and a key sent then never reaches the target app (tools/mac_e2e.sh
        lost one character per PAUSE click before this)."""
        self._hold_kept = False
        if self.st == "typing" and self.engine is not None and not self.engine.paused:
            self.engine.pause()
            self._click_hold = self.engine

    def _overlay_release(self):
        """After the click was handled: PAUSE keeps the hold as a real pause, STOP ends it; any other
        click (drag, stats...) resumes once the focus is back in the target app. If it does not come
        back (e.g. [⌂] raised the main window) the typing stays paused."""
        eng, self._click_hold = self._click_hold, None
        if eng is None or self._hold_kept or eng is not self.engine or not eng.paused:
            return

        def resume():
            if self.engine is eng and eng.paused:
                self._resume_engine(eng)
        self._after_id = self.after(150, lambda: self._after_target_focus(resume, lambda: None))

    def _overlay_pause(self):
        """Overlay PAUSE / RESUME. macOS: RESUME waits until the focus is back in the target app,
        so no keystroke is sent while the click moved it."""
        if self._click_hold is not None:          # PAUSE clicked while typing: the hold becomes the pause
            self._hold_kept = True
            return
        if (plat.IS_MAC and self.st == "typing" and self.engine is not None and self.engine.paused
                and self.overlay is not None and self.overlay.can_return_focus()):
            eng = self.engine

            def go():
                if self.engine is eng and eng.paused:
                    self._resume_engine(eng)
            self._after_id = self.after(150, lambda: self._after_target_focus(go, go))
            return
        self._toggle_pause()

    def _after_target_focus(self, fn, on_timeout, t_end=None, streak=0):
        """Run fn() once another app has been frontmost for ~0.3 s in a row (the click's own
        activation of this app can land a moment late, and keystrokes must not go to us);
        on_timeout() after 2.5 s without that."""
        self._after_id = None
        t_end = time.time() + 2.5 if t_end is None else t_end
        fr = self.overlay.focus_ret if self.overlay is not None else None
        streak = streak + 1 if (fr is not None and fr.self_front() is False) else 0
        if streak >= 3:
            fn()
        elif time.time() >= t_end:
            on_timeout()
        else:
            self._after_id = self.after(100, lambda: self._after_target_focus(fn, on_timeout, t_end, streak))

    def _overlay_state(self):
        if self.st == "idle":
            if self._edit_job:
                return "EDITS"
            if self._review in ("countdown", "grab", "improve"):
                return "REVIEW"
            return self._ov_result or "READY"
        if self.st == "countdown":
            return f"T-{self._countdown_n}"
        if self.st == "starting":
            return "ARMED"
        if self.engine and self.engine.paused:
            return "PAUSED"
        return "REVISING" if self._kind == "revising" else "TYPING"

    def _sync_overlay(self, force=False):
        ov = self.overlay
        if ov is None or not ov.shown:
            return
        now = time.time()
        if not (force or self._ov_dirty or now - self._ov_last >= (0.25 if self.st != "idle" else 1.0)):
            return
        self._ov_dirty, self._ov_last = False, now
        stt = self.stats
        active = self.st != "idle"
        ov.refresh(dict(
            state=self._overlay_state(), pct=self._pct, wpm=stt.wpm(), elapsed=stt.elapsed(),
            eta=stt.eta() if active else None, typed=stt.total if self._ov_result == "DONE" else stt.net_chars(), total=stt.total,
            typos=stt.typos, revs=stt.revisions_text(), active=active, typing=self.st == "typing",
            paused=bool(self.engine and self.engine.paused), hotkeys=self.hotkeys.ok,
            note=self._overlay_note()))

    # ---- art ----------------------------------------------------------
    def _draw_banner(self):
        self.banner_view.paint(self.banner.cells(self._phase, self._hue))

    def _draw_face(self):
        ph = self._phase if self.st != "idle" else self._phase // 2     # slower nebula turn at idle
        self.face_view.paint(self._face.cells(self._face_p, ph, glitch=self.st != "idle"))
        pct = int(self._face_p * 100)
        self.face_cap.configure(text=f"COHERENCE {100 - pct:3d}%  STARDUST {pct:3d}%")

    def _animating(self):
        return self.st != "idle" and not (self.engine and self.engine.paused)

    def _visible(self):
        try:
            return self.state() != "iconic" and bool(self.winfo_viewable())
        except tk.TclError:
            return False

    def _kick_anim(self):
        """Start (or keep) the always-on animation loop: backdrop, banner and face."""
        if self._anim_id is None:
            self._anim_id = self.after(100, self._anim)

    def _on_unmap(self, e):
        if e.widget is self:
            self._minimized = True

    def _on_map(self, e):
        if e.widget is self:
            self._minimized = False

    # ---- keyboard guard -----------------------------------------------
    def _set_guard(self, on):
        """7) KEYBOARD GUARD: while typing, physical keys are blocked (F8/F9 still work), what you
        type while paused is erased on resume, and typing pauses when the target window loses focus.
        Takes effect at the next start; switching it off releases the keyboard at once."""
        self.guard_btn.set("yes" if on else "no")
        self.guard.enabled = bool(on)
        if not on:
            self.guard.engine_state("idle")
        elif self.st != "idle":
            self._log("KEYBOARD GUARD: active from the next start", "dim")
        self._save_cfg()

    def _guard_warn_once(self, key, text):
        if key not in self._guard_warned:
            self._guard_warned.add(key)
            self._log(text, "warn")

    def _guard_for_run(self):
        """The guard for a new engine (None while the setting is off); logs what cannot work."""
        g = self.guard
        if not g.enabled:
            return None
        mode = self.hotkeys.mode
        if mode is None:
            self._guard_warn_once("off", "KEYBOARD GUARD: hotkeys are off - keys are NOT blocked "
                                         "or tracked (focus guard only)")
        elif mode == "listen":
            self._guard_warn_once("listen", "KEYBOARD GUARD: listen-only event tap cannot block keys "
                                            "(grant Accessibility) - pause tracking + focus guard only")
        if g.focus is not None and not g.focus.available:
            self._guard_warn_once("focus", "KEYBOARD GUARD: focus guard unavailable on this system")
        self._guard_refresh(force=True)
        return g

    def _guard_refresh(self, force=False):
        """Tk thread. macOS asks NSWorkspace only here (never on the engine/hook threads): cache the
        frontmost app for the focus guard and our window rectangles for the click check."""
        if not plat.IS_MAC:
            return
        now = time.time()
        if not force and now - self._guard_t < 0.1:
            return
        self._guard_t = now
        if self.guard.focus is not None:
            self.guard.focus.refresh()
        rects = []
        wins = [self] + [w for w in self.winfo_children() if isinstance(w, tk.Toplevel)]
        for w in wins:
            try:
                if w.winfo_ismapped():
                    x, y = w.winfo_rootx(), w.winfo_rooty()
                    rects.append((x, y, x + w.winfo_width(), y + w.winfo_height()))
            except Exception:
                pass
        self._own_rects = rects

    def _resume_engine(self, eng):
        self._guard_refresh(force=True)           # the focus guard sees the app in front right now
        eng.resume()

    def _set_animation(self, on):
        """ANIMATION off freezes the galaxy, banner and face on their current frame (no CPU)."""
        self.anim_btn.set("on" if on else "off")
        self._save_cfg()

    def _anim(self):
        self._anim_id = None
        typing = self._animating()
        delay = 400
        if self.anim_btn.get() == "off" and self._phase > 0:
            pass                                   # frozen; keep polling cheaply for the toggle
        elif self._visible() and not self._minimized:
            self._phase += 1
            self._hue = (self._hue + (0.01 if typing else 0.004)) % 2.0
            self.bg.step(typing)
            if self._phase % 2 == 0:
                self._draw_banner()
            if self._phase % (2 if typing else 4) == 0:
                self._draw_face()
            delay = 120 if typing else 160
        self._anim_id = self.after(delay, self._anim)

    def _blink(self):
        self._cursor_on = not self._cursor_on
        self._render_status()
        self.after(530, self._blink)

    # ---- log / stream -------------------------------------------------
    def _log(self, text, tag=None):
        if tag is None:
            up = text.upper()
            if "TYPO" in up or "FIX" in up or "ERROR" in up or "GUARD" in up or "LOST FOCUS" in up:
                tag = "warn"
            elif "REV" in up:
                tag = "rev"
            elif "✓" in text or "OK" in up:
                tag = "ok"
            elif "✗" in text or "FAIL" in up:
                tag = "err"
        stamp = time.strftime("%M:%S", time.gmtime(max(0, time.time() - self._t0))) if self._t0 else "--:--"
        self._log_lines = (self._log_lines + [(stamp, text, tag)])[-LOG_N:]
        self._render_log()

    def _render_log(self):
        """Paint the last LOG_N lines on the galaxy and keep the backdrop out from under them."""
        geom = getattr(self, "_log_geom", None)
        if not geom:
            return
        tx, ty, lh, xmax = geom
        sw = T.font(8).measure("00:00 ")
        rects = []
        lines = self._log_lines[-LOG_N:]
        for i, (st_lbl, tx_lbl) in enumerate(self._log_items):
            if i < len(lines):
                stamp, text, tag = lines[i]
                text = text if len(text) <= self._log_cols - 6 else text[:self._log_cols - 7] + "…"
                st_lbl.configure(text=stamp)
                tx_lbl.configure(text=text, fg=self._log_colors.get(tag, T.TEXT))
                st_lbl.moveto(tx, ty + i * lh)
                tx_lbl.moveto(tx + sw, ty + i * lh)
                b = tx_lbl.bbox()
                rects.append((tx, ty + i * lh, (b[2] if b else tx + sw), ty + (i + 1) * lh))
            else:
                st_lbl.configure(text="")
                tx_lbl.configure(text="")
        self.bg.set_mask(self._base_trects + rects, self._opaque)

    def _push_char(self, ch):
        if ch == "\b":
            self._stream = self._stream[:-1]
            self._ntypos += 1
        else:
            self._stream = (self._stream + ("↵" if ch == "\n" else "⇥" if ch == "\t" else ch))[-120:]
            self._nchars += 1
        self._stream_dirty = True

    def _refresh_stream(self):
        if self._stream_dirty:
            self._stream_dirty = False
            tail = self._stream[-max(STREAM_W, getattr(self, "_log_cols", STREAM_W) - 12):]
            self.stream_lbl.configure(text=f"> typing: {tail}_")

    def _epoch(self):
        el = max(1e-3, time.time() - self._t0)
        wpm = self._nchars / 5.0 / (el / 60.0)
        err = self._ntypos / max(1, self._nchars)
        self._last_epoch += 1
        self._log(f"EPOCH: {self._last_epoch} // AVG WPM: {wpm:.1f}", "hi")
        self._log(f"ERROR: {err:.2e}", "warn" if err > 0 else "dim")

    # ---- helpers ------------------------------------------------------
    def _set_status(self, text, color=T.ACCENT):
        self._status_color = color
        self._status_text = text
        self._render_status()

    def _render_status(self):
        self.status.configure(text=self._fit_status(self._status_text) + ("█" if self._cursor_on else " "),
                              fg=self._status_color)

    def _fit_status(self, text):
        """Cut a status line that would run past the STATUS box (long macOS permission errors)."""
        room = getattr(self, "_status_room", 0)
        if room <= 0:
            return text
        key = (text, room)
        if getattr(self, "_status_fit", (None, None))[0] != key:
            f = T.font(11, True)
            out = text
            if f.measure(text + "█") > room:
                while out and f.measure(out + "…█") > room:
                    out = out[:-1]
                out = out.rstrip() + "…"
            self._status_fit = (key, out)
        return self._status_fit[1]

    def _set_progress(self, pct):
        n = int(BAR_W * pct / 100)
        self.bar.configure(text=f"[{'#' * n}{'.' * (BAR_W - n)}] {pct:3d}%")

    def _set_editing(self, enabled):
        self.textbox.configure(state="normal" if enabled else "disabled")
        self.paste_btn.set_enabled(enabled)
        self.clear_btn.set_enabled(enabled)

    def _paste(self):
        try:
            txt = self.clipboard_get()
        except Exception:
            return
        self.textbox.delete("1.0", "end")
        self.textbox.insert("1.0", txt)

    def _clear(self):
        self.textbox.delete("1.0", "end")

    def _settings(self) -> Settings:
        kw = dict(wpm=float(self.wpm_var.get()),
                  typo_rate=float(self.typo_var.get()) / 100.0,
                  revise_mode=MODES.get(self.mode_btn.get(), "random"))
        try:
            return Settings(locate_mode=self.locate_btn.get(), **kw)
        except TypeError:       # engine without locate_mode yet
            return Settings(**kw)

    def _text(self) -> str:
        return self.textbox.get("1.0", "end-1c")

    # ---- start / stop -------------------------------------------------
    def _start_button(self):
        if self.st != "idle" or self._review_blocks_start():
            return
        if not self._load_clipboard_source():
            return
        if not self._text().strip() and not self._edit_job:
            self._set_status("NO INPUT — paste some text first", T.WARN)
            return
        self._enter_active("countdown")
        self._countdown(3)

    def _countdown(self, n):
        if self.st != "countdown":
            return
        if n <= 0:
            self._begin_typing()
            return
        self._countdown_n = n
        self._ov_dirty = True
        self._set_status(f"ARMED — T-{n}... click into the target field", T.WARN)
        self._after_id = self.after(1000, lambda: self._countdown(n - 1))

    def _hotkey_start(self, delay=250):
        """Arm and start typing after `delay` ms (None: the caller schedules it). False if no text."""
        if self._review_blocks_start():
            return False
        if not self._load_clipboard_source():
            return False
        if not self._text().strip() and not self._edit_job:
            self._set_status("NO INPUT — paste some text first", T.WARN)
            if self.overlay:
                self.overlay.flash("NO TEXT")
                self._ov_dirty = True
            return False
        self._enter_active("starting")
        self._set_status(f"ARMED — releasing {HK_START}...", T.WARN)
        if delay is not None:
            self._after_id = self.after(delay, self._begin_typing)   # let F8 be released
        return True

    # ---- 13) F8 TYPES: paste box / clipboard ---------------------------
    def _clip_source(self):
        btn = getattr(self, "source_btn", None)
        return btn is not None and btn.get() == "clipboard"

    def _source_changed(self, v):
        self._save_cfg()
        self._ov_dirty = True
        if v == "clipboard":
            self._log(f"{HK_START} now types what is on the clipboard: copy text anywhere, click into the "
                      f"field, press {HK_START}", "hi")
        else:
            self._log(f"{HK_START} types the paste box again", "dim")

    def _load_clipboard_source(self):
        """13) F8 TYPES = CLIPBOARD: the clipboard text replaces the paste box right before typing
        starts (armed REVIEW edits win). False (status + overlay say why) without clipboard text."""
        if self._edit_job or not self._clip_source():
            return True
        try:
            text = self.clipboard_get()
        except (tk.TclError, Exception):
            text = ""
        text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            self._set_status("CLIPBOARD EMPTY — copy some text first", T.WARN)
            if self.overlay is not None:
                self.overlay.flash("NO CLIP")
                self._ov_dirty = True
            return False
        if text != self._text():
            self.textbox.delete("1.0", "end")
            self.textbox.insert("1.0", text)
        self._log(f"CLIPBOARD: typing {len(text)} chars", "dim")
        return True

    def _enter_active(self, state):
        self.st = state
        self._set_editing(False)
        self.start_btn.set_enabled(False)
        self.stop_btn.set_enabled(True)
        self._set_progress(0)
        self._pct = 0
        self._face_p = 0.0
        self._stream = ""
        self._nchars = self._ntypos = self._last_epoch = 0
        self._t0 = time.time()
        self._log_lines = []
        self._render_log()
        self._ov_result = ""
        self._note_until = 0.0          # an old REVIEW note must not come back after the run
        self._ov_dirty = True
        self._begin_stats()
        self._log("TRAINING STARTED", "hi")
        self._kick_anim()

    def _plan_revs(self):
        try:
            return len(parse(self._text()).revisions)
        except Exception:
            return None

    def _begin_stats(self):
        if self._edit_job:
            self.stats.begin(sum(len(r) for _s, _e, r in self._edit_job["edits"]))
            self.stats.rev_total = len(self._edit_job["edits"])
            return
        try:
            plan = parse(self._text())
            total = len(plan.text) + sum(len(r.revised) for r in plan.revisions)
            nrev = len(plan.revisions)
        except Exception:
            total, nrev = len(self._text()), None
        self.stats.begin(total)
        self.stats.rev_total = nrev

    def _begin_typing(self):
        self._after_id = None
        if self.st not in ("starting", "countdown"):
            return
        text = self._text()
        job, self._edit_job = self._edit_job, None          # armed REVIEW edits are used once
        self._run_mode = "edit" if job else "type"
        if self.backend is None:
            try:
                self.backend = make_backend()
            except Exception as e:
                self._finish_ui(f"ERROR — cannot send keys: {e}", T.ERR)
                return
        self.st = "typing"
        self._kind = "typing"
        self._t0 = time.time()
        self.stats.begin(self.stats.total)      # restart the clock when keys actually start flowing
        self.stats.rev_total = len(job["edits"]) if job else self._plan_revs()
        self.pause_btn.set_enabled(True)
        self.pause_btn.configure(text=f"[ {HK_PAUSE} PAUSE ]")
        self._set_status("EDITING 0%" if job else "TYPING 0%", T.ACCENT)
        self._log(f"SETTINGS // WPM: {self.wpm_var.get():.0f} TYPO: {self.typo_var.get():.1f}% "
                  f"LOCATE: {self.locate_btn.get().upper()}", "dim")
        base = dict(on_progress=lambda f: self.events.put(("progress", f)),
                    on_status=lambda k: self.events.put(("status", k)),
                    on_finish=lambda r: self.events.put(("finished", r)))
        extra = dict(on_log=lambda s: self.events.put(("log", s)),
                     on_char=lambda c: self.events.put(("char", c)))
        settings = self._settings()
        guard = self._guard_for_run()
        if guard is not None:
            extra["guard"] = guard
        try:
            self.engine = TypingEngine(self.backend, settings, **base, **extra)
        except TypeError:       # engine without on_log / on_char / guard yet
            self.engine = TypingEngine(self.backend, settings, **base)
        if job:
            self._log(f"REVIEW: applying {len(job['edits'])} edits in the field", "hi")
            self.engine.start_edit(job["original"], job["edits"])
        else:
            self.engine.start(text)

    def _toggle_pause(self):
        self._cancel_resume_countdown()
        if self.st == "typing" and self.engine:
            if self.engine.paused:
                self._resume_engine(self.engine)
            else:
                self.engine.pause()

    def _pause_button(self):
        """Main-window PAUSE / RESUME. RESUME counts down first, like START: the click put Human
        Typer in front, and the keys (and the focus guard) must see the target field again.
        F9 and the overlay still resume at once."""
        if self.st == "typing" and self.engine and self.engine.paused:
            if self._resume_id is not None:                  # clicked again: cancel the countdown
                self._cancel_resume_countdown()
                self._set_status(f"PAUSED — {HK_PAUSE} to resume", T.WARN)
                return
            self._resume_countdown(3, self.engine)
            return
        self._toggle_pause()

    def _resume_countdown(self, n, eng):
        self._resume_id = None
        if self.st != "typing" or self.engine is not eng or not eng.paused:
            return
        if n <= 0:
            self.pause_btn.configure(text=f"[ {HK_PAUSE} PAUSE ]")
            self._resume_engine(eng)
            return
        self._set_status(f"RESUMING — T-{n}... click into the target field", T.WARN)
        self.pause_btn.configure(text=f"[ CANCEL T-{n} ]")
        self._ov_dirty = True
        self._resume_id = self.after(1000, lambda: self._resume_countdown(n - 1, eng))

    def _cancel_resume_countdown(self):
        if self._resume_id is not None:
            try:
                self.after_cancel(self._resume_id)
            except Exception:
                pass
            self._resume_id = None
            if self.engine is not None and self.engine.paused:
                self.pause_btn.configure(text=f"[ {HK_PAUSE} RESUME ]")

    def _stop(self):
        self._cancel_resume_countdown()
        if self.st == "idle":
            if self._review == "countdown":
                self._review_reset("REVIEW cancelled")
            elif self._edit_job:
                self._disarm_edits("REVIEW: edits not applied (cancelled)")
            return
        if self.st in ("starting", "countdown"):
            if self._after_id:
                self.after_cancel(self._after_id)
                self._after_id = None
            self._finish_ui("STOPPED", T.ERR)
        elif self.st == "typing" and self.engine:
            self.engine.stop()

    def _finish_ui(self, message, color=T.ACCENT):
        self.guard.engine_state("idle")           # never leave the keyboard blocked
        self._cancel_resume_countdown()
        self.st = "idle"
        self._run_mode = "type"
        self.engine = None
        self.stats.end()
        self._ov_result = "DONE" if message == "DONE" else "STOPPED"
        self._ov_dirty = True
        self._set_editing(True)
        self.start_btn.set_enabled(True)
        self.pause_btn.set_enabled(False)
        self.pause_btn.configure(text=f"[ {HK_PAUSE} PAUSE ]")
        self.stop_btn.set_enabled(bool(self._edit_job))      # armed REVIEW edits: STOP disarms them
        self._set_status(message, color)
        self._draw_face()
        self.after(6000, self._reset_face)

    def _reset_face(self):
        if self.st == "idle" and self._face_p > 0:
            self._face_p = 0.0
            self._draw_face()
            self._set_status(READY)
            self._set_progress(0)
            self._ov_result, self._pct, self._ov_dirty = "", 0, True

    # ---- event pump (Tk thread) --------------------------------------
    def _poll(self):
        try:
            for _ in range(400):
                kind, val = self.events.get_nowait()
                self._handle(kind, val)
        except queue.Empty:
            pass
        if self.st != "idle" and self.guard.enabled:
            self._guard_refresh()
        self._refresh_stream()
        self._sync_overlay()
        self._update_hint()
        self.after(40 if self.st != "idle" else 100, self._poll)

    def _update_hint(self):
        """Show the 'paste here / AI WRITE' hint only while the paste box is empty."""
        empty = self.textbox._textbox.compare("end-1c", "==", "1.0")
        if empty != self._hint_shown:
            self._hint_shown = empty
            if empty:
                self._hint.place(relx=0.5, rely=0.45, anchor="center")
            else:
                self._hint.place_forget()

    def _handle(self, kind, val):
        if kind != "char":
            self._ov_dirty = True
        if kind == "hotkey":
            if val == "f8":
                if self.st == "idle":
                    self._hotkey_start()
                else:
                    self._stop()
            elif val == "f9":
                if self.st == "idle" and self._edit_job and self._review is None:
                    self._disarm_edits(f"REVIEW: edits discarded ({HK_PAUSE})")
                    self._ov_note("edits discarded", "DISCARD", 3.0)
                else:
                    self._toggle_pause()
            elif val == "f10":
                self._review_hotkey()
        elif kind.startswith("review_"):
            getattr(self, "_ev_" + kind)(*val)
        elif kind == "log":
            self._log(str(val))
            self.stats.on_log(val)
        elif kind == "char":
            self._push_char(val)
            self.stats.on_char(val)
            self.bg.keystroke()
        elif kind == "progress":
            old = self._pct
            self._pct = int(val * 100)
            self._face_p = float(val)
            self._set_progress(self._pct)
            self.stats.on_progress(val)
            if self._pct // 10 > old // 10 and 0 < self._pct < 100:
                self._epoch()
            if self.st == "typing" and not (self.engine and self.engine.paused):
                self._set_status(self._typing_text(), T.LAVENDER if self._kind == "revising" else T.ACCENT)
        elif kind == "status" and self.st == "typing":
            if val == "paused":
                self.stats.pause()
                self.pause_btn.configure(text=f"[ {HK_PAUSE} RESUME ]")
                self._set_status(f"PAUSED — {HK_PAUSE} to resume", T.WARN)
                self._log("PAUSED", "warn")
            else:
                self.stats.resume()
                self.stats.on_status(val)
                self._kind = val
                self.pause_btn.configure(text=f"[ {HK_PAUSE} PAUSE ]")
                self._set_status(self._typing_text(), T.LAVENDER if val == "revising" else T.ACCENT)
                self._kick_anim()
        elif kind == "finished":
            msg, col = {"done": ("DONE", T.ACCENT), "stopped": ("STOPPED", T.ERR)}.get(
                val, ("ERROR while typing", T.ERR))
            if val == "done":
                self._set_progress(100)
                self._face_p = 1.0
                self._log("TRAINING COMPLETE", "ok")
            else:
                self._log(msg, "err")
            self._finish_ui(msg, col)

    def _typing_text(self):
        if self._run_mode == "edit":
            return f"EDITING {self._pct}%"
        return f"REVISING {self._pct}%" if self._kind == "revising" else f"TYPING {self._pct}%"

    # ---- shutdown -----------------------------------------------------
    def _save_cfg(self):
        try:
            data = {
                "wpm": int(round(self.wpm_var.get())),
                "typo_rate": round(float(self.typo_var.get()), 1),
                "revise_mode": MODES.get(self.mode_btn.get(), "random"),
                "locate_mode": self.locate_btn.get(),
                "always_on_top": self.top_btn.get() == "yes",
                "overlay": self.overlay_btn.get() == "yes",
                "animation": self.anim_btn.get() == "on",
                "keyboard_guard": self.guard_btn.get() == "yes",
                "review_mode": self.review_mode_btn.get(),
                "type_source": self.source_btn.get(),
                "last_text": self._text(),
            }
            if self.overlay is not None:
                x, y = self.overlay.position()
                data.update(overlay_x=x, overlay_y=y)
            self.cfg.update(data)
            config.save(self.cfg)
        except Exception:
            pass

    def _on_close(self):
        self._save_cfg()
        if self.engine:
            self.engine.stop()
        self.guard.engine_state("idle")
        self.hotkeys.stop()
        try:
            from .ai import shutdown_ai
            shutdown_ai()
        except Exception:
            pass
        self.destroy()


# ---- hidden `--smoke <log>`: drive the real UI for CI launch checks (no user input needed) --------
SMOKE_TEXT = "smoke test [one][two] 123\nline two"


def smoke_steps(app):
    """(name, action, wait_ms) list exercised by --smoke; also covers the typing worker thread,
    which without the Accessibility permission must fail (or post nothing) without crashing."""
    return [
        ("overlay off", lambda: app._set_overlay(False), 400),
        ("overlay on", lambda: app._set_overlay(True), 400),
        ("animation off", lambda: app._set_animation(False), 400),
        ("animation on", lambda: app._set_animation(True), 400),
        ("open ai window", app._open_ai, 1500),
        ("set text", lambda: app._use_ai_text(SMOKE_TEXT), 300),
        ("fast settings", lambda: (app.wpm_var.set(200), app.typo_var.set(5)), 100),
        ("hotkey f8 start", lambda: app.events.put(("hotkey", "f8")), 2500),
        ("hotkey f9 pause", lambda: app.events.put(("hotkey", "f9")), 800),
        ("hotkey f9 resume", lambda: app.events.put(("hotkey", "f9")), 2500),
        ("hotkey f8 stop", lambda: app.events.put(("hotkey", "f8")), 1500),
        ("overlay start", app._overlay_start, 2500),
        ("stop", app._stop, 1000),
        ("start button", app._start_button, 1500),
        ("stop countdown", app._stop, 500),
    ]


def run_smoke(app, log_path):
    def log(msg):
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass

    steps = smoke_steps(app)
    log(f"SMOKE START v{__version__} hotkeys_ok={app.hotkeys.ok} err={app.hotkeys.error!r}")

    def run(i):
        if i >= len(steps):
            log(f"SMOKE DONE state={app.st}")
            return
        name, fn, wait = steps[i]
        try:
            fn()
            log(f"step {name}: ok (state={app.st})")
        except Exception as e:
            log(f"step {name}: {type(e).__name__}: {e}")
        app.after(wait, lambda: run(i + 1))

    app.after(1500, lambda: run(0))


def diag_report(app):
    """Layout/rendering facts for CI (`--diag <file>`): did the ghost layout run, is the backdrop
    canvas sized and populated, and where did every real widget end up."""
    def geo(w):
        try:
            return {"x": w.winfo_x(), "y": w.winfo_y(), "w": w.winfo_width(), "h": w.winfo_height(),
                    "mapped": bool(w.winfo_ismapped()), "manager": w.winfo_manager()}
        except Exception as e:
            return {"error": repr(e)}

    d = {"version": __version__, "windowingsystem": app.tk.call("tk", "windowingsystem"),
         "tk": str(app.tk.call("info", "patchlevel")), "ctk": ctk.__version__,
         "ctk_window_scaling": ctk.ScalingTracker.get_window_scaling(app),
         "tk_scaling": float(app.tk.call("tk", "scaling")),
         "geometry": app.geometry(), "state": app.state(),
         "screen": [app.winfo_screenwidth(), app.winfo_screenheight()],
         "root": geo(app), "canvas": geo(app._cv), "inp_panel": geo(app.inp_panel)}
    try:
        d["grid_size"] = list(app.grid_size())
        d["grid_rows"] = [list(app.grid_bbox(0, r)) for r in range(4)]
        d["children"] = {str(w): geo(w) for w in app.winfo_children()}
        d["stacking"] = [str(w) for w in app.tk.call("winfo", "children", app._w)]
    except Exception as e:
        d["grid_error"] = repr(e)
    cv = app._cv
    d["canvas_items"] = len(cv.find_all())
    d["canvas_bg_items"] = len(cv.find_withtag("bg"))
    d["bg_grid"] = [app.bg.cols, app.bg.rows]
    d["layout_runs"] = getattr(app, "_layout_runs", 0)
    d["layout_skip"] = getattr(app, "_layout_skip", "never called")
    d["layout_bbox"] = getattr(app, "_layout_bbox", None)
    d["menu_box_bbox"] = cv.bbox(app.menu_box.tag)
    d["status_box_bbox"] = cv.bbox(app.status_box.tag)
    d["start_btn_bbox"] = app.start_btn.bbox()
    d["errors"] = list(getattr(app, "_diag_errors", []))
    try:                                   # macOS permissions as this process sees them + hotkey state
        from .e2e import mac_permissions
        d.update(mac_permissions())
        d["hotkeys_ok"], d["hotkeys_error"] = app.hotkeys.ok, app.hotkeys.error
        d["hotkeys_mode"] = getattr(app.hotkeys, "mode", None)
        from .e2e import setup_info
        d["setup_window"] = setup_info(app)
    except Exception as e:
        d["perm_error"] = repr(e)
    return d


def run_diag(app, path, delay=4000):
    """Hidden `--diag <file>`: record Tk callback exceptions and write diag_report() as JSON."""
    import json
    import traceback
    app._diag_errors = []
    orig = app.report_callback_exception

    def hook(exc, val, tb):
        app._diag_errors.append("".join(traceback.format_exception(exc, val, tb)))
        orig(exc, val, tb)
    app.report_callback_exception = hook

    def write():
        try:
            d = diag_report(app)
        except Exception:
            d = {"diag_error": traceback.format_exc()}
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1, default=str)
        except Exception:
            pass
    app.after(delay, write)


def main(argv=None):
    import sys
    argv = sys.argv[1:] if argv is None else argv
    app = HumanTyperApp()
    if "--e2e" in argv:                        # macOS end-to-end CI test (tools/mac_e2e.sh)
        from .e2e import E2EDriver
        i = argv.index("--e2e")
        E2EDriver(app, argv[i + 1] if i + 1 < len(argv) else "e2e")
    if "--diag" in argv:
        i = argv.index("--diag")
        run_diag(app, argv[i + 1] if i + 1 < len(argv) else "diag.json")
    if "--smoke" in argv:
        i = argv.index("--smoke")
        run_smoke(app, argv[i + 1] if i + 1 < len(argv) else "smoke.log")
    app.mainloop()
