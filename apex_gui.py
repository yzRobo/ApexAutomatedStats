"""
Apex Tracker - desktop UI.

A small Tkinter front-end over apex_tracker.run_watch: Start/Stop the passive
watcher, see live status, the squad's ranks and session RP, and the last logged
game, edit the squad roster (gamertags + optional ALS UIDs) and capture settings
without touching config.json, check for updates, and open the stats dashboard.
It stays strictly passive - it only drives the existing screen-reader; it never
touches the game.

Look and cost: Sun Valley (Windows 11) ttk widgets, a dark title bar matched to
the window, rounded cards and icons drawn ONCE with Pillow (already bundled for
the OCR). Nothing animates; the 500 ms status poll only touches a widget when what
it shows actually changed, so the window adds nothing while a match is running.

Run from source:  py apex_gui.py
Frozen:           ApexTrackerUI.exe
"""

import base64
import ctypes
import io
import os
import sys
import threading
import webbrowser
from datetime import datetime

# A windowed (--noconsole) PyInstaller build has no stdout/stderr; library print()
# calls would then crash. Point them at a sink before anything else runs.
# utf-8 + errors="replace": the default cp1252/strict sink raised UnicodeEncodeError
# on a non-ASCII path or name, turning a diagnostic print into a crash.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, messagebox

try:
    import sv_ttk  # Sun Valley (Win11-style) ttk theme
except ImportError:
    sv_ttk = None

try:
    from PIL import Image, ImageDraw, ImageFont  # bundled: rapidocr needs Pillow
    import brand  # the app mark, same as the web dashboard's
except ImportError:
    Image = ImageDraw = ImageFont = brand = None

import apex_tracker as core

# --------------------------------------------------------------------------- #
# Palette. BG is sv-ttk's dark surface; cards sit one step above it. Status hues
# stay distinct from the blue accent so colour reads as meaning, not decoration.
# --------------------------------------------------------------------------- #
BG = "#1c1c1c"          # window background (sv-ttk dark)
CARD = "#262626"        # raised cards
CHIP = "#303030"        # badges / chips on a card
BORDER = "#333333"
RULE = "#2f2f2f"        # hairlines between rows
INPUT = "#252932"       # fallback (non sv-ttk) theme only
TEXT = "#f3f3f3"
MUTED = "#a3a3a3"
FAINT = "#6f6f6f"
ACCENT = "#4f8cff"      # fallback theme only; sv-ttk draws its own accent
GREEN = "#4cc38a"
AMBER = "#e8a33d"
RED = "#ff6b5b"
GREY = "#7d828c"
GOLD = "#f2c14e"

TIER_COLORS = {
    "rookie": "#9a9a9a", "bronze": "#c98a5a", "silver": "#b8c3d1", "gold": "#e6b450",
    "platinum": "#58c4c9", "diamond": "#6ab0ff", "master": "#b67cff", "predator": "#ff5a5a",
}

# Display-ratio picker. Resolution is auto-detected and auto-scaled, so the only
# thing the user needs to choose is the in-game aspect / layout. Each maps to a
# force_resolution value: "16:9" -> the native-16:9 calibration profile; "16:10"
# -> "" (the base regions, which are tuned for 16:10-in-game on a 16:9 monitor).
NATIVE_16x9_KEY = "1920x1080-native-16x9"
RATIO_OPTIONS = [
    ("16:9 (native) - default", NATIVE_16x9_KEY),
    ("16:10 in-game (on a 16:9 monitor)", ""),
]
RES_BY_RATIO_LABEL = {label: res for label, res in RATIO_OPTIONS}


def _ratio_label_for(force_res):
    """Map a stored force_resolution to its Display-ratio label (default 16:9)."""
    return RATIO_OPTIONS[0][0] if force_res == NATIVE_16x9_KEY else RATIO_OPTIONS[1][0]

# Capture-mode picker: (menu label, (capture.mode, capture.on_demand)).
#   ("monitor", False) = continuous WGC (reliable; the v1.2.x behavior).
#   ("monitor", True)  = on-demand WGC (less fullscreen stutter, BETA - can miss end screens).
#   ("obs", False)     = read the OBS Virtual Camera (zero game overhead, needs OBS).
CAPTURE_MODES = [
    ("Continuous - reliable (default)", ("monitor", False)),
    ("On-demand - less stutter (BETA)", ("monitor", True)),
    ("OBS Virtual Camera - zero stutter (needs OBS)", ("obs", False)),
]
SETTING_BY_LABEL = {label: setting for label, setting in CAPTURE_MODES}


def _label_for_setting(mode, on_demand):
    """Map a (mode, on_demand) config pair to its picker label. OBS ignores
    on_demand; unknown combos fall back to the first (continuous) option."""
    if mode == "obs":
        return CAPTURE_MODES[2][0]
    for label, (m, od) in CAPTURE_MODES:
        if m == mode and od == bool(on_demand):
            return label
    return CAPTURE_MODES[0][0]

# Status state -> (dot color, headline, subline when there's no detail to show)
STATE_UI = {
    "starting": (GREY, "Starting…", "Opening the capture"),
    "waiting":  (AMBER, "Waiting for Apex", "Start Apex or bring it on screen"),
    "watching": (GREEN, "Watching", "Capture OK"),
    "stale":    (AMBER, "Capture stale", "Is Apex visible?"),
    "stopped":  (GREY, "Stopped", "Press Start to track your games"),
    "idle":     (GREY, "Ready", "Press Start to track your games"),
}

_UNSET = object()  # distinguishes "no update result yet" from "check failed (None)"

# --------------------------------------------------------------------------- #
# "All settings" editor schema. Each field: (config path, type, label, help).
# Paths use dots for nesting (e.g. "capture.throttle_ms"). This is the curated
# set of user-tunable knobs WITH their help text; deliberately omitted are (a)
# things the main window already edits (roster/UIDs, display ratio, capture mode,
# dashboard URL) to keep one source of truth, and (b) the region-calibration
# matrices (detect/header/columns/rows/profiles) which belong to `calibrate` /
# CALIBRATION.md and would be error-prone to hand-edit here.
# --------------------------------------------------------------------------- #
SETTINGS_GROUPS = [
    ("General", [
        ("poll_seconds", "float", "Poll interval (seconds)",
         "How often the watcher checks the screen during play. 1.0 is plenty."),
        ("settle_seconds", "float", "Settle delay (seconds)",
         "Wait after the summary banner appears before reading it, so placement and "
         "stats finish drawing (prevents blank/partial rows)."),
        ("heartbeat_seconds", "int", "Heartbeat (seconds)",
         "How often the status shows a 'still watching' tick. 0 disables it."),
        ("low_priority", "bool", "Run at below-normal priority",
         "Let Windows favour Apex over the tracker. Recommended on."),
        ("name_match_cutoff", "float", "Name match cutoff (0-1)",
         "How close an OCR'd name must be to a known gamertag to snap to it. "
         "Higher = stricter."),
        ("owner_name", "str", "Your roster name (optional)",
         "Who plays on this PC. The summary always shows you in the middle card, so a "
         "middle name that misreads (e.g. 'FK') logs as you. Leave blank to work it "
         "out from your recent matches."),
    ]),
    ("Ranked & RP", [
        ("ranked_detect_enabled", "bool", "Detect ranked vs pub matches",
         "Read the top-right HUD rank badge during play to hint each match as "
         "ranked or pub. In RP v2 this is a resolve-time HINT, not a gate: RP is "
         "collected for every match, and an observed RP change proves 'ranked' even "
         "if the badge was missed. Run supabase_migration_ranked.sql before turning "
         "this on, or Supabase will reject the new column."),
        ("ranked_check_seconds", "int", "Ranked check interval (seconds)",
         "Seconds between rank-badge checks during gameplay. 20-30 is plenty; the "
         "badge is on screen the whole match."),
        ("rank_poll_seconds", "int", "ALS poll interval (seconds)",
         "How often the ALS rank tracker polls each player's RP into the ledger "
         "(powers session RP + per-match resolution). 30 is a good default; EA's "
         "~2-3 min cache bounds freshness. Needs ALS_API_KEY."),
    ]),
    ("Capture (advanced)", [
        ("capture.throttle_ms", "int", "Capture throttle (ms)",
         "Caps how often the screen grab refreshes (monitor/window modes). Higher "
         "= less fullscreen stutter, slightly slower to notice the end screen."),
        ("capture.monitor_index", "int", "Monitor index",
         "Which monitor to capture if Apex's window isn't found (1-based)."),
        ("capture.idle_probe_seconds", "int", "On-demand probe interval (seconds)",
         "On-demand mode only: how often to briefly glance for the end screen."),
        ("capture.debug_log", "bool", "Write capture debug log",
         "Append capture-probe details to debug/tracker_debug.log for troubleshooting."),
        ("capture.video_device_name", "str", "OBS camera name",
         "OBS mode: substring of the virtual-camera device name to auto-find."),
        ("capture.video_device_index", "int", "OBS camera index (-1 = auto)",
         "OBS mode: force a specific device index, or -1 to auto-detect by name."),
        ("capture.video_width", "int", "OBS capture width",
         "OBS mode: width to request from the virtual camera. Match your OBS canvas."),
        ("capture.video_height", "int", "OBS capture height",
         "OBS mode: height to request from the virtual camera."),
    ]),
    ("Output", [
        ("csv_path", "str", "CSV file path",
         "Where matches are written. A bare filename sits next to the app."),
        ("new_file_each_run", "bool", "New CSV each run",
         "Start a fresh timestamped CSV every time you press Start, instead of one "
         "running file that accumulates every match."),
    ]),
]


