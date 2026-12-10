#!/bin/sh
# Preflight check for the ssh-screen v3 server. Run on the Linux host:
#
#     sh install.sh
#
# Only checks dependencies and X11 access; never installs packages itself.

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
echo "ssh-screen v3 / server preflight"
echo "  directory : $DIR"
echo "  python    : $(command -v python3 || echo 'MISSING')"
echo "  xclip     : $(command -v xclip || echo 'MISSING (sudo apt install -y xclip)')"

python3 - <<'PY'
import ctypes
import ctypes.util
import os
import shutil
import sys

ok = True

try:
    import PIL
    print("  Pillow    : %s" % PIL.__version__)
except Exception:
    print("  Pillow    : MISSING      -> sudo apt install -y python3-pil")
    ok = False

for lib in ("X11", "Xtst", "Xfixes", "Xext"):
    path = ctypes.util.find_library(lib)
    if path:
        print("  lib%-6s : %s" % (lib, path))
    else:
        print("  lib%-6s : MISSING      -> sudo apt install -y libx11-6 libxtst6 libxfixes3 libxext6" % lib)
        ok = False

if not shutil.which("xclip"):
    print("  xclip     : MISSING      -> sudo apt install -y xclip")
    ok = False

# Optional accelerators (server falls back cleanly if absent)
tj = ctypes.util.find_library("turbojpeg")
print("  turbojpeg : %s" % (tj or "not found (optional, Pillow JPEG fallback)"))
try:
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    print("  GStreamer : %s (VA-API H.264 available if vah264enc/vaapih264enc present)" % Gst.version_string())
except Exception:
    print("  GStreamer : not found (optional, JPEG mode still works)")

if not ok:
    sys.exit(1)

X11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
X11.XOpenDisplay.restype = ctypes.c_void_p
X11.XOpenDisplay.argtypes = [ctypes.c_char_p]
X11.XCloseDisplay.argtypes = [ctypes.c_void_p]
uid = os.getuid()
for xauth in (
    os.environ.get("SSH_SCREEN_XAUTHORITY"),
    os.environ.get("XAUTHORITY"),
    f"/run/user/{uid}/gdm/Xauthority",
    f"/run/user/{uid}/.Xauthority",
    os.path.expanduser("~/.Xauthority"),
):
    if not xauth or not os.path.exists(xauth):
        continue
    os.environ["XAUTHORITY"] = xauth
    for name in (os.environ.get("SSH_SCREEN_DISPLAY"), os.environ.get("DISPLAY"), ":0", ":1", ":2"):
        if not name:
            continue
        dpy = X11.XOpenDisplay(name.encode())
        if dpy:
            X11.XCloseDisplay(dpy)
            print("  display   : %s  (ok, XAUTHORITY=%s)" % (name, xauth))
            sys.exit(0)

print("  display   : none found (X11 session required; Wayland is not supported)")
sys.exit(1)
PY

status=$?
echo
if [ "$status" -eq 0 ]; then
    echo "Ready. Start it with: bash start.sh"
else
    echo "Fix the items marked MISSING, then run this script again."
fi
exit "$status"
