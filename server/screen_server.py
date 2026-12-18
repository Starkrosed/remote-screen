#!/usr/bin/env python3
"""Low-latency remote desktop server v3 (Intel VA-API H.264 + MIT-SHM TurboJPEG + Dual WebSockets)."""

import asyncio
import base64
import hmac
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import time
from urllib.parse import parse_qs, urlparse

# Import XInitThreads + XFixes/XTest helpers first
import x11_input as x11_base
from clipboard_sync import ClipboardManager
from media_encoder import DirtyTileStreamer, VaapiH264Streamer
from ws_proto import (
    OP_BIN, OP_CLOSE, OP_TEXT, encode_ws_frame, encode_ws_header,
    make_accept_key, read_ws_message,
)

PORT = int(os.environ.get("SSH_SCREEN_PORT", "8000"))
BIND = os.environ.get("SSH_SCREEN_BIND", "0.0.0.0")
DEFAULT_FPS = int(float(os.environ.get("SSH_SCREEN_FPS", "30")))
DEFAULT_QUALITY = os.environ.get("SSH_SCREEN_QUALITY_PRESET", "balanced")
DEFAULT_IDLE_SLEEP = max(0, int(float(os.environ.get("SSH_SCREEN_IDLE_SLEEP", "300"))))
POWER_HELPER = os.environ.get("SSH_SCREEN_POWER_HELPER", "/usr/local/sbin/minipc-power-mode.sh")
TOKEN = os.environ.get("SSH_SCREEN_TOKEN", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
WEB_UI_PATH = os.path.join(HERE, "web_ui.html")

PAUSE_GRACE_S = 3.0
WRITE_BUF_DROP_THRESHOLD = 256 * 1024


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _check_auth(path_and_query: str, headers: dict, peer_ip: str) -> bool:
    if not TOKEN:
        return True
    parsed = urlparse(path_and_query)
    if parsed.path in ("/health", "/stats") and peer_ip == "127.0.0.1":
        return True
    qs = parse_qs(parsed.query)
    tok = (qs.get("token") or [""])[0]
    if tok and hmac.compare_digest(tok, TOKEN):
        return True
    cookie_hdr = headers.get("cookie", "")
    for part in cookie_hdr.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "screen_tok" and hmac.compare_digest(v, TOKEN):
            return True
    return False


class PowerController:
    """Optional dynamic hardware power-profile switcher (high <-> low via sudo helper)."""

    def __init__(self, helper_path: str):
        self.helper_path = helper_path
        self.sudo_path = shutil.which("sudo")
        self.available = bool(helper_path and os.path.isfile(helper_path) and self.sudo_path)
        self.mode = "unknown" if self.available else "n/a"
        self._desired = None
        self._task = None

    def request(self, mode: str):
        if not self.available or mode not in ("high", "low"):
            return
        if self._desired == mode and (self.mode == mode or (self._task and not self._task.done())):
            return
        self._desired = mode
        if self._task is None or self._task.done():
            try:
                self._task = asyncio.create_task(self._apply_loop())
            except RuntimeError:
                pass

    async def _apply_loop(self):
        while self.available and self._desired and self._desired != self.mode:
            target = self._desired
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.sudo_path, "-n", self.helper_path, target,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    _, err = await asyncio.wait_for(proc.communicate(), timeout=4.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                    log(f"power helper timeout switching to {target}")
                    break
                if proc.returncode == 0:
                    if self.mode != target:
                        self.mode = target
                        log(f"hardware power mode -> {target}")
                else:
                    msg = (err or b"").decode("utf-8", "replace").strip()
                    log(f"power helper disabled (rc={proc.returncode}): {msg or 'sudo -n failed'}")
                    self.available = False
                    self.mode = "n/a"
                    break
            except Exception as exc:
                log(f"power helper error ({exc}); disabling dynamic power control")
                self.available = False
                self.mode = "n/a"
                break

    def set_mode_sync(self, mode: str):
        if not self.available or mode not in ("high", "low") or self.mode == mode:
            return
        try:
            res = subprocess.run(
                [self.sudo_path, "-n", self.helper_path, mode],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            if res.returncode == 0:
                self.mode = mode
                log(f"hardware power mode -> {mode} (sync)")
        except Exception:
            pass


class ServerState:
    def __init__(self, display_name: str):
        self.display_name = display_name
        self.cursor_scr = x11_base.Screen()
        self.inj = x11_base.Inject()
        self.w = self.cursor_scr.w
        self.h = self.cursor_scr.h
        try:
            self.inj.move(self.w // 2, self.h // 2)
        except Exception:
            pass
        self.hw_h264_ok = VaapiH264Streamer.probe_available()
        self.mode = "h264" if self.hw_h264_ok else "jpeg"
        self.fps = max(10, min(60, DEFAULT_FPS))
        self.quality = DEFAULT_QUALITY if DEFAULT_QUALITY in ("ultra", "balanced", "fast") else "balanced"
        self.idle_sleep_s = DEFAULT_IDLE_SLEEP
        self.standby = False
        self.last_activity_t = time.monotonic()
        self._inactive_since = time.monotonic()
        self.wake_event = asyncio.Event()
        self.power = PowerController(POWER_HELPER)

        self.tile_streamer = DirtyTileStreamer(display_name)
        self.h264_streamer = None
        self.enc_lock = asyncio.Lock()

        self.video_clients = set()
        self.ctl_clients = set()
        self.clip_clients = set()
        self._writer_locks = {}
        self._latest_cursor_frame = None
        self.clipboard = ClipboardManager(display_name, os.environ.get("XAUTHORITY"))
        self.running = True

        self.stats = {
            "frames": 0,
            "bytes": 0,
            "kbps": 0.0,
            "cap_ms": 0.0,
            "drops": 0,
            "send_errors": 0,
            "w": self.w,
            "h": self.h,
            "fps": self.fps,
            "mode": self.mode,
            "quality": self.quality,
            "idle_sleep": self.idle_sleep_s,
            "standby": False,
            "power_ctrl": self.power.available,
            "power_mode": self.power.mode,
            "hw_h264": self.hw_h264_ok,
            "turbojpeg": self.tile_streamer.tj.available,
            "shm": self.tile_streamer.grabber.shm_ok,
            "clipboard": self.clipboard.available,
            "clients": 0,
        }
        self._rate_bytes = 0
        self._rate_t = time.monotonic()

    def active_video_clients(self):
        return [c for c in self.video_clients if not c.closed and not c.paused]

    def ensure_h264(self):
        if not self.hw_h264_ok:
            return None
        if self.h264_streamer is None:
            self.h264_streamer = VaapiH264Streamer(self.display_name, self.fps, self.quality)
        return self.h264_streamer

    def force_stop_h264(self):
        if self.h264_streamer is not None:
            self.h264_streamer.close()
            self.h264_streamer = None

    def stop_h264_if_unused(self):
        if self.h264_streamer is not None and (
            self.mode != "h264" or self.standby or not self.active_video_clients()
        ):
            self.force_stop_h264()

    def record_frame(self, nbytes: int, cap_ms: float = 0.0):
        self.stats["frames"] += 1
        self.stats["bytes"] = nbytes
        if cap_ms > 0:
            self.stats["cap_ms"] = round(cap_ms, 2)
        self._rate_bytes += nbytes
        now = time.monotonic()
        dt = now - self._rate_t
        if dt >= 1.0:
            self.stats["kbps"] = round((self._rate_bytes * 8.0) / (dt * 1000.0), 1)
            self._rate_bytes = 0
            self._rate_t = now

    def info_dict(self):
        return {
            "type": "info",
            "w": self.w,
            "h": self.h,
            "fps": self.fps,
            "mode": self.mode,
            "quality": self.quality,
            "idle_sleep": self.idle_sleep_s,
            "standby": self.standby,
            "power_ctrl": self.power.available,
            "power_mode": self.power.mode,
            "hw_h264": self.hw_h264_ok,
            "turbojpeg": self.tile_streamer.tj.available,
            "shm": self.tile_streamer.grabber.shm_ok,
            "clipboard": self.clipboard.available,
        }

    def stats_snapshot(self):
        self.stats["standby"] = self.standby
        self.stats["idle_sleep"] = self.idle_sleep_s
        self.stats["power_ctrl"] = self.power.available
        self.stats["power_mode"] = self.power.mode
        self.stats["clients"] = len(self.video_clients)
        self.stats["active_clients"] = len(self.active_video_clients())
        return self.stats

    def touch_activity(self, wake: bool = True, reason: str = "input"):
        self.last_activity_t = time.monotonic()
        if wake and self.standby:
            self.exit_standby(reason=reason)

    def enter_standby(self):
        if self.standby:
            return
        self.standby = True
        self.stats["standby"] = True
        self.stats["kbps"] = 0.0
        self._rate_bytes = 0
        self._rate_t = time.monotonic()
        self.force_stop_h264()
        self.power.request("low")
        log(f"entering idle standby (no input for {self.idle_sleep_s}s)")
        msg = encode_ws_frame(
            OP_TEXT,
            json.dumps({
                "type": "standby",
                "active": True,
                "idle_sleep": self.idle_sleep_s,
            }).encode("utf-8"),
        )
        for vc in list(self.video_clients):
            vc.enqueue_ctrl(msg)
        self.wake_event.set()

    def exit_standby(self, reason: str = "input"):
        if not self.standby:
            return
        self.standby = False
        self.stats["standby"] = False
        self.last_activity_t = time.monotonic()
        self._inactive_since = None
        for vc in list(self.video_clients):
            vc.needs_keyframe = True
            vc.needs_full_tile = True
            vc.acked_seq = vc.sent_seq
            vc.ack_event.set()
        if self.active_video_clients():
            self.power.request("high")
        log(f"waking from standby ({reason})")
        msg = encode_ws_frame(
            OP_TEXT,
            json.dumps({
                "type": "standby",
                "active": False,
                "idle_sleep": self.idle_sleep_s,
            }).encode("utf-8"),
        )
        for vc in list(self.video_clients):
            vc.enqueue_ctrl(msg)
        self.wake_event.set()

    async def send_ws_parts_locked(
        self,
        writer: asyncio.StreamWriter,
        parts: tuple[bytes, ...],
        timeout: float = 2.5,
        drop_if_buffered: int = 0,
    ) -> str:
        """Write WS frame parts atomically. Returns 'ok', 'dropped', or 'error'."""
        lock = self._writer_locks.get(writer)
        if lock is None:
            lock = asyncio.Lock()
            self._writer_locks[writer] = lock
        async with lock:
            try:
                if writer.is_closing():
                    return "error"
                if drop_if_buffered > 0:
                    transport = writer.transport
                    if transport is not None and transport.get_write_buffer_size() > drop_if_buffered:
                        return "dropped"
                writer.writelines(parts)
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                return "ok"
            except Exception:
                try:
                    writer.close()
                except Exception:
                    pass
                return "error"

    async def send_ws_frame_locked(self, writer: asyncio.StreamWriter, frame: bytes, timeout: float = 2.5) -> bool:
        return (await self.send_ws_parts_locked(writer, (frame,), timeout=timeout)) == "ok"

    async def broadcast_clipboard(self, kind: str, data, exclude_writer=None):
        if kind == "text":
            frame = encode_ws_frame(OP_TEXT, json.dumps({"type": "clip_text", "text": data}).encode("utf-8"))
            targets = [(w, self.ctl_clients) for w in list(self.ctl_clients)] + [
                (w, self.clip_clients) for w in list(self.clip_clients)
            ]
        elif kind == "image":
            frame = encode_ws_frame(
                OP_TEXT,
                json.dumps({
                    "type": "clip_img",
                    "mime": "image/png",
                    "b64": base64.b64encode(data).decode("ascii"),
                }).encode("utf-8"),
            )
            targets = [(w, self.ctl_clients) for w in list(self.ctl_clients)]
        else:
            return

        for w, group in targets:
            if w is exclude_writer:
                continue
            ok = await self.send_ws_frame_locked(w, frame)
            if not ok:
                group.discard(w)
                self._writer_locks.pop(w, None)

    async def broadcast_info(self):
        msg = encode_ws_frame(OP_TEXT, json.dumps(self.info_dict()).encode("utf-8"))
        for vc in list(self.video_clients):
            vc.enqueue_ctrl(msg)
        self.wake_event.set()

    async def apply_config(self, mode=None, fps=None, quality=None, idle_sleep=None):
        async with self.enc_lock:
            video_changed = False
            if mode in ("h264", "jpeg"):
                if mode == "h264" and not self.hw_h264_ok:
                    mode = "jpeg"
                if mode != self.mode:
                    self.mode = mode
                    video_changed = True
            if fps is not None:
                nfps = max(10, min(60, int(fps)))
                if nfps != self.fps:
                    self.fps = nfps
                    video_changed = True
            if quality in ("ultra", "balanced", "fast") and quality != self.quality:
                self.quality = quality
                video_changed = True
            if idle_sleep is not None:
                try:
                    self.idle_sleep_s = max(0, min(7200, int(idle_sleep)))
                except (TypeError, ValueError):
                    pass

            self.stats["mode"] = self.mode
            self.stats["fps"] = self.fps
            self.stats["quality"] = self.quality
            self.stats["idle_sleep"] = self.idle_sleep_s

            if video_changed:
                if self.mode == "h264":
                    if self.h264_streamer is not None:
                        await asyncio.to_thread(self.h264_streamer.set_params, self.fps, self.quality)
                    for vc in list(self.video_clients):
                        vc.needs_keyframe = True
                else:
                    if self.h264_streamer is not None:
                        await asyncio.to_thread(self.h264_streamer.close)
                        self.h264_streamer = None
                    self.tile_streamer.reset()
                    for vc in list(self.video_clients):
                        vc.needs_full_tile = True

        await self.broadcast_info()


class VideoClient:
    def __init__(self, writer: asyncio.StreamWriter, paused: bool = False):
        self.writer = writer
        self.sent_seq = 0
        self.acked_seq = 0
        self.last_send_t = time.monotonic()
        self.needs_keyframe = True
        self.needs_full_tile = True
        self.paused = paused
        self.closed = False
        self.ack_event = asyncio.Event()
        self.ack_event.set()
        self.ctrl_queue = []

    @property
    def in_flight(self) -> int:
        return max(0, self.sent_seq - self.acked_seq)

    def on_ack(self, seq: int):
        if seq > self.acked_seq:
            self.acked_seq = seq
            self.ack_event.set()

    def enqueue_ctrl(self, raw_ws_frame: bytes):
        if not self.closed:
            self.ctrl_queue.append(raw_ws_frame)

    def close(self):
        self.closed = True
        self.ack_event.set()
        try:
            self.writer.close()
        except Exception:
            pass


async def _sleep_or_wake(state: ServerState, timeout: float):
    state.wake_event.clear()
    try:
        await asyncio.wait_for(state.wake_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass


async def video_broadcast_loop(state: ServerState):
    """Single producer loop driving either VA-API H.264 or MIT-SHM TurboJPEG strips."""
    last_tick = 0.0
    while state.running:
        try:
            # Always flush pending control/info/standby messages promptly
            for vc in list(state.video_clients):
                while vc.ctrl_queue and not vc.closed:
                    ok = await state.send_ws_frame_locked(vc.writer, vc.ctrl_queue.pop(0), timeout=2.5)
                    if not ok:
                        state.stats["send_errors"] += 1
                        vc.close()
                        state.video_clients.discard(vc)
                        state._writer_locks.pop(vc.writer, None)
                        state.stats["clients"] = len(state.video_clients)
                        break

            now_m = time.monotonic()
            active_clients = state.active_video_clients()

            # Auto-standby when no input arrives for idle_sleep_s seconds
            if (
                active_clients
                and not state.standby
                and state.idle_sleep_s > 0
                and (now_m - state.last_activity_t) >= state.idle_sleep_s
            ):
                state.enter_standby()
                continue

            # Standby or no visible (unpaused) video clients: release encoder & drop power
            if state.standby or not active_clients:
                if state._inactive_since is None:
                    state._inactive_since = now_m
                if state.standby or (now_m - state._inactive_since) >= PAUSE_GRACE_S:
                    state.stop_h264_if_unused()
                    state.power.request("low")
                    state.stats["kbps"] = 0.0
                    state._rate_bytes = 0
                    state._rate_t = now_m
                await _sleep_or_wake(state, 0.5)
                continue

            # Active streaming: ensure high-power hardware profile
            state._inactive_since = None
            state.power.request("high")

            # Prevent in_flight backpressure deadlock if an ACK was delayed/lost
            for vc in active_clients:
                if vc.in_flight >= 2 and (now_m - vc.last_send_t) > 0.8:
                    vc.acked_seq = vc.sent_seq
                    vc.needs_keyframe = True
                    vc.needs_full_tile = True
                    vc.ack_event.set()

            # Backpressure check: wait if all active clients already have >= 2 unacked frames
            ready_clients = [c for c in active_clients if c.in_flight < 2]
            if not ready_clients:
                evs = [c.ack_event for c in active_clients]
                if len(evs) == 1:
                    evs[0].clear()
                    try:
                        await asyncio.wait_for(evs[0].wait(), timeout=0.025)
                    except asyncio.TimeoutError:
                        pass
                elif evs:
                    for e in evs:
                        e.clear()
                    tasks = [asyncio.create_task(e.wait()) for e in evs]
                    _, pending = await asyncio.wait(
                        tasks,
                        timeout=0.025,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                else:
                    await asyncio.sleep(0.01)
                continue

            if state.mode == "h264" and state.hw_h264_ok:
                try:
                    h264 = state.ensure_h264()
                except Exception as exc:
                    log(f"ensure_h264 failed ({exc}), falling back to jpeg")
                    state.hw_h264_ok = False
                    state.mode = "jpeg"
                    state.stats["hw_h264"] = False
                    state.stats["mode"] = "jpeg"
                    await state.broadcast_info()
                    continue

                if any(c.needs_keyframe for c in active_clients):
                    await asyncio.to_thread(h264.request_keyframe)

                t0 = time.perf_counter()
                au, is_key = await asyncio.to_thread(h264.pull_au, 80)
                if not au:
                    await asyncio.sleep(0.002)
                    continue
                cap_ms = (time.perf_counter() - t0) * 1000.0
                state.record_frame(len(au), cap_ms)

                # In H.264 mode, every client on the active reference chain must receive
                # consecutive P-frames; if a slow client must skip a P-frame, mark it as
                # needing a fresh IDR keyframe so it never renders corruption.
                any_skipped = False
                send_now = time.monotonic()
                ws_hdr = encode_ws_header(OP_BIN, 6 + len(au))
                drop_lim = 0 if is_key else WRITE_BUF_DROP_THRESHOLD

                for vc in list(state.video_clients):
                    if vc.closed or vc.paused:
                        continue
                    if vc.needs_keyframe and not is_key:
                        continue
                    if vc.in_flight >= 3 and not is_key:
                        vc.needs_keyframe = True
                        any_skipped = True
                        state.stats["drops"] += 1
                        continue
                    next_seq = vc.sent_seq + 1
                    hdr = struct.pack("<BIB", 0x01, next_seq, 1 if is_key else 0)
                    res = await state.send_ws_parts_locked(
                        vc.writer, (ws_hdr, hdr, au), timeout=2.5, drop_if_buffered=drop_lim
                    )
                    if res == "ok":
                        vc.sent_seq = next_seq
                        vc.last_send_t = send_now
                        if is_key:
                            vc.needs_keyframe = False
                    elif res == "dropped":
                        vc.needs_keyframe = True
                        any_skipped = True
                        state.stats["drops"] += 1
                    else:
                        state.stats["send_errors"] += 1
                        vc.close()
                        state.video_clients.discard(vc)
                        state._writer_locks.pop(vc.writer, None)
                        state.stats["clients"] = len(state.video_clients)
                if any_skipped:
                    await asyncio.to_thread(h264.request_keyframe)

            else:
                interval = 1.0 / max(10, state.fps)
                now = time.perf_counter()
                wait_s = (last_tick + interval) - now
                if wait_s > 0.001:
                    await asyncio.sleep(wait_s)
                last_tick = time.perf_counter()

                force_full = any(c.needs_full_tile for c in ready_clients)
                body, cap_ms, is_full = await asyncio.to_thread(
                    state.tile_streamer.next_packet, force_full, state.quality
                )
                if not body:
                    await asyncio.sleep(0.004)
                    continue
                state.record_frame(len(body), cap_ms)

                send_now = time.monotonic()
                ws_hdr = encode_ws_header(OP_BIN, 5 + len(body))
                drop_lim = 0 if is_full else WRITE_BUF_DROP_THRESHOLD

                for vc in list(state.video_clients):
                    if vc.closed or vc.paused:
                        continue
                    if vc.needs_full_tile and not is_full:
                        continue
                    if vc.in_flight >= 2 and not is_full:
                        vc.needs_full_tile = True
                        state.stats["drops"] += 1
                        continue
                    next_seq = vc.sent_seq + 1
                    hdr = struct.pack("<BI", 0x02, next_seq)
                    res = await state.send_ws_parts_locked(
                        vc.writer, (ws_hdr, hdr, body), timeout=2.5, drop_if_buffered=drop_lim
                    )
                    if res == "ok":
                        vc.sent_seq = next_seq
                        vc.last_send_t = send_now
                        if is_full:
                            vc.needs_full_tile = False
                    elif res == "dropped":
                        vc.needs_full_tile = True
                        state.stats["drops"] += 1
                    else:
                        state.stats["send_errors"] += 1
                        vc.close()
                        state.video_clients.discard(vc)
                        state._writer_locks.pop(vc.writer, None)
                        state.stats["clients"] = len(state.video_clients)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"video_broadcast_loop error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(0.1)


async def _push_cursor_if_changed(state: ServerState, last_serial, last_msg):
    try:
        cur = await asyncio.to_thread(state.cursor_scr.cursor)
    except Exception:
        return last_serial, last_msg
    if not cur:
        return last_serial, last_msg
    png, w, h, hx, hy, _dx, _dy, serial = cur
    if serial != last_serial or last_msg is None:
        last_serial = serial
        payload = json.dumps({
            "type": "cursor_shape",
            "w": int(w),
            "h": int(h),
            "hx": max(0, min(int(w) - 1, int(hx))),
            "hy": max(0, min(int(h) - 1, int(hy))),
            "b64": base64.b64encode(png).decode("ascii"),
        }).encode("utf-8")
        last_msg = encode_ws_frame(OP_TEXT, payload)
        state._latest_cursor_frame = last_msg
        for writer in list(state.ctl_clients):
            if not await state.send_ws_frame_locked(writer, last_msg):
                state.ctl_clients.discard(writer)
                state._writer_locks.pop(writer, None)
    return last_serial, last_msg


async def cursor_shape_loop(state: ServerState):
    """Pushes XFixes cursor shape changes to /ws/ctl (event-driven when supported)."""
    last_serial = None
    last_msg = None
    use_events = getattr(state.cursor_scr, "cursor_events_ok", False)

    while state.running:
        if not state.ctl_clients or state.standby:
            await asyncio.sleep(0.2)
            continue

        if last_msg is None or not use_events:
            last_serial, last_msg = await _push_cursor_if_changed(state, last_serial, last_msg)

        if use_events:
            changed = await asyncio.to_thread(state.cursor_scr.wait_cursor_event, 0.5)
            if changed and state.ctl_clients and not state.standby:
                last_serial, last_msg = await _push_cursor_if_changed(state, last_serial, last_msg)
        else:
            await asyncio.sleep(0.05)


def _apply_binary_input(inj, data: bytes):
    if not data:
        return
    op = data[0]
    if op == 0x10 and len(data) >= 5:
        x, y = struct.unpack_from("<HH", data, 1)
        inj.move(x, y)
    elif op == 0x11 and len(data) >= 6:
        btn, x, y = struct.unpack_from("<BHH", data, 1)
        inj.move(x, y)
        inj.button(btn, True)
    elif op == 0x12 and len(data) >= 2:
        inj.button(data[1], False)
    elif op == 0x13 and len(data) >= 2:
        (delta,) = struct.unpack_from("<b", data, 1)
        inj.click(4 if delta > 0 else 5)


def _apply_json_input(inj, ev: dict):
    t = ev.get("t")
    if t == "kd":
        k = x11_base.MODS.get(ev.get("k"))
        if k:
            ks = inj.keysym(k)
            if ks:
                inj.mod(ks, True)
    elif t == "ku":
        k = x11_base.MODS.get(ev.get("k"))
        if k:
            ks = inj.keysym(k)
            if ks:
                inj.mod(ks, False)
    elif t == "key":
        k = ev.get("k", "")
        if k in x11_base.KEYMAP:
            k = x11_base.KEYMAP[k]
        ks = inj.keysym(k)
        if ks:
            inj.type_keysym(ks)
    elif t == "combo":
        inj.type_combo(ev.get("s", ""))
    elif t == "release":
        inj.release_all()


def _set_nodelay(writer: asyncio.StreamWriter):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 3)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 15000)
        except OSError:
            pass


def _format_exc_reason(exc: Exception) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "idle_timeout"
    if isinstance(exc, asyncio.IncompleteReadError):
        return "eof"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


async def handle_ws_video(
    state: ServerState,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    query: str,
    peer_ip: str = "",
):
    qs = parse_qs(query)
    req_mode = (qs.get("mode") or [None])[0]
    req_paused = (qs.get("paused") or ["0"])[0] in ("1", "true")
    if req_mode in ("h264", "jpeg") and req_mode != state.mode:
        await state.apply_config(mode=req_mode)

    vc = VideoClient(writer, paused=req_paused)
    state.video_clients.add(vc)
    state.stats["clients"] = len(state.video_clients)
    if not req_paused:
        state.touch_activity(wake=True, reason="video_connect")
    vc.enqueue_ctrl(encode_ws_frame(OP_TEXT, json.dumps(state.info_dict()).encode("utf-8")))
    state.wake_event.set()
    send_fn = lambda f: state.send_ws_frame_locked(writer, f)
    t_start = time.monotonic()
    reason = "loop_exit"
    log(f"ws/video connected peer={peer_ip} mode={state.mode} paused={req_paused} clients={len(state.video_clients)}")

    try:
        while state.running and not vc.closed:
            opcode, payload = await read_ws_message(reader, writer, send_fn=send_fn, idle_timeout=75.0)
            if opcode == OP_CLOSE:
                reason = "client_close"
                break
            if opcode == OP_BIN and len(payload) >= 5 and payload[0] == 0x81:
                (ack_seq,) = struct.unpack_from("<I", payload, 1)
                vc.on_ack(ack_seq)
            elif opcode == OP_TEXT:
                msg = json.loads(payload.decode("utf-8", "replace"))
                cmd = msg.get("cmd")
                if cmd == "ping":
                    pong = encode_ws_frame(OP_TEXT, b'{"type":"pong"}')
                    if not await state.send_ws_frame_locked(writer, pong):
                        reason = "pong_send_failed"
                        break
                elif cmd == "pli":
                    vc.needs_keyframe = True
                    vc.needs_full_tile = True
                    state.wake_event.set()
                elif cmd == "pause":
                    if not vc.paused:
                        vc.paused = True
                        state.wake_event.set()
                elif cmd == "resume":
                    vc.paused = False
                    vc.needs_keyframe = True
                    vc.needs_full_tile = True
                    vc.acked_seq = vc.sent_seq
                    vc.ack_event.set()
                    state.touch_activity(wake=True, reason="tab_resume")
                    state.wake_event.set()
                elif cmd == "wake":
                    vc.paused = False
                    vc.needs_keyframe = True
                    vc.needs_full_tile = True
                    state.touch_activity(wake=True, reason="client_wake")
                elif cmd == "config":
                    state.touch_activity(wake=True, reason="config")
                    await state.apply_config(
                        mode=msg.get("mode"),
                        fps=msg.get("fps"),
                        quality=msg.get("quality"),
                        idle_sleep=msg.get("idle_sleep"),
                    )
        if vc.closed and reason == "loop_exit":
            reason = "send_closed"
        elif not state.running and reason == "loop_exit":
            reason = "server_stop"
    except Exception as exc:
        reason = _format_exc_reason(exc)
    finally:
        vc.close()
        state.video_clients.discard(vc)
        state._writer_locks.pop(writer, None)
        state.stats["clients"] = len(state.video_clients)
        state.wake_event.set()
        log(f"ws/video closed peer={peer_ip} reason={reason} dur={time.monotonic() - t_start:.1f}s clients={len(state.video_clients)}")


async def _handle_ctl_clipboard(state: ServerState, ev: dict, writer: asyncio.StreamWriter) -> bool:
    t = ev.get("t")
    if t == "clip_set":
        text = ev.get("text", "")
        if not isinstance(text, str):
            text = str(text)
        ok = await asyncio.to_thread(state.clipboard.write_text, text)
        if ok and text:
            await state.broadcast_clipboard("text", text, exclude_writer=writer)
        ack = encode_ws_frame(OP_TEXT, json.dumps({"type": "clip_ack", "ok": ok}).encode("utf-8"))
        await state.send_ws_frame_locked(writer, ack)
        return True

    if t == "clip_set_img":
        ok = False
        b64 = ev.get("b64", "")
        if isinstance(b64, str) and b64:
            try:
                png_bytes = base64.b64decode(b64, validate=True)
                ok = await asyncio.to_thread(state.clipboard.write_png, png_bytes)
            except Exception:
                ok = False
        ack = encode_ws_frame(OP_TEXT, json.dumps({"type": "clip_ack", "ok": ok}).encode("utf-8"))
        await state.send_ws_frame_locked(writer, ack)
        return True

    if t == "clip_paste":
        if ev.get("text"):
            text = ev["text"]
            if not isinstance(text, str):
                text = str(text)
            await asyncio.to_thread(state.clipboard.write_text, text)
        elif ev.get("b64"):
            try:
                png_bytes = base64.b64decode(ev["b64"], validate=True)
                await asyncio.to_thread(state.clipboard.write_png, png_bytes)
            except Exception:
                pass

        combo = ev.get("combo", "ctrl+v")
        if combo not in ("ctrl+v", "ctrl+shift+v"):
            combo = "ctrl+v"
        ctrl_ks = state.inj.keysym("Control_L")
        shift_ks = state.inj.keysym("Shift_L")
        need_shift = (combo == "ctrl+shift+v")
        if ctrl_ks in state.inj.held and (shift_ks in state.inj.held) == need_shift:
            v_ks = state.inj.keysym("v")
            if v_ks:
                state.inj.type_keysym(v_ks)
        else:
            state.inj.release_all()
            state.inj.type_combo(combo)
        return True

    if t == "clip_get":
        txt = await asyncio.to_thread(state.clipboard.read_text)
        if txt is not None:
            msg = encode_ws_frame(OP_TEXT, json.dumps({"type": "clip_text", "text": txt}).encode("utf-8"))
            await state.send_ws_frame_locked(writer, msg)
        return True

    if t == "ime_text":
        text = ev.get("text", "")
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return True
        saved_held = list(state.inj.held)
        if all(0x20 <= ord(ch) <= 0x7E for ch in text):
            if saved_held:
                state.inj.release_all()
            try:
                for ch in text:
                    ks = state.inj.keysym(ch)
                    if ks:
                        state.inj.type_keysym(ks)
            finally:
                for ks in saved_held:
                    state.inj.mod(ks, True)
            return True

        if state.clipboard.available:
            ok = await asyncio.to_thread(state.clipboard.write_ephemeral_text, text)
            if ok:
                is_term = await asyncio.to_thread(state.clipboard.is_focused_terminal)
                combo = "ctrl+shift+v" if is_term else "ctrl+v"
                if saved_held:
                    state.inj.release_all()
                try:
                    state.inj.type_combo(combo)
                finally:
                    for ks in saved_held:
                        state.inj.mod(ks, True)
                state.clipboard.schedule_restore(0.35)
                await asyncio.sleep(0.035)
        return True

    return False


async def handle_ws_ctl(
    state: ServerState,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    peer_ip: str = "",
):
    state.ctl_clients.add(writer)
    send_fn = lambda f: state.send_ws_frame_locked(writer, f)
    latest_cur = getattr(state, "_latest_cursor_frame", None)
    if latest_cur:
        await state.send_ws_frame_locked(writer, latest_cur)
    t_start = time.monotonic()
    reason = "loop_exit"
    try:
        while state.running:
            opcode, payload = await read_ws_message(reader, writer, send_fn=send_fn, idle_timeout=75.0)
            if opcode == OP_CLOSE:
                reason = "client_close"
                break
            if opcode == OP_BIN:
                state.touch_activity(wake=True, reason="pointer")
                _apply_binary_input(state.inj, payload)
            elif opcode == OP_TEXT:
                ev = json.loads(payload.decode("utf-8", "replace"))
                ev_t = ev.get("t")
                if ev_t == "ping":
                    if not await state.send_ws_frame_locked(writer, encode_ws_frame(OP_TEXT, b'{"type":"pong"}')):
                        reason = "pong_send_failed"
                        break
                    continue
                if ev_t != "release":
                    state.touch_activity(wake=True, reason=f"ctl:{ev_t}")
                if not await _handle_ctl_clipboard(state, ev, writer):
                    if (
                        ev_t == "key"
                        and str(ev.get("k", "")).lower() in ("c", "x")
                        and state.inj.keysym("Control_L") in state.inj.held
                    ):
                        state.clipboard.cancel_pending_restore()
                    _apply_json_input(state.inj, ev)
        if not state.running and reason == "loop_exit":
            reason = "server_stop"
    except Exception as exc:
        reason = _format_exc_reason(exc)
    finally:
        state.ctl_clients.discard(writer)
        state._writer_locks.pop(writer, None)
        try:
            state.inj.release_all()
        except Exception:
            pass
        log(f"ws/ctl closed peer={peer_ip} reason={reason} dur={time.monotonic() - t_start:.1f}s")


async def handle_ws_clip(
    state: ServerState,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    peer_ip: str = "",
):
    state.clip_clients.add(writer)
    send_fn = lambda f: state.send_ws_frame_locked(writer, f)
    t_start = time.monotonic()
    reason = "loop_exit"
    try:
        while state.running:
            opcode, payload = await read_ws_message(reader, writer, send_fn=send_fn, idle_timeout=75.0)
            if opcode == OP_CLOSE:
                reason = "client_close"
                break
            if opcode == OP_TEXT:
                ev = json.loads(payload.decode("utf-8", "replace"))
                if ev.get("t") == "ping":
                    if not await state.send_ws_frame_locked(writer, encode_ws_frame(OP_TEXT, b'{"type":"pong"}')):
                        reason = "pong_send_failed"
                        break
                    continue
                if ev.get("t") == "clip_set":
                    text = ev.get("text", "")
                    if not isinstance(text, str):
                        text = str(text)
                    ok = await asyncio.to_thread(state.clipboard.write_text, text)
                    if ok and text:
                        await state.broadcast_clipboard("text", text, exclude_writer=writer)
        if not state.running and reason == "loop_exit":
            reason = "server_stop"
    except Exception as exc:
        reason = _format_exc_reason(exc)
    finally:
        state.clip_clients.discard(writer)
        state._writer_locks.pop(writer, None)
        log(f"ws/clip closed peer={peer_ip} reason={reason} dur={time.monotonic() - t_start:.1f}s")


async def send_http(writer: asyncio.StreamWriter, status: str, ctype: str, body: bytes, extra_headers=()):
    hdrs = [
        f"HTTP/1.1 {status}",
        f"Content-Type: {ctype}",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    hdrs.extend(extra_headers)
    writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii") + body)
    await asyncio.wait_for(writer.drain(), timeout=5.0)


async def handle_client(state: ServerState, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    _set_nodelay(writer)
    peer = writer.get_extra_info("peername")
    peer_ip = peer[0] if peer else ""
    try:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            return

        lines = raw_hdr.decode("latin1", "replace").split("\r\n")
        parts = lines[0].split()
        if len(parts) < 2:
            return
        method, target = parts[0].upper(), parts[1]
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if not _check_auth(target, headers, peer_ip):
            await send_http(writer, "403 Forbidden", "text/plain; charset=utf-8", b"Forbidden: invalid or missing token")
            return

        parsed = urlparse(target)
        path = parsed.path

        # WebSocket upgrade
        if headers.get("upgrade", "").lower() == "websocket" and "sec-websocket-key" in headers:
            accept = make_accept_key(headers["sec-websocket-key"])
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            writer.write(resp)
            await asyncio.wait_for(writer.drain(), timeout=5.0)
            if path == "/ws/video":
                await handle_ws_video(state, reader, writer, parsed.query, peer_ip)
            elif path == "/ws/ctl":
                await handle_ws_ctl(state, reader, writer, peer_ip)
            elif path == "/ws/clip":
                await handle_ws_clip(state, reader, writer, peer_ip)
            return

        if method == "GET" and path in ("/", "/index.html"):
            with open(WEB_UI_PATH, "rb") as f:
                html = f.read()
            extra = []
            if TOKEN:
                extra.append(f"Set-Cookie: screen_tok={TOKEN}; HttpOnly; SameSite=Strict; Path=/")
            await send_http(writer, "200 OK", "text/html; charset=utf-8", html, extra)
        elif method == "GET" and path == "/health":
            await send_http(writer, "200 OK", "text/plain", b"ok")
        elif method == "GET" and path == "/stats":
            body = json.dumps(state.stats_snapshot()).encode("utf-8")
            await send_http(writer, "200 OK", "application/json", body)
        else:
            await send_http(writer, "404 Not Found", "text/plain", b"not found")
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def amain():
    name, xauth = x11_base.pick_display()
    if not name:
        log("no X display found; need an active X11 session")
        raise SystemExit(1)
    log(f"display={name} xauthority={xauth or '(none)'}")
    state = ServerState(name)
    # Start in low-power hardware profile until an active video client connects
    state.power.request("low")

    srv = await asyncio.start_server(
        lambda r, w: handle_client(state, r, w), host=BIND, port=PORT
    )
    log(
        f"ssh-screen v3 on {BIND}:{PORT} display={name} {state.w}x{state.h} "
        f"mode={state.mode} fps={state.fps} quality={state.quality} "
        f"idle_sleep={state.idle_sleep_s}s power_ctrl={state.power.available} "
        f"hw_h264={state.hw_h264_ok} turbojpeg={state.tile_streamer.tj.available} "
        f"shm={state.tile_streamer.grabber.shm_ok} clipboard={state.clipboard.available} "
        f"cursor_events={state.cursor_scr.cursor_events_ok} auth={'on' if TOKEN else 'off'}"
    )

    loop = asyncio.get_running_loop()
    stop_ev = asyncio.Event()

    def _on_sig():
        state.running = False
        state.wake_event.set()
        stop_ev.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_sig)
        except NotImplementedError:
            pass

    def _on_x11_clip(kind, data):
        if state.running and (state.ctl_clients or state.clip_clients):
            asyncio.create_task(state.broadcast_clipboard(kind, data))

    state.clipboard.start(loop, _on_x11_clip)
    t_vid = asyncio.create_task(video_broadcast_loop(state))
    t_cur = asyncio.create_task(cursor_shape_loop(state))

    await stop_ev.wait()
    srv.close()
    # Close all active WebSocket writers first so Python 3.12+ wait_closed() won't hang
    for vc in list(state.video_clients):
        vc.close()
    for w in list(state.ctl_clients) + list(state.clip_clients):
        try:
            w.close()
        except Exception:
            pass
    try:
        await asyncio.wait_for(srv.wait_closed(), timeout=2.0)
    except asyncio.TimeoutError:
        pass
    t_vid.cancel()
    t_cur.cancel()
    await asyncio.gather(t_vid, t_cur, return_exceptions=True)
    state.clipboard.stop()
    state.force_stop_h264()
    state.tile_streamer.close()
    state.cursor_scr.close()
    state.inj.close()
    state.power.set_mode_sync("low")
    log("stopped")


if __name__ == "__main__":
    asyncio.run(amain())
