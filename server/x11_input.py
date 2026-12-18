#!/usr/bin/env python3
"""X11 display discovery, XFixes cursor capture, and XTest input injection."""

import ctypes
import ctypes.util
import io
import os
import select
import sys
import threading
from ctypes import (
    POINTER, Structure, byref, c_char, c_char_p, c_int, c_short, c_ubyte, c_uint,
    c_ulong, c_ushort, c_void_p,
)
from PIL import Image


def _lib(name, fallback):
    return ctypes.CDLL(ctypes.util.find_library(name) or fallback)


X11 = _lib("X11", "libX11.so.6")
try:
    X11.XInitThreads()
except AttributeError:
    pass
try:
    XFIXES = _lib("Xfixes", "libXfixes.so.3")
except OSError:
    XFIXES = None
XTST = _lib("Xtst", "libXtst.so.6")

X11.XOpenDisplay.restype = c_void_p
X11.XOpenDisplay.argtypes = [c_char_p]
X11.XCloseDisplay.argtypes = [c_void_p]
X11.XDefaultRootWindow.restype = c_ulong
X11.XDefaultRootWindow.argtypes = [c_void_p]
X11.XDisplayWidth.restype = c_int
X11.XDisplayWidth.argtypes = [c_void_p, c_int]
X11.XDisplayHeight.restype = c_int
X11.XDisplayHeight.argtypes = [c_void_p, c_int]
X11.XFree.argtypes = [c_void_p]
X11.XFlush.argtypes = [c_void_p]
X11.XConnectionNumber.restype = c_int
X11.XConnectionNumber.argtypes = [c_void_p]
X11.XPending.restype = c_int
X11.XPending.argtypes = [c_void_p]
X11.XNextEvent.restype = c_int
X11.XNextEvent.argtypes = [c_void_p, c_void_p]
X11.XStringToKeysym.restype = c_ulong
X11.XStringToKeysym.argtypes = [c_char_p]
X11.XKeysymToKeycode.restype = c_ubyte
X11.XKeysymToKeycode.argtypes = [c_void_p, c_ulong]
X11.XDisplayKeycodes.argtypes = [c_void_p, POINTER(c_int), POINTER(c_int)]
X11.XGetKeyboardMapping.restype = POINTER(c_ulong)
X11.XGetKeyboardMapping.argtypes = [c_void_p, c_uint, c_int, POINTER(c_int)]


def _candidate_xauthorities():
    """Where the X cookie usually lives, newest distros first."""
    given = os.environ.get("SSH_SCREEN_XAUTHORITY") or os.environ.get("XAUTHORITY")
    if given:
        yield given
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    home = os.path.expanduser("~")
    for p in (
        f"/run/user/{uid}/gdm/Xauthority",
        f"/run/user/{uid}/.Xauthority",
        f"/run/user/{uid}/Xauthority",
        os.path.join(home, ".Xauthority"),
        "/root/.Xauthority",
    ):
        if p not in (given,):
            yield p


def pick_display():
    """Find a working X11 display and export DISPLAY/XAUTHORITY into os.environ."""
    orig_xauth = os.environ.get("XAUTHORITY")
    tried = []
    display_names = []
    for name in (
        os.environ.get("SSH_SCREEN_DISPLAY"),
        os.environ.get("DISPLAY"),
        ":0", ":1", ":2", ":10",
    ):
        if name and name not in display_names:
            display_names.append(name)

    for xauth in _candidate_xauthorities():
        if not xauth:
            continue
        if not os.path.exists(xauth):
            tried.append(f"{xauth}(missing)")
            continue
        os.environ["XAUTHORITY"] = xauth
        for name in display_names:
            dpy = X11.XOpenDisplay(name.encode())
            if dpy:
                X11.XCloseDisplay(dpy)
                os.environ["DISPLAY"] = name
                return name, xauth
            tried.append(f"{name}@{xauth}(failed)")

    # Restore original XAUTHORITY before trying without overriding it
    if orig_xauth is not None:
        os.environ["XAUTHORITY"] = orig_xauth
    else:
        os.environ.pop("XAUTHORITY", None)

    for name in display_names:
        dpy = X11.XOpenDisplay(name.encode())
        if dpy:
            X11.XCloseDisplay(dpy)
            os.environ["DISPLAY"] = name
            return name, os.environ.get("XAUTHORITY", "")
        tried.append(f"{name}@(no-xauth-override:failed)")

    print(f"pick_display failed; attempts: {', '.join(tried)}", flush=True)
    return None, None


