#!/usr/bin/env python3
"""Hardware VA-API H.264 and MIT-SHM + TurboJPEG dirty-strip encoders for Linux X11."""

import ctypes
import ctypes.util
import io
import struct
import threading
import time
from ctypes import (
    POINTER, Structure, byref, c_char_p, c_int, c_long, c_size_t,
    c_ubyte, c_uint, c_ulong, c_void_p,
)
from PIL import Image

# Optional GStreamer VA-API support
try:
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    HAS_GST = True
except Exception:
    Gst = None
    HAS_GST = False


def _load_lib(name, fallback):
    path = ctypes.util.find_library(name) or fallback
    return ctypes.CDLL(path)


# --- X11 + MIT-SHM bindings --------------------------------------------------

X11 = _load_lib("X11", "libX11.so.6")
XEXT = _load_lib("Xext", "libXext.so.6")
LIBC = _load_lib("c", "libc.so.6")

X11.XOpenDisplay.restype = c_void_p
X11.XOpenDisplay.argtypes = [c_char_p]
X11.XCloseDisplay.argtypes = [c_void_p]
X11.XDefaultRootWindow.restype = c_ulong
X11.XDefaultRootWindow.argtypes = [c_void_p]
X11.XDefaultScreen.restype = c_int
X11.XDefaultScreen.argtypes = [c_void_p]
X11.XDefaultVisual.restype = c_void_p
X11.XDefaultVisual.argtypes = [c_void_p, c_int]
X11.XDefaultDepth.restype = c_uint
X11.XDefaultDepth.argtypes = [c_void_p, c_int]
X11.XDisplayWidth.restype = c_int
X11.XDisplayWidth.argtypes = [c_void_p, c_int]
X11.XDisplayHeight.restype = c_int
X11.XDisplayHeight.argtypes = [c_void_p, c_int]
X11.XGetImage.restype = c_void_p
X11.XGetImage.argtypes = [c_void_p, c_ulong, c_int, c_int, c_uint, c_uint, c_ulong, c_int]
X11.XDestroyImage.argtypes = [c_void_p]
X11.XSync.argtypes = [c_void_p, c_int]


class XImage(Structure):
    _fields_ = [
        ("width", c_int), ("height", c_int), ("xoffset", c_int),
        ("format", c_int), ("data", c_void_p), ("byte_order", c_int),
        ("bitmap_unit", c_int), ("bitmap_bit_order", c_int),
        ("bitmap_pad", c_int), ("depth", c_int), ("bytes_per_line", c_int),
        ("bits_per_pixel", c_int), ("red_mask", c_ulong),
        ("green_mask", c_ulong), ("blue_mask", c_ulong), ("obdata", c_void_p),
    ]


class XShmSegmentInfo(Structure):
    _fields_ = [
        ("shmseg", c_ulong),
        ("shmid", c_int),
        ("shmaddr", c_void_p),
        ("readOnly", c_int),
    ]


XEXT.XShmQueryExtension.restype = c_int
XEXT.XShmQueryExtension.argtypes = [c_void_p]
XEXT.XShmCreateImage.restype = POINTER(XImage)
XEXT.XShmCreateImage.argtypes = [
    c_void_p, c_void_p, c_uint, c_int, c_void_p, POINTER(XShmSegmentInfo), c_uint, c_uint
]
XEXT.XShmAttach.restype = c_int
XEXT.XShmAttach.argtypes = [c_void_p, POINTER(XShmSegmentInfo)]
XEXT.XShmDetach.restype = c_int
XEXT.XShmDetach.argtypes = [c_void_p, POINTER(XShmSegmentInfo)]
XEXT.XShmGetImage.restype = c_int
XEXT.XShmGetImage.argtypes = [c_void_p, c_ulong, POINTER(XImage), c_int, c_int, c_ulong]

LIBC.shmget.restype = c_int
LIBC.shmget.argtypes = [c_int, c_size_t, c_int]
LIBC.shmat.restype = c_void_p
LIBC.shmat.argtypes = [c_int, c_void_p, c_int]
LIBC.shmdt.restype = c_int
LIBC.shmdt.argtypes = [c_void_p]
LIBC.shmctl.restype = c_int
LIBC.shmctl.argtypes = [c_int, c_int, c_void_p]
LIBC.memcmp.restype = c_int
LIBC.memcmp.argtypes = [c_void_p, c_void_p, c_size_t]

IPC_PRIVATE = 0
IPC_CREAT = 0o1000
IPC_RMID = 0
ZPIXMAP = 2
ALL_PLANES = 0xFFFFFFFF


