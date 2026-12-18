#!/usr/bin/env python3
"""Event-driven X11 CLIPBOARD watcher and reader/writer for Linux."""

import ctypes
import ctypes.util
import hashlib
import os
import select
import shutil
import subprocess
import threading
import time
from ctypes import (
    CFUNCTYPE, POINTER, Structure, byref, c_char, c_char_p, c_int, c_uint,
    c_ulong, c_void_p,
)

MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_IMG_BYTES = 8 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TEXT_TARGETS = ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING", "TEXT")
TERMINAL_CLASSES = frozenset({
    "gnome-terminal", "gnome-terminal-server", "kgx", "org.gnome.console",
    "xfce4-terminal", "konsole", "tilix", "terminator", "alacritty",
    "kitty", "wezterm", "org.wezfurlong.wezterm", "urxvt", "rxvt",
    "xterm", "uxterm", "mate-terminal", "lxterminal", "qterminal",
    "st", "st-256color", "foot", "guake", "tilda", "sakura",
    "terminology", "deepin-terminal", "hyper", "tabby", "rio",
    "ghostty", "com.mitchellh.ghostty", "cool-retro-term",
})


def _load_lib(name, fallback):
    path = ctypes.util.find_library(name) or fallback
    return ctypes.CDLL(path)


X11 = _load_lib("X11", "libX11.so.6")
try:
    X11.XInitThreads()
except AttributeError:
    pass

try:
    XFIXES = _load_lib("Xfixes", "libXfixes.so.3")
except OSError:
    XFIXES = None

X11.XOpenDisplay.restype = c_void_p
X11.XOpenDisplay.argtypes = [c_char_p]
X11.XCloseDisplay.argtypes = [c_void_p]
X11.XDefaultRootWindow.restype = c_ulong
X11.XDefaultRootWindow.argtypes = [c_void_p]
X11.XInternAtom.restype = c_ulong
X11.XInternAtom.argtypes = [c_void_p, c_char_p, c_int]
X11.XConnectionNumber.restype = c_int
X11.XConnectionNumber.argtypes = [c_void_p]
X11.XPending.restype = c_int
X11.XPending.argtypes = [c_void_p]
X11.XNextEvent.restype = c_int
X11.XNextEvent.argtypes = [c_void_p, c_void_p]
X11.XFlush.argtypes = [c_void_p]
X11.XFree.argtypes = [c_void_p]
X11.XGetInputFocus.argtypes = [c_void_p, POINTER(c_ulong), POINTER(c_int)]
X11.XQueryTree.restype = c_int
X11.XQueryTree.argtypes = [
    c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_ulong),
    POINTER(POINTER(c_ulong)), POINTER(c_uint),
]


class XClassHint(Structure):
    _fields_ = [("res_name", c_void_p), ("res_class", c_void_p)]


X11.XGetClassHint.restype = c_int
X11.XGetClassHint.argtypes = [c_void_p, c_ulong, POINTER(XClassHint)]

_X_ERR_HANDLER_TYPE = CFUNCTYPE(c_int, c_void_p, c_void_p)
_X_IGNORE_ERR = _X_ERR_HANDLER_TYPE(lambda _dpy, _ev: 0)
X11.XSetErrorHandler.restype = c_void_p
X11.XSetErrorHandler.argtypes = [_X_ERR_HANDLER_TYPE]
X11.XSetErrorHandler(_X_IGNORE_ERR)

if XFIXES is not None:
    XFIXES.XFixesQueryExtension.restype = c_int
    XFIXES.XFixesQueryExtension.argtypes = [c_void_p, POINTER(c_int), POINTER(c_int)]
    XFIXES.XFixesSelectSelectionInput.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]


class XFixesSelectionNotifyEvent(Structure):
    _fields_ = [
        ("type", c_int),
        ("serial", c_ulong),
        ("send_event", c_int),
        ("display", c_void_p),
        ("window", c_ulong),
        ("subtype", c_int),
        ("owner", c_ulong),
        ("selection", c_ulong),
        ("timestamp", c_ulong),
        ("selection_timestamp", c_ulong),
    ]


def canonical_text(s: str) -> str:
    return s.replace("\r\n", "\n")


def text_hash(s: str) -> str:
    return hashlib.sha256(canonical_text(s).encode("utf-8")).hexdigest()