def _cfg_get(cfg, path):
    """Read a dotted config path (e.g. 'capture.throttle_ms'), or None if absent."""
    cur = cfg
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _cfg_set(cfg, path, value):
    """Write a dotted config path, creating intermediate dicts as needed."""
    parts = path.split(".")
    cur = cfg
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


# --------------------------------------------------------------------------- #
# Small formatting helpers for the live view.
# --------------------------------------------------------------------------- #
def _tier_key(tier):
    t = (tier or "").lower()
    for key in TIER_COLORS:
        if key in t:
            return key
    return None


def _tier_text(tier, div):
    """'Platinum', 2 -> 'PLAT 2'; 'Apex Predator' -> 'PRED'; unknown -> '—'."""
    key = _tier_key(tier)
    if key is None:
        return "—"
    short = {"platinum": "PLAT", "predator": "PRED", "diamond": "DIA"}.get(key, key.upper())
    return f"{short} {div}" if div and key not in ("master", "predator") else short


def _num(x):
    """An int from an int / float / numeric string, else None (bools excluded)."""
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, (int, float)):
        return int(round(x))
    try:
        return int(float(str(x).replace(",", "").strip()))
    except ValueError:
        return None


def _fmt(x, empty="—"):
    """1,490-style number, or *empty* when there's no value."""
    n = _num(x)
    return f"{n:,}" if n is not None else empty


def _signed(n):
    """+55 / −32 / 0 with a real minus sign."""
    return f"+{n}" if n > 0 else (f"\u2212{-n}" if n < 0 else "0")


def _delta(x, empty="—"):
    """(text, colour) for an RP change; FAINT placeholder when unknown."""
    n = _num(x)
    return (_signed(n), _delta_color(n)) if n is not None else (empty, FAINT)


def _delta_color(n):
    return GREEN if n > 0 else (RED if n < 0 else MUTED)


# --------------------------------------------------------------------------- #
# Drawing: everything below is rendered once with Pillow and cached, then shown
# as a plain Tk photo image (PNG data - no ImageTk dependency).
# --------------------------------------------------------------------------- #
# The cache only saves re-rendering: every widget showing an image also keeps its
# own reference (Tk drops an image once Python holds none), so clearing is safe.
_IMG_CACHE = {}


def _photo(im):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


def _cached(key, make):
    if key not in _IMG_CACHE:
        if len(_IMG_CACHE) > 400:
            _IMG_CACHE.clear()
        _IMG_CACHE[key] = make()
    return _IMG_CACHE[key]


def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    """Blend colour a toward b by t (0..1), as '#rrggbb'."""
    ra, rb = _hex(a), _hex(b)
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(ra, rb))


def _corner_tile(r, fill, outline, bg):
    """An antialiased (2r+2)-square rounded tile; its quadrants become corners."""
    ss, t = 4, 2 * r + 2
    tile = Image.new("RGB", (t * ss, t * ss), bg)
    ImageDraw.Draw(tile).rounded_rectangle(
        (0, 0, t * ss - 1, t * ss - 1), r * ss, fill=fill,
        outline=outline, width=ss if outline else 0)
    return tile.resize((t, t), Image.LANCZOS)