class ShmScreenGrabber:
    """Zero-socket-copy X11 screen grabber using MIT-SHM (~0.5 ms per 1080p grab)."""

    def __init__(self, display_name=None):
        self.dpy = X11.XOpenDisplay(display_name.encode() if display_name else None)
        if not self.dpy:
            raise RuntimeError("Cannot open X11 display")
        scr = X11.XDefaultScreen(self.dpy)
        self.root = X11.XDefaultRootWindow(self.dpy)
        self.w = X11.XDisplayWidth(self.dpy, scr)
        self.h = X11.XDisplayHeight(self.dpy, scr)
        self.shm_ok = False
        self.shminfo = XShmSegmentInfo()
        self.ximg = None
        self.buf_type = None
        self.shm_buf = None
        self.size = 0
        self.stride = self.w * 4
        self._init_shm(scr)

    def _init_shm(self, scr):
        if not XEXT.XShmQueryExtension(self.dpy):
            return
        vis = X11.XDefaultVisual(self.dpy, scr)
        depth = X11.XDefaultDepth(self.dpy, scr)
        ximg_ptr = XEXT.XShmCreateImage(
            self.dpy, vis, depth, ZPIXMAP, None, byref(self.shminfo), self.w, self.h
        )
        if not ximg_ptr:
            return
        ximg = ximg_ptr.contents
        size = ximg.bytes_per_line * ximg.height
        shmid = LIBC.shmget(IPC_PRIVATE, size, IPC_CREAT | 0o600)
        if shmid < 0:
            X11.XDestroyImage(ctypes.cast(ximg_ptr, c_void_p))
            return
        addr = LIBC.shmat(shmid, None, 0)
        if addr in (None, c_void_p(-1).value, 0xFFFFFFFFFFFFFFFF):
            LIBC.shmctl(shmid, IPC_RMID, None)
            X11.XDestroyImage(ctypes.cast(ximg_ptr, c_void_p))
            return
        self.shminfo.shmid = shmid
        self.shminfo.shmaddr = addr
        self.shminfo.readOnly = 0
        ximg.data = addr
        if not XEXT.XShmAttach(self.dpy, byref(self.shminfo)):
            LIBC.shmdt(addr)
            LIBC.shmctl(shmid, IPC_RMID, None)
            X11.XDestroyImage(ctypes.cast(ximg_ptr, c_void_p))
            return
        X11.XSync(self.dpy, 0)
        # Mark segment for auto-removal once detached/exited so no SHM leaks occur
        LIBC.shmctl(shmid, IPC_RMID, None)
        self.ximg = ximg_ptr
        self.size = size
        self.stride = ximg.bytes_per_line
        self.buf_type = (c_ubyte * size)
        self.shm_buf = self.buf_type.from_address(addr)
        self.shm_ok = True

    def grab_shm(self) -> bool:
        """Capture directly into the shared-memory buffer with zero Python copies."""
        if not self.shm_ok:
            return False
        return bool(XEXT.XShmGetImage(self.dpy, self.root, self.ximg, 0, 0, ALL_PLANES))

    def grab_bytes(self):
        """Return (bytes_snapshot, addr_or_None, stride)."""
        if self.shm_ok and self.grab_shm():
            return bytes(self.shm_buf), self.shminfo.shmaddr, self.stride
        xi = X11.XGetImage(self.dpy, self.root, 0, 0, self.w, self.h, ALL_PLANES, ZPIXMAP)
        if not xi:
            raise RuntimeError("XGetImage failed")
        st = ctypes.cast(xi, POINTER(XImage)).contents
        stride = st.bytes_per_line
        raw = ctypes.string_at(st.data, stride * self.h)
        X11.XDestroyImage(xi)
        return raw, None, stride

    def close(self):
        if self.dpy:
            if self.shm_ok:
                XEXT.XShmDetach(self.dpy, byref(self.shminfo))
                X11.XSync(self.dpy, 0)
                LIBC.shmdt(self.shminfo.shmaddr)
                X11.XDestroyImage(ctypes.cast(self.ximg, c_void_p))
                self.shm_ok = False
            X11.XCloseDisplay(self.dpy)
            self.dpy = None


# --- libturbojpeg SIMD wrapper -----------------------------------------------