def bytes_hash(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class ClipboardManager:
    """Watches X11 CLIPBOARD via XFixes and transfers text/PNG via xclip."""

    def __init__(self, display_name: str, xauthority: str | None = None):
        self._display = display_name or ":0"
        self._env = os.environ.copy()
        self._env["DISPLAY"] = self._display
        if xauthority:
            self._env["XAUTHORITY"] = xauthority
        self.xclip_path = shutil.which("xclip")
        self.available = bool(self.xclip_path)

        self._lock = threading.Lock()
        self._last_text = ""
        self._last_text_hash = ""
        self._last_img_hash = ""
        self._ime_lock = threading.Lock()
        self._focus_lock = threading.Lock()
        self._focus_dpy = None
        self._saved_clip = None
        self._restore_timer = None
        self._restore_gen = 0
        self._stop = threading.Event()
        self._thread = None

    def read_targets(self) -> set[str]:
        if not self.xclip_path:
            return set()
        try:
            res = subprocess.run(
                [self.xclip_path, "-selection", "clipboard", "-o", "-t", "TARGETS"],
                env=self._env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            )
            if res.returncode != 0:
                return set()
            return {line.strip() for line in res.stdout.decode("utf-8", "ignore").splitlines() if line.strip()}
        except Exception:
            return set()

    def read_text(self) -> str | None:
        if not self.xclip_path:
            return None
        for cmd in (
            [self.xclip_path, "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
            [self.xclip_path, "-selection", "clipboard", "-o"],
        ):
            try:
                res = subprocess.run(
                    cmd,
                    env=self._env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                )
                if res.returncode == 0:
                    if len(res.stdout) > MAX_TEXT_BYTES:
                        return None
                    return canonical_text(res.stdout.decode("utf-8", errors="replace"))
            except Exception:
                continue
        return None

    def read_png(self) -> bytes | None:
        if not self.xclip_path:
            return None
        try:
            res = subprocess.run(
                [self.xclip_path, "-selection", "clipboard", "-o", "-t", "image/png"],
                env=self._env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            if res.returncode != 0:
                return None
            data = res.stdout
            if not data.startswith(PNG_MAGIC) or len(data) > MAX_IMG_BYTES:
                return None
            return data
        except Exception:
            return None

    def _write_text_raw(self, text: str) -> bool:
        if not self.xclip_path or text is None:
            return False
        canon = canonical_text(text)
        raw = canon.encode("utf-8")
        if len(raw) > MAX_TEXT_BYTES:
            return False
        h = text_hash(canon)
        # Update hash BEFORE invoking xclip so XFixes selection-owner event won't echo back.
        with self._lock:
            self._last_text = canon
            self._last_text_hash = h
        proc = None
        try:
            proc = subprocess.Popen(
                [self.xclip_path, "-selection", "clipboard", "-i"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._env,
                close_fds=True,
            )
            proc.communicate(raw, timeout=2.0)
            return proc.returncode == 0
        except Exception:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            return False

    def _write_png_raw(self, png_bytes: bytes) -> bool:
        if not self.xclip_path or not png_bytes:
            return False
        if not png_bytes.startswith(PNG_MAGIC) or len(png_bytes) > MAX_IMG_BYTES:
            return False
        h = bytes_hash(png_bytes)
        with self._lock:
            self._last_img_hash = h
        proc = None
        try:
            proc = subprocess.Popen(
                [self.xclip_path, "-selection", "clipboard", "-i", "-t", "image/png"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._env,
                close_fds=True,
            )
            proc.communicate(png_bytes, timeout=2.5)
            return proc.returncode == 0
        except Exception:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            return False

    def cancel_pending_restore(self):
        with self._ime_lock:
            self._restore_gen += 1
            if self._restore_timer is not None:
                self._restore_timer.cancel()
                self._restore_timer = None
            self._saved_clip = None

    def write_text(self, text: str) -> bool:
        self.cancel_pending_restore()
        return self._write_text_raw(text)

    def write_png(self, png_bytes: bytes) -> bool:
        self.cancel_pending_restore()
        return self._write_png_raw(png_bytes)

    def write_ephemeral_text(self, text: str) -> bool:
        """Write transient IME text to CLIPBOARD while snapshotting user's prior clipboard."""
        if not self.xclip_path or not text:
            return False
        with self._ime_lock:
            self._restore_gen += 1
            if self._restore_timer is not None:
                self._restore_timer.cancel()
                self._restore_timer = None
            if self._saved_clip is None:
                targets = self.read_targets()
                if not targets:
                    self._saved_clip = ("empty", None)
                elif "image/png" in targets and not any(t in targets for t in TEXT_TARGETS):
                    png = self.read_png()
                    self._saved_clip = ("image", png) if png else ("empty", None)
                else:
                    txt = self.read_text()
                    self._saved_clip = ("text", txt) if txt is not None else ("empty", None)
            return self._write_text_raw(text)

    def schedule_restore(self, delay: float = 0.35):
        with self._ime_lock:
            if self._saved_clip is None:
                return
            if self._restore_timer is not None:
                self._restore_timer.cancel()
            gen = self._restore_gen
            t = threading.Timer(delay, self._do_restore, args=(gen,))
            t.daemon = True
            self._restore_timer = t
            t.start()

    def _do_restore(self, gen: int):
        with self._ime_lock:
            if gen != self._restore_gen:
                return
            saved = self._saved_clip
            self._saved_clip = None
            self._restore_timer = None
            if not saved:
                return
            kind, data = saved
            if kind == "text" and data is not None:
                self._write_text_raw(data)
            elif kind == "image" and data:
                self._write_png_raw(data)

    def _close_focus_dpy_unlocked(self):
        if self._focus_dpy:
            try:
                X11.XCloseDisplay(self._focus_dpy)
            except Exception:
                pass
            self._focus_dpy = None

    def get_focused_window_class(self) -> tuple[str, str]:
        """Return (res_name, res_class) of the currently focused X11 window (persistent dpy)."""
        with self._focus_lock:
            if not self._focus_dpy:
                self._focus_dpy = X11.XOpenDisplay(self._display.encode("utf-8"))
            dpy = self._focus_dpy
            if not dpy:
                return ("", "")
            try:
                win = c_ulong(0)
                revert = c_int(0)
                X11.XGetInputFocus(dpy, byref(win), byref(revert))
                cur = win.value
                for _ in range(16):
                    if cur <= 1:
                        break
                    ch = XClassHint()
                    if X11.XGetClassHint(dpy, cur, byref(ch)):
                        rn = ctypes.string_at(ch.res_name).decode("utf-8", "ignore") if ch.res_name else ""
                        rc = ctypes.string_at(ch.res_class).decode("utf-8", "ignore") if ch.res_class else ""
                        if ch.res_name:
                            X11.XFree(ch.res_name)
                        if ch.res_class:
                            X11.XFree(ch.res_class)
                        return (rn, rc)
                    root, parent = c_ulong(0), c_ulong(0)
                    children = POINTER(c_ulong)()
                    nchildren = c_uint(0)
                    if not X11.XQueryTree(dpy, cur, byref(root), byref(parent), byref(children), byref(nchildren)):
                        break
                    if children:
                        X11.XFree(children)
                    if parent.value == 0 or parent.value == root.value:
                        break
                    cur = parent.value
                return ("", "")
            except Exception:
                self._close_focus_dpy_unlocked()
                return ("", "")

    def is_focused_terminal(self) -> bool:
        rn, rc = self.get_focused_window_class()
        return rn.lower() in TERMINAL_CLASSES or rc.lower() in TERMINAL_CLASSES

    def start(self, loop, on_change):
        if not self.available or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._watch_loop, args=(loop, on_change), daemon=True
        )
        self._thread.start()

    def stop(self):
        self.cancel_pending_restore()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        with self._focus_lock:
            self._close_focus_dpy_unlocked()

    def _inspect_and_emit(self, loop, on_change):
        targets = self.read_targets()
        if not targets or any(t in targets for t in TEXT_TARGETS):
            txt = self.read_text()
            if txt:
                h = text_hash(txt)
                emit = False
                with self._lock:
                    if h != self._last_text_hash:
                        self._last_text = txt
                        self._last_text_hash = h
                        emit = True
                if emit:
                    self.cancel_pending_restore()
                    try:
                        loop.call_soon_threadsafe(on_change, "text", txt)
                    except RuntimeError:
                        pass
        elif "image/png" in targets:
            png_bytes = self.read_png()
            if png_bytes:
                h = bytes_hash(png_bytes)
                emit = False
                with self._lock:
                    if h != self._last_img_hash:
                        self._last_img_hash = h
                        emit = True
                if emit:
                    self.cancel_pending_restore()
                    try:
                        loop.call_soon_threadsafe(on_change, "image", png_bytes)
                    except RuntimeError:
                        pass

    def _watch_loop(self, loop, on_change):
        dpy = X11.XOpenDisplay(self._display.encode("utf-8"))
        xfixes_ok = False
        ev_base = c_int(0)
        err_base = c_int(0)
        clip_atom = 0
        xfd = -1

        if dpy and XFIXES is not None:
            try:
                if XFIXES.XFixesQueryExtension(dpy, byref(ev_base), byref(err_base)):
                    root = X11.XDefaultRootWindow(dpy)
                    clip_atom = X11.XInternAtom(dpy, b"CLIPBOARD", 0)
                    XFIXES.XFixesSelectSelectionInput(dpy, root, clip_atom, 1)
                    X11.XFlush(dpy)
                    xfd = X11.XConnectionNumber(dpy)
                    xfixes_ok = True
            except Exception:
                xfixes_ok = False

        try:
            if xfixes_ok and xfd >= 0:
                ev_buf = (c_char * 192)()
                while not self._stop.is_set():
                    try:
                        ready, _, _ = select.select([xfd], [], [], 0.5)
                    except Exception:
                        break
                    if not ready:
                        continue
                    changed = False
                    while X11.XPending(dpy) > 0:
                        X11.XNextEvent(dpy, ev_buf)
                        ev = ctypes.cast(ev_buf, POINTER(XFixesSelectionNotifyEvent)).contents
                        if ev.type == ev_base.value and ev.selection == clip_atom:
                            changed = True
                    if changed and not self._stop.is_set():
                        time.sleep(0.03)
                        self._inspect_and_emit(loop, on_change)
            else:
                while not self._stop.is_set():
                    self._inspect_and_emit(loop, on_change)
                    self._stop.wait(0.5)
        finally:
            if dpy:
                X11.XCloseDisplay(dpy)