def _round_rect(w, h, r, fill, outline, bg):
    """A w x h rounded rectangle as a photo image: AA corners pasted onto a flat
    body, so a resize costs a few small pastes, not a supersampled redraw."""
    def make():
        rr = max(1, min(r, w // 2 - 1, h // 2 - 1))
        tile = _corner_tile(rr, fill, outline, bg)
        im = Image.new("RGB", (w, h), fill)
        if outline:
            ImageDraw.Draw(im).rectangle((0, 0, w - 1, h - 1), outline=outline)
        t, half = tile.size[0], rr + 1
        im.paste(tile.crop((0, 0, half, half)), (0, 0))
        im.paste(tile.crop((t - half, 0, t, half)), (w - half, 0))
        im.paste(tile.crop((0, t - half, half, t)), (0, h - half))
        im.paste(tile.crop((t - half, t - half, t, t)), (w - half, h - half))
        return _photo(im)
    return _cached(("rr", w, h, r, fill, outline, bg), make)


def _dot(color, bg, glow):
    """Status dot; active states get a soft halo."""
    def make():
        ss, s = 4, 18
        im = Image.new("RGB", (s * ss, s * ss), bg)
        d = ImageDraw.Draw(im)
        if glow:
            d.ellipse((0, 0, s * ss - 1, s * ss - 1), fill=_mix(bg, color, 0.22))
        d.ellipse((4 * ss, 4 * ss, (s - 4) * ss - 1, (s - 4) * ss - 1), fill=color)
        return _photo(im.resize((s, s), Image.LANCZOS))
    return _cached(("dot", color, bg, glow), make)


_ICON_FONTS = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", f)
               for f in ("SegoeIcons.ttf", "segmdl2.ttf")]
GLYPH = {"play": "\uE768", "stop": "\uE71A", "settings": "\uE713", "live": "\uE80F",
         "open": "\uE8A7", "camera": "\uE722", "doc": "\uE8A5", "refresh": "\uE72C",
         "download": "\uE896", "warn": "\uE7BA", "add": "\uE710", "delete": "\uE74D",
         "save": "\uE74E", "people": "\uE716"}


def _icon(name, color, size=14):
    """A Windows icon-font glyph (Segoe Fluent Icons, or MDL2 on Windows 10) as a
    transparent image; None when neither font is present."""
    def make():
        path = next((p for p in _ICON_FONTS if os.path.exists(p)), None)
        if path is None or Image is None:
            return None
        font = ImageFont.truetype(path, size)
        pad = 2
        im = Image.new("RGBA", (size + pad * 2, size + pad * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        x0, y0, x1, y1 = d.textbbox((0, 0), GLYPH[name], font=font)
        d.text(((im.width - (x1 - x0)) / 2 - x0, (im.height - (y1 - y0)) / 2 - y0),
               GLYPH[name], font=font, fill=color)
        return _photo(im)
    if Image is None:
        return None
    return _cached(("icon", name, color, size), make)


def style_titlebar(win, color=BG):
    """Dark title bar matched to the window (Windows 11; dark-only on Windows 10).
    Pure window attributes set once - no cost after."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        if dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(on), 4) != 0:
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(on), 4)  # older Win10
        r, g, b = _hex(color)
        ref = ctypes.c_int(r | g << 8 | b << 16)
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(ref), 4)  # caption colour
        edge = ctypes.c_int(0x33 | 0x33 << 8 | 0x33 << 16)
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(edge), 4)  # border colour
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Widgets
# --------------------------------------------------------------------------- #
class Fonts:
    """Windows 11 Segoe UI Variable when present, plain Segoe UI otherwise."""

    def __init__(self, root):
        fam = set(tkfont.families(root))
        var = "Segoe UI Variable Display" in fam
        disp = "Segoe UI Variable Display Semibold" if var else "Segoe UI Semibold"
        text = "Segoe UI Variable Text" if var else "Segoe UI"
        bold = "Segoe UI Variable Text Semibold" if var else "Segoe UI Semibold"
        small = "Segoe UI Variable Small" if var else "Segoe UI"
        self.brand = (disp, 13)
        self.hero = (disp, 19)
        self.title = (disp, 12)
        self.num = (disp, 20)
        self.badge = (disp, 15)
        self.body = (text, 10)
        self.bold = (bold, 10)
        self.small = (small, 9)
        self.cap = (bold, 8)


class Card(tk.Canvas):
    """A rounded card. Put children in ``.body``; the card follows its height."""

    def __init__(self, parent, pad=16, radius=10, fill=CARD, outline=BORDER, bg=BG):
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0, height=2 * pad)
        self.pad, self.radius, self.fill, self.outline, self.pbg = pad, radius, fill, outline, bg
        self.body = tk.Frame(self, bg=fill)
        self._win = self.create_window(pad, pad, window=self.body, anchor="nw")
        self._img_id, self._size = None, None
        self.bind("<Configure>", self._on_canvas)
        self.body.bind("<Configure>", self._on_body)

    def _on_canvas(self, e):
        self.itemconfigure(self._win, width=max(1, e.width - 2 * self.pad))
        self._redraw()

    def _on_body(self, _e):
        h = self.body.winfo_reqheight() + 2 * self.pad
        if int(float(self.cget("height"))) != h:
            self.configure(height=h)
        self._redraw()

    def _redraw(self):
        w, h = self.winfo_width(), int(float(self.cget("height")))
        if w < 8 or (w, h) == self._size or Image is None:
            return
        self._size = (w, h)
        img = self._img = _round_rect(w, h, self.radius, self.fill, self.outline, self.pbg)
        if self._img_id is None:
            self._img_id = self.create_image(0, 0, image=img, anchor="nw")
            self.tag_lower(self._img_id)
        else:
            self.itemconfigure(self._img_id, image=img)


_FONTS = {}


def _font_obj(spec):
    if spec not in _FONTS:
        _FONTS[spec] = tkfont.Font(font=spec)
    return _FONTS[spec]


class Pill(tk.Canvas):
    """A rounded label (rank tier, RANKED tag, placement badge)."""

    def __init__(self, parent, font, bg=CARD, height=None, width=None, radius=None):
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0, width=1, height=1)
        self.font, self.pbg = font, bg
        self.fixed_h, self.fixed_w, self.radius = height, width, radius
        self._state = self._img = None

    def show(self, text, fg=TEXT, fill=CHIP):
        state = (text, fg, fill)
        if state == self._state:
            return
        self._state = state
        self.delete("all")
        if not text:
            self.configure(width=1, height=1)
            return
        f = _font_obj(self.font)
        h = self.fixed_h or f.metrics("linespace") + 4
        w = self.fixed_w or f.measure(text) + 16
        r = self.radius if self.radius is not None else h // 2
        if Image is not None:
            self._img = _round_rect(w, h, r, fill, None, self.pbg)
            self.create_image(0, 0, image=self._img, anchor="nw")
        self.create_text(w // 2, h // 2, text=text, fill=fg, font=self.font)
        self.configure(width=w, height=h)


class ScrollArea(tk.Frame):
    """A vertically scrolling area whose scrollbar only appears when needed."""

    _wheel_bound = False

    def __init__(self, parent, bg=BG):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self._vsb_on = False
        self.inner.bind("<Configure>", lambda e: self._sync())
        self.canvas.bind("<Configure>", self._on_canvas)
        # One app-wide wheel handler scrolls whichever area is under the pointer
        # (Enter/Leave on the canvas would fire on its own children).
        if not ScrollArea._wheel_bound:
            self.bind_all("<MouseWheel>", ScrollArea._route, add="+")
            ScrollArea._wheel_bound = True

    def _on_canvas(self, e):
        self.canvas.itemconfigure(self._win, width=e.width)
        self._sync()

    def _sync(self):
        h = self.inner.winfo_reqheight()
        self.canvas.configure(scrollregion=(0, 0, self.inner.winfo_reqwidth(), h))
        need = h > self.canvas.winfo_height() + 1
        if need and not self._vsb_on:
            self.vsb.pack(side="right", fill="y")
        elif not need and self._vsb_on:
            self.vsb.pack_forget()
            self.canvas.yview_moveto(0)
        self._vsb_on = need

    @staticmethod
    def _route(ev):
        try:
            w = ev.widget.winfo_containing(ev.x_root, ev.y_root)
        except (AttributeError, KeyError, tk.TclError):
            return
        if isinstance(w, (ttk.Treeview, ttk.Combobox)):
            return  # they scroll themselves
        while w is not None:
            if isinstance(w, ScrollArea):
                if w._vsb_on:
                    w.canvas.yview_scroll(int(-ev.delta / 120), "units")
                return
            w = w.master


class Link(tk.Label):
    """A quiet text button: muted, brightens on hover."""

    def __init__(self, parent, text, command, font, icon=None, bg=BG):
        self._icons = (_icon(icon, MUTED, 13), _icon(icon, TEXT, 13)) if icon else (None, None)
        super().__init__(parent, text=text, bg=bg, fg=MUTED, font=font, cursor="hand2",
                         image=self._icons[0] or "", compound="left", padx=2)
        self.command, self.enabled, self.color = command, True, MUTED
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.command and self.command())

    def _hover(self, on):
        if self.enabled:
            self.config(fg=TEXT if on else self.color, image=self._icons[1 if on else 0] or "")

    def set(self, text=None, command=None, enabled=None, color=None):
        if text is not None:
            self.config(text=text)
        if command is not None:
            self.command = command
        if color is not None:
            self.color = color
        if enabled is not None:
            self.enabled = enabled
        if enabled is not None or color is not None:
            self.config(fg=self.color if self.enabled else FAINT,
                        cursor="hand2" if self.enabled else "")


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = core.load_config()
        self._thread = None
        self._stop = None
        self._running = False
        self._latest = {"state": "idle", "event": "tick"}
        self._update_result = _UNSET  # set by the update-check thread (may be None)
        self._update_silent = False   # True = startup auto-check (quiet unless update)
        self._dirty = False  # unsaved settings changes
        self._shown = {}     # widget -> last config, so the poll only touches changes
        self._sigs = {}      # section -> last data signature (rebuilt rows)
        self._squad_names, self._squad_cells = None, []
        self._last_struct, self._last_rp_cells = None, []

        root.title("Apex Tracker")
        # Fit the window to the screen so nothing is pushed off a short display or
        # by DPI scaling; both pages scroll for anything taller.
        _sh = root.winfo_screenheight()
        root.geometry(f"540x{min(930, max(600, _sh - 110))}")
        root.minsize(480, 560)
        self.bg = BG
        self._apply_theme()
        self.f = Fonts(root)
        self._icons()
        self._build()
        style_titlebar(root)
        self._set_running(False)
        self._refresh()  # start the 500ms UI poll
        # Quietly check for a newer release on launch; only surfaces (as a
        # one-click "Update" link) if one exists.
        self.root.after(2000, lambda: self.check_updates(silent=True))

    # ------------------------------------------------------------------ theme
    def _apply_theme(self):
        """Sun Valley (Windows 11) ttk theme for the controls; the live view is
        drawn with plain Tk on our own palette. Falls back to a flat clam dark
        theme if sv-ttk isn't installed, so the app still runs."""
        style = ttk.Style()
        if sv_ttk is not None:
            sv_ttk.set_theme("dark")
        else:
            try:
                style.theme_use("clam")
            except tk.TclError:
                pass
            style.configure(".", background=BG, foreground=TEXT,
                            fieldbackground=INPUT, bordercolor=BORDER)
            for s in ("TFrame", "TLabel", "TLabelframe", "TCheckbutton"):
                style.configure(s, background=BG, foreground=TEXT)
        self.root.configure(bg=BG)
        style.configure("Switch.TCheckbutton", background=CARD)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"))
        self.nav_style = "Toggle.TButton" if sv_ttk is not None else "TRadiobutton"
        self._brand = None
        if brand is not None:
            try:
                self._brand = [_photo(brand.tile(n)) for n in (64, 48, 32, 24, 16)]
                self.root.iconphoto(True, *self._brand)  # window + taskbar
            except Exception:
                self._brand = None

    def _icons(self):
        self.ic = {
            "play": _icon("play", "#1c1c1c", 13), "play_off": _icon("play", FAINT, 13),
            "stop": _icon("stop", TEXT, 13), "stop_off": _icon("stop", FAINT, 13),
            "open": _icon("open", TEXT, 13), "live": _icon("live", TEXT, 13),
            "settings": _icon("settings", TEXT, 13), "add": _icon("add", TEXT, 12),
            "delete": _icon("delete", TEXT, 12), "save": _icon("save", "#1c1c1c", 13),
            "warn_amber": _icon("warn", AMBER, 14), "warn_red": _icon("warn", RED, 14),
            "people": _icon("people", MUTED, 14),
        }

    def _img(self, name):
        return self.ic.get(name) or ""

    def _img_states(self, name, off):
        """A ttk image spec with a dimmed disabled state ('' if no icon font)."""
        on, dim = self.ic.get(name), self.ic.get(off)
        return (on, "disabled", dim) if on and dim else (on or "")

    # ------------------------------------------------------------------ build
    def _label(self, parent, text="", font=None, fg=TEXT, bg=CARD, **kw):
        kw.setdefault("anchor", "w")
        kw.setdefault("justify", "left")
        return tk.Label(parent, text=text, font=font or self.f.body, fg=fg, bg=bg, **kw)

    def _wrap(self, label, container, minus=0):
        """Keep a label's wraplength equal to its container's width."""
        container.bind("<Configure>",
                       lambda e: label.config(wraplength=max(120, e.width - minus)), add="+")

    def _build(self):
        f = self.f
        # Header: brand + page switch.
        # Same lockup as the web dashboard's sidebar: glowing logo tile, name, tagline.
        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", padx=20, pady=(12, 10))
        lockup = tk.Frame(head, bg=BG)
        lockup.pack(side="left")
        if self._brand:
            img, m = brand.header_image(36, BG)
            self._brand_header = _photo(img)
            # The glow spills past the tile; negative-margin it so the tile itself
            # lines up with the cards below.
            tk.Label(lockup, image=self._brand_header, bg=BG, bd=0).pack(side="left")
            head.pack_configure(padx=(20 - m, 20), pady=(12 - m // 2, 10 - m // 2))
        words = tk.Frame(lockup, bg=BG)
        words.pack(side="left", padx=(10 if not self._brand else 12 - m, 0))
        self._label(words, "Apex Tracker", f.brand, bg=BG).pack(anchor="w")
        self._label(words, "Squad Performance", f.small, MUTED, bg=BG).pack(anchor="w")

        nav = tk.Frame(head, bg=BG)
        nav.pack(side="right")
        self.page_var = tk.StringVar(value="live")
        self.nav_live = ttk.Radiobutton(nav, text=" Live", image=self._img("live"),
                                        compound="left", value="live", variable=self.page_var,
                                        style=self.nav_style, command=self._show_page)
        self.nav_live.pack(side="left", padx=(0, 6))
        self.nav_settings = ttk.Radiobutton(nav, text=" Settings", image=self._img("settings"),
                                            compound="left", value="settings",
                                            variable=self.page_var, style=self.nav_style,
                                            command=self._show_page)
        self.nav_settings.pack(side="left")

        # Footer (packed before the pages so it always keeps its space).
        foot = tk.Frame(self.root, bg=BG)
        foot.pack(side="bottom", fill="x", padx=18, pady=(6, 12))
        self.csv_link = Link(foot, " Open CSV", self.open_csv, f.small, icon="doc")
        self.csv_link.pack(side="left")
        self.shot_btn = Link(foot, " Capture frame", self.capture_frame, f.small, icon="camera")
        self.shot_btn.pack(side="left", padx=(14, 0))
        self._label(foot, f"v{core.__version__}", f.small, FAINT, bg=BG).pack(side="right")
        self.update_btn = Link(foot, " Check for updates", self.check_updates, f.small,
                               icon="refresh")
        self.update_btn.pack(side="right", padx=(0, 14))
        # Update / capture messages get their own line above the links, shown only
        # while there's something to say.
        self.foot = foot
        self.foot_msg = self._label(self.root, "", f.small, MUTED, bg=BG)
        self.root.bind("<Configure>", lambda e: e.widget is self.root and self.foot_msg.config(
            wraplength=max(200, e.width - 40)), add="+")

        pages = tk.Frame(self.root, bg=BG)
        pages.pack(fill="both", expand=True)
        self.live_page = ScrollArea(pages)
        self.settings_page = tk.Frame(pages, bg=BG)
        self._build_live(self.live_page.inner)
        self._build_settings(self.settings_page)
        self._show_page()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _show_page(self):
        live = self.page_var.get() == "live"
        (self.settings_page if live else self.live_page).pack_forget()
        (self.live_page if live else self.settings_page).pack(fill="both", expand=True)

    # ---------------------------------------------------------------- live page
    def _build_live(self, page):
        f = self.f
        px = {"padx": 16}

        # Hero: state, detail, problems, and the primary actions.
        hero = Card(page, pad=18)
        hero.pack(fill="x", pady=(2, 0), **px)
        b = hero.body
        top = tk.Frame(b, bg=CARD)
        top.pack(fill="x")
        self.dot = tk.Label(top, bg=CARD)
        self.dot.pack(side="left", padx=(0, 8))
        self.state_lbl = self._label(top, "Ready", f.hero)
        self.state_lbl.pack(side="left")
        self.ranked_pill = Pill(top, f.cap)
        self.ranked_pill.pack(side="right")
        self.detail_lbl = self._label(b, "", f.body, MUTED)
        self.detail_lbl.pack(fill="x", pady=(2, 0))
        self._wrap(self.detail_lbl, b)

        self.alert_box = tk.Frame(b, bg=CARD)
        self.alert_icon = tk.Label(self.alert_box, bg=CARD)
        self.alert_icon.pack(side="left", anchor="n", padx=(10, 8), pady=9)
        self.alert_lbl = self._label(self.alert_box, "", f.body)
        self.alert_lbl.pack(side="left", fill="x", expand=True, pady=8, padx=(0, 10))
        self._wrap(self.alert_lbl, b, minus=48)

        self.btn_row = tk.Frame(b, bg=CARD)
        self.btn_row.pack(fill="x", pady=(16, 0))
        self.start_btn = ttk.Button(self.btn_row, text=" Start",
                                    image=self._img_states("play", "play_off"),
                                    compound="left", command=self.start, style="Accent.TButton")
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(self.btn_row, text=" Stop",
                                   image=self._img_states("stop", "stop_off"),
                                   compound="left", command=self.stop)
        self.stop_btn.pack(side="left", padx=8)
        ttk.Button(self.btn_row, text=" Dashboard", image=self._img("open"), compound="left",
                   command=self.open_dashboard).pack(side="right")

        # Stat tiles.
        tiles = tk.Frame(page, bg=BG)
        tiles.pack(fill="x", pady=(10, 0), **px)
        self.tiles = {}
        for i, (key, cap) in enumerate((("logged", "GAMES LOGGED"), ("last", "LAST GAME"),
                                        ("you", "YOUR RP TONIGHT"))):
            tiles.columnconfigure(i, weight=1, uniform="tile")
            t = Card(tiles, pad=12)
            t.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 5, 0 if i == 2 else 5))
            self._label(t.body, cap, f.cap, FAINT).pack(anchor="w")
            val = self._label(t.body, "—", f.num)
            val.pack(anchor="w", pady=(2, 0))
            sub = self._label(t.body, "", f.small, MUTED)
            sub.pack(anchor="w")
            self.tiles[key] = (val, sub)

        # Squad: live rank + session RP for every roster player.
        sq = Card(page)
        sq.pack(fill="x", pady=(10, 0), **px)
        self.squad_rows = tk.Frame(sq.body, bg=CARD)
        self.squad_rows.pack(fill="x")
        self.squad_note = self._label(sq.body, "", f.small, FAINT)
        self.squad_note.pack(fill="x")
        self._wrap(self.squad_note, sq.body)

        # Last game.
        lg = Card(page)
        lg.pack(fill="x", pady=(10, 12), **px)
        top = tk.Frame(lg.body, bg=CARD)
        top.pack(fill="x")
        self.place_badge = Pill(top, f.badge, height=46, width=56, radius=10)
        self.place_badge.pack(side="left", padx=(0, 12))
        txt = tk.Frame(top, bg=CARD)
        txt.pack(side="left", fill="x", expand=True)
        self.last_title = self._label(txt, "Last game", f.title)
        self.last_title.pack(anchor="w", pady=(3, 0))
        self.last_sub = self._label(txt, "", f.small, MUTED)
        self.last_sub.pack(anchor="w")
        self.last_rows = tk.Frame(lg.body, bg=CARD)
        self.last_rows.pack(fill="x", pady=(10, 0))

    def _rule(self, parent, row, cols):
        tk.Frame(parent, bg=RULE, height=1).grid(row=row, column=0, columnspan=cols,
                                                 sticky="ew", pady=2)

    def _clear(self, frame):
        for w in frame.winfo_children():
            self._shown.pop(w, None)
            w.destroy()

    def _fill_squad(self, players, watching, rp_state=None):
        """Squad table. Same roster as last time -> update the cells in place (a
        rank poll only changes numbers); otherwise rebuild the rows."""
        f = self.f
        sig = tuple((p.get("name"), p.get("tier"), p.get("div"), p.get("rp"),
                     p.get("session_delta")) for p in players) + (watching, rp_state)
        if self._sigs.get("squad") == sig:
            return
        self._sigs["squad"] = sig
        names = tuple(p.get("name") for p in players)
        if names and names == self._squad_names:
            for p, cells in zip(players, self._squad_cells):
                self._squad_row(p, cells)
            return
        g = self.squad_rows
        self._clear(g)
        self._squad_names, self._squad_cells = names, []
        g.columnconfigure(1, weight=1)
        g.columnconfigure(2, minsize=64)
        g.columnconfigure(3, minsize=56)
        self._label(g, "Squad", f.title).grid(row=0, column=0, columnspan=2, sticky="w",
                                              pady=(0, 6))
        if not players:
            if not watching:
                msg = "Start tracking to see everyone's rank and RP."
            elif rp_state == "off":
                msg = "Ranks and RP need an ALS API key: Settings, Connections."
            elif rp_state == "failing":
                msg = "Can't reach ALS right now. Ranks show once it answers."
            else:
                msg = "Loading ranks from ALS…"
            self._label(g, msg, f.body, MUTED).grid(
                row=1, column=0, columnspan=4, sticky="w", pady=(0, 2))
            return
        for c, head in ((2, "RP"), (3, "SESSION")):
            self._label(g, head, f.cap, FAINT, anchor="e").grid(row=0, column=c, sticky="se",
                                                                 pady=(0, 8))
        r = 1
        for p in players:
            self._rule(g, r, 4)
            r += 1
            cells = (Pill(g, f.cap, width=62), self._label(g), self._label(g, fg=MUTED),
                     self._label(g, font=f.bold, anchor="e"))
            cells[0].grid(row=r, column=0, sticky="w", pady=3)
            cells[1].grid(row=r, column=1, sticky="w", padx=(12, 0))
            cells[2].grid(row=r, column=2, sticky="e", padx=(8, 0))
            cells[3].grid(row=r, column=3, sticky="e")
            self._squad_cells.append(cells)
            self._squad_row(p, cells)
            r += 1

    def _squad_row(self, p, cells):
        chip, name_l, rp_l, d_l = cells
        d = p.get("session_delta")
        played = _num(d) not in (None, 0)
        key = _tier_key(p.get("tier"))
        chip.show(_tier_text(p.get("tier"), p.get("div")), fg=TIER_COLORS.get(key, MUTED),
                  fill=_mix(CARD, TIER_COLORS.get(key, MUTED), 0.14))
        self._set(name_l, text=p.get("name") or "?", font=self.f.bold if played else self.f.body,
                  fg=TEXT if played else MUTED)
        self._set(rp_l, text=_fmt(p.get("rp")))
        text, color = _delta(d)
        self._set(d_l, text=text, fg=color)

    def _fill_last(self, lm):
        """Last-game card. When only RP results / notes change (they land minutes
        after the game), update those cells in place; a new game rebuilds rows."""
        f = self.f
        sig = repr(lm)
        if self._sigs.get("last") == sig:
            return
        self._sigs["last"] = sig
        if not lm:
            self._clear(self.last_rows)
            self._last_struct, self._last_rp_cells = None, []
            self.place_badge.show("—", fg=FAINT, fill=CHIP)
            self._set(self.last_title, text="No games yet", fg=TEXT)
            self._set(self.last_sub, text="Games you finish while tracking show up here.")
            return
        placed = _num(lm.get("placed"))
        if placed == 1:
            self.place_badge.show("#1", fg="#1c1c1c", fill=GOLD)
            self._set(self.last_title, text="Champions", fg=GOLD)
        else:
            self.place_badge.show(f"#{placed}" if placed else "—", fg=TEXT, fill=CHIP)
            self._set(self.last_title, fg=TEXT,
                      text=f"Placed #{placed}" if placed else "Squad eliminated")
        bits = [{True: "Ranked", False: "Pubs"}.get(lm.get("ranked"))]
        bits += [lm.get("map"), lm.get("time")]
        if lm.get("total_kills") is not None:
            bits.append(f"{lm['total_kills']} squad kills")
        if lm.get("rp_note"):
            bits.append(lm["rp_note"])
        self._set(self.last_sub, text="  ·  ".join(str(b) for b in bits if b))

        players = lm.get("players") or []
        struct = (lm.get("session_id"),
                  tuple((p.get("name"), p.get("legend"), p.get("kills"), p.get("damage"))
                        for p in players))
        if struct == self._last_struct:
            for p, cell in zip(players, self._last_rp_cells):
                text, color = _delta(p.get("rp_change"), empty="…")
                self._set(cell, text=text, fg=color)
            return
        self._last_struct = struct
        self._clear(self.last_rows)
        self._last_rp_cells = []
        g = self.last_rows
        g.columnconfigure(0, weight=1)
        for c, mn in ((1, 34), (2, 64), (3, 56)):
            g.columnconfigure(c, minsize=mn)
        for c, head in enumerate(("PLAYER", "K", "DMG", "RP")):
            self._label(g, head, f.cap, FAINT, anchor="w" if c == 0 else "e").grid(
                row=0, column=c, sticky="w" if c == 0 else "e", pady=(0, 2))
        r = 1
        for p in players:
            self._rule(g, r, 4)
            r += 1
            cell = tk.Frame(g, bg=CARD)
            cell.grid(row=r, column=0, sticky="w", pady=2)
            self._label(cell, p.get("name") or "?", f.bold).pack(side="left")
            if p.get("legend"):
                self._label(cell, f"  {p['legend']}", f.small, FAINT).pack(side="left")
            self._label(g, _fmt(p.get("kills"), ""), f.body).grid(row=r, column=1, sticky="e")
            self._label(g, _fmt(p.get("damage")), f.body).grid(row=r, column=2, sticky="e")
            rp_cell = self._label(g, "", f.bold)
            rp_cell.grid(row=r, column=3, sticky="e")
            text, color = _delta(p.get("rp_change"), empty="…")
            self._set(rp_cell, text=text, fg=color)
            self._last_rp_cells.append(rp_cell)
            r += 1

    # ------------------------------------------------------------ settings page
    def _section(self, parent, title, hint=None):
        card = Card(parent)
        card.pack(fill="x", padx=16, pady=(0, 10))
        self._label(card.body, title, self.f.title).pack(anchor="w")
        if hint:
            h = self._label(card.body, hint, self.f.small, MUTED)
            h.pack(fill="x", pady=(2, 0))
            self._wrap(h, card.body)
        return card.body

    def _field_label(self, parent, text):
        return self._label(parent, text, self.f.cap, FAINT)

    def _build_settings(self, page):
        f = self.f
        scroll = ScrollArea(page)
        bar = tk.Frame(page, bg=BG)
        bar.pack(side="bottom", fill="x", padx=16, pady=(8, 4))
        scroll.pack(fill="both", expand=True)
        inner = scroll.inner
        tk.Frame(inner, bg=BG, height=2).pack()

        # Squad roster
        b = self._section(inner, "Squad roster",
                          "Names the reader snaps to. Add an ALS UID when a name lookup "
                          "fails (Steam: your 17-digit SteamID64).")
        rosterf = tk.Frame(b, bg=CARD)
        rosterf.pack(fill="x", pady=(10, 0))
        self.roster = ttk.Treeview(rosterf, columns=("name", "uid"),
                                   show="headings", height=6, selectmode="browse")
        self.roster.heading("name", text="Gamertag")
        self.roster.heading("uid", text="ALS UID (optional)")
        self.roster.column("name", width=170, anchor="w")
        self.roster.column("uid", width=200, anchor="w")
        self.roster.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(rosterf, orient="vertical", command=self.roster.yview)
        sb.pack(side="left", fill="y", padx=(4, 0))
        self.roster.config(yscrollcommand=sb.set)
        self.roster.bind("<<TreeviewSelect>>", self._on_roster_select)
        uids = self.cfg.get("als_uids", {}) or {}
        for n in self.cfg.get("known_names", []):
            self.roster.insert("", "end", values=(n, uids.get(n, "")))

        addf = tk.Frame(b, bg=CARD)
        addf.pack(fill="x", pady=(10, 0))
        self.name_var = tk.StringVar()
        self.uid_var = tk.StringVar()
        self._field_label(addf, "GAMERTAG").grid(row=0, column=0, sticky="w")
        self._field_label(addf, "ALS UID").grid(row=0, column=1, sticky="w", padx=(8, 0))
        name_entry = ttk.Entry(addf, textvariable=self.name_var)
        name_entry.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        uid_entry = ttk.Entry(addf, textvariable=self.uid_var, width=20)
        uid_entry.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(3, 0))
        ttk.Button(addf, text=" Add", image=self._img("add"), compound="left",
                   command=self._roster_add).grid(row=1, column=2, pady=(3, 0))
        ttk.Button(addf, text=" Remove", image=self._img("delete"), compound="left",
                   command=self._roster_remove).grid(row=1, column=3, padx=(6, 0), pady=(3, 0))
        addf.columnconfigure(0, weight=3)
        addf.columnconfigure(1, weight=2)
        name_entry.bind("<Return>", lambda e: self._roster_add())
        uid_entry.bind("<Return>", lambda e: self._roster_add())

        # Capture
        b = self._section(inner, "Capture")
        self._field_label(b, "CAPTURE MODE").pack(anchor="w", pady=(10, 3))
        cap_cfg = self.cfg.get("capture") or {}
        self.mode_var = tk.StringVar(
            value=_label_for_setting(cap_cfg.get("mode", "monitor"),
                                     cap_cfg.get("on_demand", False)))
        self.mode_combo = ttk.Combobox(b, textvariable=self.mode_var,
                                       values=[lbl for lbl, _ in CAPTURE_MODES],
                                       state="readonly")
        self.mode_combo.pack(fill="x")
        self.mode_combo.bind("<<ComboboxSelected>>",
                             lambda e: (self._on_capture_mode_change(), self._mark_dirty()))
        self.mode_note = self._label(b, "", f.small, MUTED)
        self.mode_note.pack(fill="x", pady=(4, 0))
        self._wrap(self.mode_note, b)
        self._on_capture_mode_change()  # set the initial hint (not a user change)

        self._field_label(b, "DISPLAY RATIO").pack(anchor="w", pady=(12, 3))
        self.ratio_var = tk.StringVar(
            value=_ratio_label_for(self.cfg.get("force_resolution") or ""))
        self.ratio_combo = ttk.Combobox(b, textvariable=self.ratio_var,
                                        values=[lbl for lbl, _ in RATIO_OPTIONS],
                                        state="readonly")
        self.ratio_combo.pack(fill="x")
        self.ratio_combo.bind("<<ComboboxSelected>>", lambda e: self._mark_dirty())
        h = self._label(b, "Any 16:9 resolution is detected and scaled automatically "
                           "(1080p / 1440p / 4K). Pick 16:10 only if you run 16:10 in-game "
                           "on a 16:9 monitor.", f.small, MUTED)
        h.pack(fill="x", pady=(4, 0))
        self._wrap(h, b)

        # Connections
        b = self._section(inner, "Connections")
        self._field_label(b, "DASHBOARD URL").pack(anchor="w", pady=(10, 3))
        self.dash_var = tk.StringVar(value=self.cfg.get("dashboard_url", ""))
        dash_entry = ttk.Entry(b, textvariable=self.dash_var)
        dash_entry.pack(fill="x")
        dash_entry.bind("<KeyRelease>", lambda e: self._mark_dirty())
        self._field_label(b, "ALS API KEY").pack(anchor="w", pady=(12, 3))
        self.als_key_var = tk.StringVar(value=self.cfg.get("als_api_key", ""))
        als_entry = ttk.Entry(b, textvariable=self.als_key_var, show="•")
        als_entry.pack(fill="x")
        als_entry.bind("<KeyRelease>", lambda e: self._mark_dirty())
        h = self._label(b, "Free key for rank and RP tracking: apexlegendsstatus.com → "
                           "sign in → Settings → API. Kept in config.json on this PC.",
                        f.small, MUTED)
        h.pack(fill="x", pady=(4, 0))
        self._wrap(h, b)

        # Advanced
        b = self._section(inner, "Advanced",
                          "Poll and settle timing, OBS camera, ranked detection, CSV "
                          "output, and the rest.")
        ttk.Button(b, text=" All settings…", image=self._img("settings"), compound="left",
                   command=self.open_advanced_settings).pack(anchor="w", pady=(10, 0))

        # Sticky save bar.
        self.save_btn = ttk.Button(bar, text=" Save settings", image=self._img("save"),
                                   compound="left", command=self.save_settings,
                                   style="Accent.TButton")
        self.save_btn.pack(side="left")
        self.save_note = self._label(bar, "Settings apply when you press Start.", f.small,
                                     MUTED, bg=BG)
        self.save_note.pack(side="left", padx=10)

    # --------------------------------------------------------- unsaved state
    def _mark_dirty(self):
        """Flag that a setting changed but isn't saved yet, and make that obvious:
        a red note, an asterisk on Save, and a dot on the Settings tab."""
        self._dirty = True
        self.save_btn.config(text=" Save settings *")
        self.nav_settings.config(text=" Settings •")
        self.save_note.config(text="Unsaved - click Save settings to apply",
                              foreground=RED)

    # ------------------------------------------------------------- roster ops
    def _on_roster_select(self, *_):
        """Load the selected row into the edit fields so its UID can be added/changed."""
        sel = self.roster.selection()
        if not sel:
            return
        name, uid = self.roster.item(sel[0], "values")
        self.name_var.set(name)
        self.uid_var.set(uid)

    def _roster_add(self):
        """Add a new gamertag, or update an existing one's UID (upsert by name)."""
        name = self.name_var.get().strip()
        uid = self.uid_var.get().strip()
        if not name:
            return
        for iid in self.roster.get_children():
            if self.roster.set(iid, "name") == name:
                self.roster.item(iid, values=(name, uid))  # update existing
                break
        else:
            self.roster.insert("", "end", values=(name, uid))
        self._mark_dirty()
        self.name_var.set("")
        self.uid_var.set("")

    def _roster_remove(self):
        sel = self.roster.selection()
        if not sel:
            return
        for iid in sel:
            self.roster.delete(iid)
        self._mark_dirty()
        self.name_var.set("")
        self.uid_var.set("")

    # --------------------------------------------------------- capture mode
    def _on_capture_mode_change(self, *_):
        """Update the hint under the picker; for OBS mode, check live whether the
        OBS Virtual Camera is actually present right now."""
        mode, on_demand = SETTING_BY_LABEL.get(self.mode_var.get(), ("monitor", False))
        if mode == "obs":
            name = (self.cfg.get("capture") or {}).get("video_device_name", "OBS Virtual")
            try:
                idx = core.find_video_device_index(name)
            except Exception:
                idx = None
            if idx is None:
                self.mode_note.config(
                    text="Needs OBS running with a Game Capture of Apex and "
                         "'Start Virtual Camera'. Camera not detected right now.",
                    foreground=RED)
            else:
                self.mode_note.config(
                    text=f"OBS Virtual Camera detected (device {idx}). Zero game "
                         f"overhead while OBS is running.",
                    foreground=GREEN)
        elif on_demand:
            self.mode_note.config(
                text="BETA: captures in bursts to reduce fullscreen stutter, but can "
                     "MISS a match's end screen and not log it. Use OBS for stutter-free "
                     "and reliable.",
                foreground=AMBER)
        else:
            self.mode_note.config(
                text="Reliable default. Captures continuously; may cause some stutter in "
                     "exclusive fullscreen (use Borderless or OBS to avoid it).",
                foreground=MUTED)

    # ------------------------------------------------------------- watcher
    def _set_running(self, running):
        # A plain flag: ttk's state comes back as a Tcl object, so comparing it to
        # "disabled" never matched and the UI always thought it was watching.
        self._running = running
        self.start_btn.config(state="disabled" if running else "normal")
        self.stop_btn.config(state="normal" if running else "disabled")

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        # Catch the easy-to-miss case: changed a setting (resolution / capture mode)
        # but never clicked Save, so it wouldn't take effect this run.
        if self._dirty:
            ans = messagebox.askyesnocancel(
                "Unsaved settings",
                "You changed settings but haven't saved them, so they won't apply.\n\n"
                "Save them now and start?")
            if ans is None:        # Cancel - don't start
                return
            if ans:                # Yes - save first
                self.save_settings()
        self.cfg = core.load_config()  # pick up any saved settings
        self._stop = threading.Event()
        forced = self.cfg.get("force_resolution") or None

        def worker():
            try:
                core.run_watch(self.cfg, forced, stop_event=self._stop,
                               status_cb=self._on_status)
            except Exception as e:  # surface, don't die silently
                self._latest = {"state": "stopped", "event": "error", "error": str(e)}

        self._thread = threading.Thread(target=worker, daemon=True)
        self._thread.start()
        self._set_running(True)

    def stop(self):
        if self._stop:
            self._stop.set()
        self._set_running(False)

    def _on_status(self, s):
        # Called on the watcher thread - just stash it; the UI poll reads it.
        self._latest = s

    # ------------------------------------------------------------- UI poll
    def _set(self, widget, **kw):
        """Configure a widget only when what it shows changed."""
        if self._shown.get(widget) != kw:
            widget.config(**kw)
            self._shown[widget] = kw

    def _refresh(self):
        try:
            self._refresh_once()
        finally:
            self.root.after(500, self._refresh)

    def _refresh_once(self):
        # The watcher thread ended on its own (an error at start-up): reflect that
        # in the buttons so Start works again without a Stop first.
        if self._thread and not self._thread.is_alive() and self._running:
            self._set_running(False)
        s = self._latest
        state = s.get("state", "idle")
        color, title, subline = STATE_UI.get(state, (GREY, str(state).title(), ""))
        if s.get("event") == "error":
            color, title, subline = RED, "Error", ""

        watching = self._running
        alerts, alert_color, needs_action = [], AMBER, False
        if watching:
            if s.get("unread_summary"):
                alert_color, needs_action = RED, True
                alerts.append(f"Summary on screen but NOT logging ({s['unread_summary']}). "
                              f"Press Capture frame so it can be added by hand.")
            missed = s.get("missed")
            if missed:
                needs_action = True
                alerts.append(f"Missed a summary at {missed['time']} ({missed['reason']})"
                              + (" - frame saved in debug\\unlogged" if missed.get("frame") else ""))
            rp_state, rp_detail = s.get("rp_state") or (None, None)
            if rp_state in ("off", "failing"):
                # 'off' (no key) is normal on a friend's PC, so it's text only; a key
                # that stopped working is worth the dot.
                needs_action = needs_action or rp_state == "failing"
                alerts.append(f"RP tracking {'OFF' if rp_state == 'off' else 'failing'}: "
                              f"{rp_detail} - matches log without RP.")
            err = s.get("loop_error")
            if err and err.get("active"):
                alert_color, needs_action = RED, True
                alerts.append(f"Watch error repeating (x{err['count']}): {err['msg']}")
            elif err:
                alerts.append(f"Recovered from an error at {err['time']}: {err['msg']}")
            for key in ("csv_problem", "db_problem"):
                if s.get(key):
                    needs_action = True
                    alerts.append(s[key])
        if needs_action and color == GREEN:
            color = alert_color
        active = state in ("watching", "waiting", "stale") and watching
        self._set(self.dot, image=_dot(color, CARD, active) if Image is not None else "")
        self._set(self.state_lbl, text=title)

        bits = []
        if s.get("src"):
            bits.append(str(s["src"]))
        if s.get("resolution"):
            prof = s.get("profile") or ""
            bits.append(str(s["resolution"]).replace("x", "×"))
            bits.append("16:9 profile" if "16x9" in prof
                        else f"profile {prof}" if prof else "auto-scaled")
        if s.get("error"):
            bits.append(s["error"])
        self._set(self.detail_lbl, text="  ·  ".join(bits) if bits else subline)

        if alerts:
            tint = _mix(CARD, alert_color, 0.12)
            self._set(self.alert_box, bg=tint)
            self._set(self.alert_icon, bg=tint, image=self._img(
                "warn_red" if alert_color == RED else "warn_amber"))
            self._set(self.alert_lbl, bg=tint, fg=_mix(alert_color, TEXT, 0.25),
                      text="\n".join(alerts))
            if not self.alert_box.winfo_ismapped():
                self.alert_box.pack(fill="x", pady=(12, 0), before=self.btn_row)
        elif self.alert_box.winfo_ismapped():
            self.alert_box.pack_forget()

        # Live ranked tag: lit while the current match is flagged ranked (the HUD
        # badge was detected), cleared once that match is logged / a new one starts.
        if watching and s.get("match_ranked"):
            self.ranked_pill.show("RANKED MATCH", fg=GREEN, fill=_mix(CARD, GREEN, 0.15))
        else:
            self.ranked_pill.show("")

        # Tiles.
        lm = s.get("last_match")
        n = s.get("logged_this_run")
        val, sub = self.tiles["logged"]
        self._set(val, text=str(n) if n is not None and state != "idle" else "—", fg=TEXT)
        self._set(sub, text="this run" if n is not None and state != "idle" else "not running")
        val, sub = self.tiles["last"]
        placed = lm.get("placed") if lm else None
        self._set(val, text=f"#{placed}" if placed else "—", fg=GOLD if placed == 1 else TEXT)
        self._set(sub, text=(lm.get("map") or lm.get("time") or "") if lm else "no games yet")
        val, sub = self.tiles["you"]
        prs = s.get("players_rp") or []
        owner = s.get("owner") or self.cfg.get("owner_name")
        mine = next((p for p in prs if owner and p.get("name") == owner), None)
        text, color = _delta(mine.get("session_delta") if mine else None)
        self._set(val, text=text, fg=TEXT if color == FAINT else color)
        rp_state = (s.get("rp_state") or (None, None))[0]
        if mine:
            you_sub = owner
        elif not watching:
            you_sub = "not running"
        elif rp_state in ("off", "failing"):
            you_sub = "RP tracking off"
        else:
            you_sub = "waiting for ALS" if owner else "name not set"
        self._set(sub, text=you_sub)

        # Squad + last game (rebuilt only when their data changes).
        self._fill_squad(prs, watching, rp_state if watching else None)
        notes = []
        untracked = s.get("rp_untracked") or []
        if untracked:
            notes.append(f"Not found on ALS (no RP): {', '.join(untracked)}")
        for st in s.get("rp_stuck") or []:
            start = st.get("starting_rp")
            notes.append(f"RP still pending for {st['name']} after {st['age'] / 60:.0f} min"
                         + (f" (start {start})" if start is not None else " (no baseline)"))
        self._set(self.squad_note, text="\n".join(notes), fg=AMBER if notes else FAINT)
        if notes and not self.squad_note.winfo_ismapped():
            self.squad_note.pack(fill="x", pady=(8, 0))
        elif not notes and self.squad_note.winfo_ismapped():
            self.squad_note.pack_forget()
        self._fill_last(lm)

        if self._update_result is not _UNSET:
            self._show_update_result(self._update_result)
            self._update_result = _UNSET

    # ------------------------------------------------------------- settings
    def save_settings(self):
        self.cfg = core.load_config()
        names, uids = [], {}
        for iid in self.roster.get_children():
            nm = self.roster.set(iid, "name").strip()
            ud = self.roster.set(iid, "uid").strip()
            if not nm:
                continue
            names.append(nm)
            if ud:
                uids[nm] = ud
        self.cfg["known_names"] = names
        self.cfg["als_uids"] = uids
        self.cfg["force_resolution"] = RES_BY_RATIO_LABEL.get(self.ratio_var.get(), "")
        self.cfg["dashboard_url"] = self.dash_var.get().strip()
        self.cfg["als_api_key"] = self.als_key_var.get().strip()
        mode, on_demand = SETTING_BY_LABEL.get(self.mode_var.get(), ("monitor", False))
        cap = self.cfg.setdefault("capture", {})
        cap["mode"] = mode
        cap["on_demand"] = on_demand
        core.save_config(self.cfg)
        self._dirty = False
        self.save_btn.config(text=" Save settings")
        self.nav_settings.config(text=" Settings")
        running = bool(self._thread and self._thread.is_alive())
        self.save_note.config(
            text="Saved - Stop then Start to apply." if running else "Saved.",
            foreground=GREEN)
        self.root.after(5000, lambda: (
            self.save_note.config(text="Settings apply when you press Start.",
                                  foreground=MUTED) if not self._dirty else None))

    # ------------------------------------------------- all-settings editor
    def open_advanced_settings(self):
        """A scrollable, schema-driven editor for every tunable config key (see
        SETTINGS_GROUPS), each with its help text. Reads config fresh, writes only
        the edited keys back, and leaves the calibration matrices + roster/ratio/
        capture-mode (edited in the main window) untouched."""
        cfg = core.load_config()
        f = self.f
        win = tk.Toplevel(self.root)
        win.title("All settings")
        win.configure(bg=BG)
        win.geometry("540x660")
        win.minsize(500, 480)
        win.transient(self.root)

        # Sticky action bar at the bottom of the window (outside the scroll area).
        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", side="bottom", padx=16, pady=12)
        scroll = ScrollArea(win)
        scroll.pack(fill="both", expand=True)
        inner = scroll.inner

        self._label(inner, "All settings", f.brand, bg=BG).pack(anchor="w", padx=18, pady=(14, 2))
        intro = self._label(inner, "Every tunable option. Roster, display ratio and capture "
                                   "mode are on the Settings page; screen-region calibration "
                                   "is the 'calibrate' command (see CALIBRATION.md).",
                            f.small, MUTED, bg=BG)
        intro.pack(fill="x", padx=18, pady=(0, 10))
        self._wrap(intro, inner, minus=36)

        fields = []  # (path, type, StringVar/BooleanVar)
        for group, entries in SETTINGS_GROUPS:
            b = self._section(inner, group)
            for path, typ, label, helptext in entries:
                val = _cfg_get(cfg, path)
                rowf = tk.Frame(b, bg=CARD)
                rowf.pack(fill="x", pady=(12, 0))
                if typ == "bool":
                    var = tk.BooleanVar(value=bool(val))
                    # sv-ttk renders this as a modern toggle switch.
                    sw_style = "Switch.TCheckbutton" if sv_ttk else "TCheckbutton"
                    self._label(rowf, label, f.bold).pack(side="left")
                    ttk.Checkbutton(rowf, variable=var, style=sw_style).pack(side="right")
                else:
                    self._label(rowf, label, f.bold).pack(side="left")
                    var = tk.StringVar(value="" if val is None else str(val))
                    ttk.Entry(rowf, textvariable=var, width=16).pack(side="right")
                fields.append((path, typ, var))
                h = self._label(b, helptext, f.small, MUTED)
                h.pack(fill="x", pady=(2, 0))
                self._wrap(h, b, minus=8)

        note = self._label(bar, "", f.small, MUTED, bg=BG)
        note.pack(side="left")

        def _save():
            new = core.load_config()  # fresh, so we never clobber unrelated edits
            for path, typ, var in fields:
                if typ == "bool":
                    _cfg_set(new, path, bool(var.get()))
                elif typ in ("int", "float"):
                    raw = var.get().strip()
                    if raw == "":
                        continue  # blank = leave the existing value as-is
                    try:
                        _cfg_set(new, path, int(raw) if typ == "int" else float(raw))
                    except ValueError:
                        messagebox.showerror(
                            "Invalid value",
                            f"'{path}' needs a {'whole number' if typ == 'int' else 'number'}, "
                            f"got '{raw}'.", parent=win)
                        return
                else:
                    _cfg_set(new, path, var.get().strip())
            core.save_config(new)
            self.cfg = new
            running = bool(self._thread and self._thread.is_alive())
            note.config(text="Saved - Stop then Start to apply." if running else "Saved.",
                        foreground=GREEN)
            win.after(900, win.destroy)

        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(bar, text=" Save", image=self._img("save"), compound="left", command=_save,
                   style="Accent.TButton").pack(side="right", padx=8)

        style_titlebar(win)
        win.grab_set()

    # ------------------------------------------------------------- actions
    def _note(self, text, color=MUTED, clear_after=None):
        """A short message in the footer (capture / update progress)."""
        self.foot_msg.config(text=text, foreground=color)
        if text and not self.foot_msg.winfo_ismapped():
            self.foot_msg.pack(side="bottom", fill="x", padx=20, pady=(4, 0), after=self.foot)
        elif not text and self.foot_msg.winfo_ismapped():
            self.foot_msg.pack_forget()
        if clear_after:
            self.root.after(clear_after, lambda: self.foot_msg.cget("text") == text
                            and self._note(""))

    def open_csv(self):
        path = core.csv_path(core.load_config())
        if os.path.exists(path):
            # Open a COPY: Excel locks the file it opens, and the tracker can't
            # append to a locked CSV while you look at it.
            import shutil
            import tempfile
            view = os.path.join(tempfile.gettempdir(),
                                f"apex_matches_view_{datetime.now():%H%M%S}.csv")
            try:
                shutil.copyfile(path, view)
            except OSError:
                view = path
            os.startfile(view)  # noqa: SLF / Windows only, which is the target
        else:
            messagebox.showinfo("No CSV yet",
                                "No matches have been logged yet, so there's no CSV.")

    def capture_frame(self):
        """Grab one frame via the current capture mode and save it to debug/, so the
        user can send it for calibration/diagnostics without using the console.
        Each grab is timestamped so repeated clicks never overwrite an earlier one.
        Runs off the UI thread (capture can take a few seconds)."""
        self.shot_btn.set(enabled=False)
        self._note("Capturing a frame…")
        cfg = core.load_config()

        def worker():
            res = {}
            try:
                cap, src, _ = core.open_live_capture(cfg)
                ok = cap.wait_first(8)
                frame = cap.grab() if ok else None
                if frame is None:
                    res["error"] = (f"No frame received from {src}.\n\n"
                                    "Make sure Apex (or OBS, in OBS mode) is running "
                                    "and visible on screen, then try again.")
                else:
                    import cv2 as _cv2
                    os.makedirs(core.DEBUG_DIR, exist_ok=True)
                    # Timestamped name so clicking Capture again keeps the prior shots.
                    fname = f"capture_{datetime.now():%Y%m%d_%H%M%S}.png"
                    out = os.path.join(core.DEBUG_DIR, fname)
                    _cv2.imwrite(out, frame)
                    res.update(path=out, w=frame.shape[1], h=frame.shape[0],
                               mb=float(frame.mean()), src=src)
                cap.release()
            except Exception as e:
                res["error"] = str(e)
            self.root.after(0, lambda: self._capture_frame_done(res))

        threading.Thread(target=worker, daemon=True).start()

    def _capture_frame_done(self, res):
        self.shot_btn.set(enabled=True)
        self._note("")
        if res.get("error"):
            messagebox.showerror("Capture failed", res["error"])
            return
        black = res["mb"] < 2.0
        msg = (f"Saved a {res['w']}x{res['h']} frame from {res['src']} "
               f"(brightness {res['mb']:.0f}).\n\n")
        if black:
            msg += ("WARNING: the frame looks BLACK - the capture was blocked or the "
                    "source isn't visible. Bring Apex/OBS on screen and try again.\n\n")
        msg += f"File:\n{res['path']}\n\nOpen the debug folder to grab it?"
        if messagebox.askyesno("Frame captured", msg):
            try:
                os.startfile(os.path.dirname(res["path"]))
            except Exception:
                pass

    def open_dashboard(self):
        url = self.dash_var.get().strip() or self.cfg.get("dashboard_url", "")
        if url:
            webbrowser.open(url)
        else:
            messagebox.showinfo(
                "No dashboard set",
                "Paste your stats dashboard URL into Settings -> Dashboard URL, "
                "then Save settings.")

    def check_updates(self, silent=False):
        """Check GitHub for a newer release. silent=True (the startup auto-check)
        only surfaces the result if an update exists; manual checks show feedback."""
        self._update_silent = silent
        if not silent:
            self._note("Checking…")
            self.update_btn.set(enabled=False)

        def worker():
            self._update_result = core.latest_release_info()

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_result(self, result):
        tag, zip_url = result if isinstance(result, tuple) else (result, None)
        self.update_btn.set(enabled=True)
        if not tag:
            if not self._update_silent:
                self._note("Couldn't reach GitHub - try again later.", RED, 8000)
            return
        if not core.update_available(tag):
            if not self._update_silent:
                self._note(f"Up to date (v{core.__version__})", GREEN, 8000)
            return
        # A newer version exists — surface a one-click Update link (the prompt);
        # clicking it confirms, then downloads + self-installs + relaunches.
        self.update_btn.set(text=f" Update to {tag}", color=AMBER,
                            command=lambda: self._do_update(tag, zip_url))

    def _do_update(self, tag, zip_url):
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(
                "Update", "Self-update only works in the packaged app. You're "
                "running from source — use git to update.")
            return
        if not zip_url:
            webbrowser.open(f"https://github.com/{core.REPO}/releases/latest")
            return
        if not messagebox.askyesno(
                "Update",
                f"Update to {tag} now?\n\nThe app will close, update itself, and "
                "reopen automatically. Your settings and match history are kept."):
            return
        self.update_btn.set(text=" Updating…", enabled=False)
        self._note("Downloading…")

        def worker():
            try:
                def prog(frac):
                    self.root.after(0, lambda: self._note(f"Downloading… {int(frac * 100)}%"))
                staging = core.download_update(zip_url, progress_cb=prog)
                self.root.after(0, lambda: self._finish_update(staging))
            except Exception as e:
                self.root.after(0, lambda err=e: (
                    self.update_btn.set(text=" Check for updates", command=self.check_updates,
                                        enabled=True, color=MUTED),
                    self._note(f"Update failed: {err}", RED)))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_update(self, staging):
        self._note("Installing - the app will reopen…")
        if self._stop:
            self._stop.set()  # stop the watcher so its files unlock
        if core.apply_update_and_restart(staging):
            # Helper is waiting for us to exit so it can swap files; exit now.
            self.root.after(400, self._exit_for_update)
        else:
            self.update_btn.set(text=" Check for updates", command=self.check_updates,
                                enabled=True, color=MUTED)
            self._note("Update couldn't start.", RED)

    def _exit_for_update(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def _on_close(self):
        if self._stop:
            self._stop.set()
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