class TurboJpegWrapper:
    """Direct BGRX -> JPEG SIMD encoder via libturbojpeg.so.0 (falls back to Pillow)."""

    TJPF_BGRX = 7
    TJSAMP_444 = 0
    TJSAMP_420 = 2
    TJFLAG_FASTDCT = 2048

    def __init__(self):
        self.tj = None
        self.handle = None
        try:
            self.tj = _load_lib("turbojpeg", "libturbojpeg.so.0")
            self.tj.tjInitCompress.restype = c_void_p
            self.tj.tjInitCompress.argtypes = []
            self.tj.tjCompress2.restype = c_int
            self.tj.tjCompress2.argtypes = [
                c_void_p, c_void_p, c_int, c_int, c_int, c_int,
                POINTER(c_void_p), POINTER(c_ulong), c_int, c_int, c_int
            ]
            self.tj.tjFree.argtypes = [c_void_p]
            self.tj.tjDestroy.argtypes = [c_void_p]
            self.handle = self.tj.tjInitCompress()
        except Exception:
            self.tj = None
            self.handle = None

    @property
    def available(self):
        return bool(self.tj and self.handle)

    def encode_strip(self, raw_bytes, base_addr, stride, w, y0, h, quality=75, subsamp_444=True):
        if self.available:
            jpeg_ptr = c_void_p()
            jpeg_size = c_ulong(0)
            subsamp = self.TJSAMP_444 if subsamp_444 else self.TJSAMP_420
            if base_addr:
                src_ptr = c_void_p(base_addr + y0 * stride)
            else:
                slice_bytes = raw_bytes[y0 * stride:(y0 + h) * stride]
                src_ptr = ctypes.cast(ctypes.c_char_p(slice_bytes), c_void_p)
            rc = self.tj.tjCompress2(
                self.handle, src_ptr, w, stride, h, self.TJPF_BGRX,
                byref(jpeg_ptr), byref(jpeg_size), subsamp, int(quality), self.TJFLAG_FASTDCT
            )
            if rc == 0 and jpeg_ptr.value:
                try:
                    return ctypes.string_at(jpeg_ptr.value, jpeg_size.value)
                finally:
                    self.tj.tjFree(jpeg_ptr)
        # Fallback to Pillow
        if raw_bytes is not None:
            strip = raw_bytes[y0 * stride:(y0 + h) * stride]
        elif base_addr:
            strip = ctypes.string_at(base_addr + y0 * stride, h * stride)
        else:
            raise RuntimeError("No source buffer for JPEG encoding")
        im = Image.frombytes("RGB", (w, h), strip, "raw", "BGRX", stride, 1)
        bio = io.BytesIO()
        im.save(bio, "JPEG", quality=int(quality), subsampling=0 if subsamp_444 else 2)
        return bio.getvalue()

    def close(self):
        if self.tj and self.handle:
            try:
                self.tj.tjDestroy(self.handle)
            except Exception:
                pass
            self.handle = None