class XFixesCursorImage(Structure):
    _fields_ = [
        ("x", c_short), ("y", c_short), ("width", c_ushort),
        ("height", c_ushort), ("xhot", c_ushort), ("yhot", c_ushort),
        ("cursor_serial", c_ulong), ("pixels", POINTER(c_ulong)),
        ("atom", c_ulong), ("name", c_char_p),
    ]


class Screen:
    """X11 cursor shape capture via XFixes on a dedicated display connection."""

    XFIXES_CURSOR_NOTIFY = 1
    XFIXES_DISPLAY_CURSOR_NOTIFY_MASK = 1

    def __init__(self):
        self.dpy = X11.XOpenDisplay(None)
        if not self.dpy:
            raise SystemExit(
                "cannot open an X display.  ssh-screen needs an X11 session "
                "(Wayland is not supported).  Set SSH_SCREEN_DISPLAY / "
                "SSH_SCREEN_XAUTHORITY if the defaults are wrong."
            )
        self.root = X11.XDefaultRootWindow(self.dpy)
        self.w = X11.XDisplayWidth(self.dpy, 0)
        self.h = X11.XDisplayHeight(self.dpy, 0)
        self.cursor_ok = False
        self.cursor_events_ok = False
        self._xfixes_ev_base = 0
        self._xfd = -1
        self._lock = threading.Lock()
        if XFIXES is not None:
            ev, er = c_int(), c_int()
            try:
                XFIXES.XFixesQueryExtension.argtypes = [
                    c_void_p, POINTER(c_int), POINTER(c_int),
                ]
                self.cursor_ok = bool(XFIXES.XFixesQueryExtension(
                    self.dpy, byref(ev), byref(er),
                ))
                XFIXES.XFixesGetCursorImage.restype = POINTER(XFixesCursorImage)
                XFIXES.XFixesGetCursorImage.argtypes = [c_void_p]
                if self.cursor_ok:
                    self._xfixes_ev_base = ev.value
                    try:
                        XFIXES.XFixesSelectCursorInput.argtypes = [c_void_p, c_ulong, c_ulong]
                        XFIXES.XFixesSelectCursorInput(
                            self.dpy, self.root, self.XFIXES_DISPLAY_CURSOR_NOTIFY_MASK
                        )
                        X11.XFlush(self.dpy)
                        self._xfd = X11.XConnectionNumber(self.dpy)
                        self.cursor_events_ok = self._xfd >= 0
                    except AttributeError:
                        self.cursor_events_ok = False
            except AttributeError:
                self.cursor_ok = False
        self._serial = None
        self._png = None

    @staticmethod
    def _extract_bgra32(pixels_ptr, width: int, height: int) -> bytes:
        """Extract packed 32-bit BGRA from XFixes unsigned long* cursor pixels (32/64-bit safe)."""
        n = width * height
        if n <= 0:
            return b""
        ul_size = ctypes.sizeof(c_ulong)
        if ul_size == 4:
            return ctypes.string_at(pixels_ptr, n * 4)
        # On 64-bit Linux (LP64), each pixel is an 8-byte unsigned long with ARGB32 in low 32 bits.
        raw8 = ctypes.string_at(pixels_ptr, n * ul_size)
        mv32 = memoryview(raw8).cast("I")
        stride = ul_size // 4
        offset = 0 if sys.byteorder == "little" else (stride - 1)
        return mv32[offset::stride].tobytes()

    def cursor(self):
        """Return (png_bytes, w, h, hot_x, hot_y, draw_x, draw_y, serial) or None."""
        if not self.cursor_ok or not self.dpy:
            return None
        with self._lock:
            if not self.dpy:
                return None
            p = XFIXES.XFixesGetCursorImage(self.dpy)
            if not p:
                return None
            ci = p.contents
            try:
                if ci.width <= 0 or ci.height <= 0:
                    return None
                if ci.cursor_serial != self._serial or self._png is None:
                    raw = self._extract_bgra32(ci.pixels, ci.width, ci.height)
                    img = Image.frombytes("RGBA", (ci.width, ci.height), raw, "raw", "BGRA")
                    bio = io.BytesIO()
                    img.save(bio, "PNG")
                    self._png = bio.getvalue()
                    self._serial = ci.cursor_serial
                return (
                    self._png, ci.width, ci.height, ci.xhot, ci.yhot,
                    ci.x - ci.xhot, ci.y - ci.yhot, ci.cursor_serial,
                )
            finally:
                X11.XFree(ctypes.cast(p, c_void_p))

    def wait_cursor_event(self, timeout: float = 0.5) -> bool:
        """Block up to timeout seconds waiting for an XFixesCursorNotify event (0% idle CPU)."""
        if not self.cursor_events_ok or self._xfd < 0 or not self.dpy:
            return False
        try:
            ready, _, _ = select.select([self._xfd], [], [], timeout)
        except Exception:
            return False
        if not ready:
            return False
        ev_buf = (c_char * 192)()
        changed = False
        target_type = self._xfixes_ev_base + self.XFIXES_CURSOR_NOTIFY
        with self._lock:
            if not self.dpy:
                return False
            while X11.XPending(self.dpy) > 0:
                X11.XNextEvent(self.dpy, ev_buf)
                ev_type = ctypes.cast(ev_buf, POINTER(c_int)).contents.value
                if ev_type == target_type:
                    changed = True
        return changed

    def close(self):
        with self._lock:
            if self.dpy:
                try:
                    X11.XCloseDisplay(self.dpy)
                except Exception:
                    pass
                self.dpy = None
                self._xfd = -1
                self.cursor_events_ok = False