class DirtyTileStreamer:
    """Captures via MIT-SHM and encodes only dirty horizontal strips via TurboJPEG."""

    NUM_STRIPS = 12

    def __init__(self, display_name=":0"):
        self.grabber = ShmScreenGrabber(display_name)
        self.tj = TurboJpegWrapper()
        self.w = self.grabber.w
        self.h = self.grabber.h
        self.prev = None
        self._prev_buf = (c_ubyte * self.grabber.size)() if (self.grabber.shm_ok and self.grabber.size > 0) else None
        self._prev_addr = ctypes.addressof(self._prev_buf) if self._prev_buf is not None else 0
        self._has_prev = False
        self.lock = threading.Lock()

    def reset(self):
        with self.lock:
            self.prev = None
            self._has_prev = False

    def next_packet(self, force=False, quality_preset="balanced"):
        """Return (payload_bytes_or_None, capture_encode_ms, is_full)."""
        if quality_preset == "ultra":
            q, s444 = 86, True
        elif quality_preset == "fast":
            q, s444 = 55, False
        else:
            q, s444 = 75, True

        t0 = time.perf_counter()
        with self.lock:
            w, h = self.w, self.h
            strip_h = (h + self.NUM_STRIPS - 1) // self.NUM_STRIPS

            # Zero-allocation single-pass SHM path: compare each strip in-place via
            # libc memcmp and only copy dirty strips into the persistent prev buffer.
            if self._prev_buf is not None and self.grabber.grab_shm():
                shm_addr = self.grabber.shminfo.shmaddr
                stride = self.grabber.stride
                use_prev = self._has_prev and not force
                parts = []
                total_strips = 0
                for idx in range(self.NUM_STRIPS):
                    y0 = idx * strip_h
                    if y0 >= h:
                        break
                    total_strips += 1
                    sh = min(strip_h, h - y0)
                    o0 = y0 * stride
                    nbytes = sh * stride
                    if use_prev and LIBC.memcmp(shm_addr + o0, self._prev_addr + o0, nbytes) == 0:
                        continue
                    jpg = self.tj.encode_strip(None, shm_addr, stride, w, y0, sh, q, s444)
                    ctypes.memmove(self._prev_addr + o0, shm_addr + o0, nbytes)
                    parts.append(struct.pack("<HHI", y0, sh, len(jpg)) + jpg)

                self._has_prev = True
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if not parts:
                    return None, dt_ms, False
                is_full = (not use_prev) or (len(parts) == total_strips)
                body = struct.pack("<HHH", w, h, len(parts)) + b"".join(parts)
                return body, dt_ms, is_full

            # Non-SHM XGetImage fallback path
            raw, base_addr, stride = self.grabber.grab_bytes()
            prev = self.prev
            if not force and prev is not None and raw == prev:
                return None, (time.perf_counter() - t0) * 1000.0, False

            raw_mv = memoryview(raw)
            prev_mv = memoryview(prev) if (prev is not None and not force) else None

            parts = []
            total_strips = 0
            for idx in range(self.NUM_STRIPS):
                y0 = idx * strip_h
                if y0 >= h:
                    break
                total_strips += 1
                sh = min(strip_h, h - y0)
                if prev_mv is not None:
                    o0 = y0 * stride
                    o1 = (y0 + sh) * stride
                    if raw_mv[o0:o1] == prev_mv[o0:o1]:
                        continue
                jpg = self.tj.encode_strip(raw, base_addr, stride, w, y0, sh, q, s444)
                parts.append(struct.pack("<HHI", y0, sh, len(jpg)) + jpg)

            self.prev = raw
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if not parts:
                return None, dt_ms, False
            is_full = prev_mv is None or len(parts) == total_strips
            body = struct.pack("<HHH", w, h, len(parts)) + b"".join(parts)
            return body, dt_ms, is_full

    def close(self):
        self.grabber.close()
        self.tj.close()


# --- Intel QuickSync VA-API H.264 Low-Power Streamer -------------------------

def _has_h264_idr_or_sps(annexb: bytes) -> bool:
    """Scan Annex-B start codes to confirm presence of SPS (7) or IDR (5) NAL."""
    n = len(annexb)
    i = 0
    while i < n - 4:
        idx = annexb.find(b"\x00\x00\x01", i)
        if idx < 0 or idx + 3 >= n:
            break
        nal_type = annexb[idx + 3] & 0x1F
        if nal_type in (5, 7):
            return True
        i = idx + 3
    return False