class Inject:
    """Thread-safe XTest keyboard/mouse injector on its own X connection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.dpy = X11.XOpenDisplay(None)
        XTST.XTestFakeMotionEvent.argtypes = [c_void_p, c_int, c_int, c_int, c_ulong]
        XTST.XTestFakeButtonEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
        XTST.XTestFakeKeyEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
        self.shift_ks = X11.XStringToKeysym(b"Shift_L")
        self.shift_kc = X11.XKeysymToKeycode(self.dpy, self.shift_ks) if self.dpy else 0
        self.held = set()
        self._map = {}
        self._keysym_cache = {}
        self._load_keymap()

    def _load_keymap(self):
        lo, hi = c_int(), c_int()
        X11.XDisplayKeycodes(self.dpy, byref(lo), byref(hi))
        if hi.value <= lo.value:
            return
        count = hi.value - lo.value + 1
        per = c_int()
        syms = X11.XGetKeyboardMapping(self.dpy, lo.value, count, byref(per))
        if not syms:
            return
        try:
            for i in range(count):
                kc = lo.value + i
                for level in range(min(per.value, 4)):
                    ks = syms[i * per.value + level]
                    if ks and ks not in self._map:
                        self._map[ks] = (kc, level)
        finally:
            X11.XFree(ctypes.cast(syms, c_void_p))

    def keysym(self, name):
        """Accept a keysym name ('bracketleft', 'Return') or a single character ('!')."""
        if not name:
            return 0
        cached = self._keysym_cache.get(name)
        if cached is not None:
            return cached
        ks = X11.XStringToKeysym(name.encode("utf-8", "ignore"))
        if not ks:
            alias = CHAR_KEYSYM.get(name)
            if alias:
                ks = X11.XStringToKeysym(alias.encode())
        if not ks and len(name) == 1 and ord(name) > 0x7F:
            ks = 0x01000000 + ord(name)
        self._keysym_cache[name] = ks or 0
        return ks or 0

    def _keycode(self, ks):
        kc, level = self._map.get(ks, (0, 0))
        if not kc:
            kc = X11.XKeysymToKeycode(self.dpy, ks)
            level = 0
        return kc, level

    def type_keysym(self, ks):
        if not ks:
            return
        kc, level = self._keycode(ks)
        if not kc:
            return
        add_shift = bool(level & 1) and self.shift_ks not in self.held
        shift_kc = self.shift_kc
        with self.lock:
            if add_shift and shift_kc:
                XTST.XTestFakeKeyEvent(self.dpy, shift_kc, 1, 0)
            XTST.XTestFakeKeyEvent(self.dpy, kc, 1, 0)
            XTST.XTestFakeKeyEvent(self.dpy, kc, 0, 0)
            if add_shift and shift_kc:
                XTST.XTestFakeKeyEvent(self.dpy, shift_kc, 0, 0)
            X11.XFlush(self.dpy)

    def mod(self, ks, down):
        kc, _ = self._keycode(ks)
        if not kc:
            return
        with self.lock:
            XTST.XTestFakeKeyEvent(self.dpy, kc, 1 if down else 0, 0)
            X11.XFlush(self.dpy)
        if down:
            self.held.add(ks)
        else:
            self.held.discard(ks)

    def release_all(self):
        for ks in list(self.held):
            self.mod(ks, False)

    def type_combo(self, spec):
        """Inject 'ctrl+alt+t' or 'ctrl+shift+v' style shortcuts via XTest."""
        parts = [p for p in spec.split("+") if p]
        if not parts:
            return
        mods = [self.keysym(COMBO_MODS.get(m.lower(), m)) for m in parts[:-1]]
        key = self.keysym(parts[-1])
        mods = [m for m in mods if m]
        with self.lock:
            for m in mods:
                kc, _ = self._keycode(m)
                if kc:
                    XTST.XTestFakeKeyEvent(self.dpy, kc, 1, 0)
            if key:
                kc, level = self._keycode(key)
                add_shift = bool(level & 1) and self.shift_ks not in mods
                skc = self.shift_kc
                if add_shift and skc:
                    XTST.XTestFakeKeyEvent(self.dpy, skc, 1, 0)
                if kc:
                    XTST.XTestFakeKeyEvent(self.dpy, kc, 1, 0)
                    XTST.XTestFakeKeyEvent(self.dpy, kc, 0, 0)
                if add_shift and skc:
                    XTST.XTestFakeKeyEvent(self.dpy, skc, 0, 0)
            for m in reversed(mods):
                kc, _ = self._keycode(m)
                if kc:
                    XTST.XTestFakeKeyEvent(self.dpy, kc, 0, 0)
            X11.XFlush(self.dpy)

    def move(self, x, y):
        with self.lock:
            XTST.XTestFakeMotionEvent(self.dpy, 0, x, y, 0)
            X11.XFlush(self.dpy)

    def button(self, b, down):
        with self.lock:
            XTST.XTestFakeButtonEvent(self.dpy, b, 1 if down else 0, 0)
            X11.XFlush(self.dpy)

    def click(self, b):
        with self.lock:
            XTST.XTestFakeButtonEvent(self.dpy, b, 1, 0)
            XTST.XTestFakeButtonEvent(self.dpy, b, 0, 0)
            X11.XFlush(self.dpy)

    def close(self):
        with self.lock:
            if self.dpy:
                try:
                    X11.XCloseDisplay(self.dpy)
                except Exception:
                    pass
                self.dpy = None


KEYMAP = {
    "Enter": "Return", "Backspace": "BackSpace", "Delete": "Delete",
    "Tab": "Tab", "Escape": "Escape", " ": "space", "ArrowUp": "Up",
    "ArrowDown": "Down", "ArrowLeft": "Left", "ArrowRight": "Right",
    "Home": "Home", "End": "End", "PageUp": "Prior", "PageDown": "Next",
    "Meta": "Super_L", "Insert": "Insert",
}
for _i in range(1, 13):
    KEYMAP[f"F{_i}"] = f"F{_i}"

MODS = {
    "Shift": "Shift_L", "Control": "Control_L",
    "Alt": "Alt_L", "Meta": "Super_L",
}

CHAR_KEYSYM = {
    "!": "exclam", "@": "at", "#": "numbersign", "$": "dollar",
    "%": "percent", "^": "asciicircum", "&": "ampersand", "*": "asterisk",
    "(": "parenleft", ")": "parenright", "-": "minus", "_": "underscore",
    "=": "equal", "+": "plus", "[": "bracketleft", "{": "braceleft",
    "]": "bracketright", "}": "braceright", "\\": "backslash", "|": "bar",
    ";": "semicolon", ":": "colon", "'": "apostrophe", '"': "quotedbl",
    ",": "comma", "<": "less", ".": "period", ">": "greater",
    "/": "slash", "?": "question", "`": "grave", "~": "asciitilde",
    " ": "space", "\n": "Return", "\t": "Tab",
}

COMBO_MODS = {
    "ctrl": "Control_L", "control": "Control_L",
    "shift": "Shift_L", "alt": "Alt_L",
    "super": "Super_L", "meta": "Super_L", "win": "Super_L",
}