class VaapiH264Streamer:
    """Low-latency Intel VA-API H.264 Annex-B encoder using GStreamer vah264lpenc."""

    QUALITY_QP = {
        "ultra": (18, 20),
        "balanced": (22, 25),
        "fast": (28, 31),
    }

    def __init__(self, display_name=":0", fps=30, quality_preset="balanced"):
        if not HAS_GST:
            raise RuntimeError("GStreamer PyGObject not available")
        self.display_name = display_name
        self.fps = int(fps)
        self.quality_preset = quality_preset
        self.pipe = None
        self.enc = None
        self.sink = None
        self.bus = None
        self._empty_pulls = 0
        self._last_keyreq_t = 0.0
        self.encoder_elem_name = self._pick_encoder_element()
        if not self.encoder_elem_name:
            raise RuntimeError("No VA-API H.264 encoder element found")
        self.lock = threading.Lock()
        self._build_pipeline()

    @staticmethod
    def _pick_encoder_element():
        if not HAS_GST:
            return None
        for name in ("vah264lpenc", "vah264enc", "vaapih264enc"):
            if Gst.ElementFactory.find(name):
                return name
        return None

    @classmethod
    def probe_available(cls):
        return bool(cls._pick_encoder_element())

    def _build_pipeline(self):
        self._stop_unlocked()
        qpi, qpp = self.QUALITY_QP.get(self.quality_preset, (22, 25))
        fps = max(5, min(60, int(self.fps)))
        key_int = min(1024, fps * 30)
        if self.encoder_elem_name in ("vah264lpenc", "vah264enc"):
            enc_str = (
                f"vapostproc ! {self.encoder_elem_name} name=enc "
                f"target-usage=7 rate-control=cqp qpi={qpi} qpp={qpp} "
                f"key-int-max={key_int} b-frames=0 ref-frames=1"
            )
        else:
            enc_str = (
                f"vaapipostproc ! vaapih264enc name=enc "
                f"rate-control=cqp init-qp={qpi} keyframe-period={key_int} max-bframes=0 refs=1"
            )

        # Leaky queue BEFORE the H.264 encoder ensures raw frames drop safely if
        # downstream slows down, while appsink drop=false keeps the encoded H.264
        # DPB reference chain unbroken. max-buffers=2 minimizes queue latency and
        # stale P-frame backlog on reconnect/PLI.
        pipe_desc = (
            f"ximagesrc display-name={self.display_name} use-damage=0 show-pointer=0 "
            f"! video/x-raw,framerate={fps}/1 "
            f"! queue max-size-buffers=1 leaky=downstream "
            f"! {enc_str} "
            f"! h264parse config-interval=-1 "
            f"! video/x-h264,profile=constrained-baseline,stream-format=byte-stream,alignment=au "
            f"! appsink name=sink emit-signals=false sync=false max-buffers=2 drop=false"
        )
        self.pipe = Gst.parse_launch(pipe_desc)
        self.enc = self.pipe.get_by_name("enc")
        self.sink = self.pipe.get_by_name("sink")
        self.bus = self.pipe.get_bus()
        self._empty_pulls = 0
        self._last_keyreq_t = time.monotonic()
        ret = self.pipe.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self._stop_unlocked()
            raise RuntimeError("Failed to start VA-API H.264 pipeline")

    def set_params(self, fps=None, quality_preset=None):
        with self.lock:
            rebuild = False
            if fps is not None and int(fps) != self.fps:
                self.fps = max(5, min(60, int(fps)))
                rebuild = True
            if quality_preset is not None and quality_preset != self.quality_preset:
                self.quality_preset = quality_preset
                qpi, qpp = self.QUALITY_QP.get(quality_preset, (22, 25))
                if self.enc is not None and self.encoder_elem_name in ("vah264lpenc", "vah264enc"):
                    try:
                        self.enc.set_property("qpi", qpi)
                        self.enc.set_property("qpp", qpp)
                    except Exception:
                        rebuild = True
                else:
                    rebuild = True
            if rebuild:
                self._build_pipeline()
            else:
                self._force_keyframe_unlocked()

    def _force_keyframe_unlocked(self):
        if not self.pipe or not self.sink:
            return
        try:
            st = Gst.Structure.new_from_string("GstForceKeyUnit, all-headers=(boolean)true")
            ev = Gst.Event.new_custom(Gst.EventType.CUSTOM_UPSTREAM, st)
            self.sink.send_event(ev)
        except Exception:
            pass

    def request_keyframe(self, min_interval: float = 0.25) -> bool:
        with self.lock:
            now = time.monotonic()
            if min_interval > 0 and (now - self._last_keyreq_t) < min_interval:
                return False
            self._last_keyreq_t = now
            self._force_keyframe_unlocked()
            return True

    def pull_au(self, timeout_ms=100):
        """Pull next H.264 access unit: returns (bytes, is_keyframe) or (None, False)."""
        with self.lock:
            sink = self.sink
            bus = self.bus
        if sink is None:
            return None, False

        # Check GStreamer bus for fatal errors or EOS and self-heal pipeline
        if bus is not None:
            msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                print(f"vaapi pipeline bus event ({msg.type}), rebuilding...", flush=True)
                with self.lock:
                    try:
                        self._build_pipeline()
                    except Exception as exc:
                        print(f"vaapi pipeline rebuild failed: {exc}", flush=True)
                return None, False

        sample = sink.emit("try-pull-sample", int(timeout_ms * 1_000_000))
        if not sample:
            self._empty_pulls += 1
            if self._empty_pulls >= 30:
                print("vaapi pipeline stalled (~2.5s no frames), rebuilding...", flush=True)
                with self.lock:
                    try:
                        self._build_pipeline()
                    except Exception as exc:
                        print(f"vaapi pipeline stall rebuild failed: {exc}", flush=True)
            return None, False
        self._empty_pulls = 0
        buf = sample.get_buffer()
        flags = buf.get_flags()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None, False
        try:
            data = bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)
        is_key = (not bool(flags & Gst.BufferFlags.DELTA_UNIT)) or _has_h264_idr_or_sps(data[:256])
        return data, is_key

    def _stop_unlocked(self):
        if self.pipe is not None:
            try:
                self.pipe.set_state(Gst.State.NULL)
            except Exception:
                pass
            self.pipe = None
            self.enc = None
            self.sink = None
            self.bus = None
            self._empty_pulls = 0

    def close(self):
        with self.lock:
            self._stop_unlocked()
