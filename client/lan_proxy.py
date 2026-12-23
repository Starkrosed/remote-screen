#!/usr/bin/env python3
"""Direct physical-NIC TCP_NODELAY forwarder + native Windows clipboard sync.

Forwards 127.0.0.1:PORT -> TARGET_IP:PORT so WebCodecs VideoDecoder runs in a
SecureContext while bypassing TUN/SSH overhead, and syncs Windows clipboard <->
Linux X11 clipboard over /ws/clip without browser permission prompts.
"""

import asyncio
import base64
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
from urllib.parse import quote

MAX_CLIP_BYTES = 2 * 1024 * 1024
EXCLUDED_PREFIXES = ("127.", "169.254.", "198.18.", "198.19.")
VIRTUAL_ADAPTER_KEYWORDS = (
    "vmware",
    "virtualbox",
    "vbox",
    "hyper-v",
    "vethernet",
    "wsl",
    "docker",
    "wintun",
    "wireguard",
    "tailscale",
    "zerotier",
    "tap-windows",
    "openvpn",
    "clash",
    "mihomo",
    "sing-box",
    "tunnel",
    "bluetooth",
    "npcap",
    "loopback",
    "hamachi",
    "radmin",
)


def _parse_extra_virtual_nets():
    nets = []
    raw = os.environ.get("SSH_SCREEN_VIRTUAL_NETS", "")
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            pass
    return tuple(nets)


VIRTUAL_NETS = _parse_extra_virtual_nets()

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT = 0x0
OP_TEXT = 0x1
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def log(msg: str):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def canonical_text(s: str) -> str:
    return s.replace("\r\n", "\n")


def text_hash(s: str) -> str:
    return hashlib.sha256(canonical_text(s).encode("utf-8")).hexdigest()


# --- Native Win32 Clipboard Helpers (64-bit safe ctypes) ---------------------

if sys.platform == "win32":
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.GetClipboardSequenceNumber.argtypes = []
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE

    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalSize.restype = ctypes.c_size_t

    def win_get_clip_seq() -> int:
        return int(_user32.GetClipboardSequenceNumber())

    def _open_clipboard_retry() -> bool:
        for _ in range(5):
            if _user32.OpenClipboard(None):
                return True
            time.sleep(0.015)
        return False

    def win_read_text():
        if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        if not _open_clipboard_retry():
            return None
        try:
            handle = _user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            byte_len = _kernel32.GlobalSize(handle)
            if byte_len == 0 or byte_len > MAX_CLIP_BYTES * 2:
                return None
            ptr = _kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                txt = ctypes.wstring_at(ptr)
                if len(txt.encode("utf-8")) > MAX_CLIP_BYTES:
                    return None
                return txt
            finally:
                _kernel32.GlobalUnlock(handle)
        finally:
            _user32.CloseClipboard()

    def win_write_text(text: str) -> bool:
        if text is None:
            return False
        win_txt = canonical_text(text).replace("\n", "\r\n")
        if len(win_txt.encode("utf-8")) > MAX_CLIP_BYTES:
            return False
        raw = (win_txt + "\0").encode("utf-16-le")
        hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not hmem:
            return False
        ptr = _kernel32.GlobalLock(hmem)
        if not ptr:
            _kernel32.GlobalFree(hmem)
            return False
        ctypes.memmove(ptr, raw, len(raw))
        _kernel32.GlobalUnlock(hmem)

        if not _open_clipboard_retry():
            _kernel32.GlobalFree(hmem)
            return False
        try:
            _user32.EmptyClipboard()
            if not _user32.SetClipboardData(CF_UNICODETEXT, hmem):
                _kernel32.GlobalFree(hmem)
                return False
            # System owns hmem once SetClipboardData succeeds; never GlobalFree it.
            return True
        finally:
            _user32.CloseClipboard()
else:
    def win_get_clip_seq() -> int:
        return 0

    def win_read_text():
        return None

    def win_write_text(text: str) -> bool:
        return False


# --- Physical-NIC Forwarding Helpers -----------------------------------------

def _win_virtual_ips() -> set:
    """Detect local IPv4 addresses belonging to virtual/VPN adapters on Windows.

    Keeps Microsoft Wi-Fi Direct Virtual Adapter (used by Windows Mobile Hotspot)
    eligible while excluding VMware/VirtualBox/Hyper-V/WSL/VPN/Bluetooth NICs.
    """
    if sys.platform != "win32":
        return set()
    virt = set()
    try:
        kwargs = {
            "stderr": subprocess.DEVNULL,
            "timeout": 2.0,
            "text": True,
            "errors": "ignore",
        }
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        out = subprocess.check_output(["ipconfig", "/all"], **kwargs)
    except Exception:
        return virt
    sec_name = ""
    sec_desc = ""
    for line in out.splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            sec_name = line.strip()
            sec_desc = ""
            continue
        low = line.lower()
        if "description" in low or "描述" in line:
            sec_desc = line.split(":", 1)[-1].strip()
        elif "ipv4" in low:
            m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
            if m:
                combined = f"{sec_name} {sec_desc}".lower()
                if any(k in combined for k in VIRTUAL_ADAPTER_KEYWORDS):
                    virt.add(m.group(1))
    return virt


def pick_physical_bind_ip(target_ip_str: str):
    try:
        target = ipaddress.ip_address(target_ip_str)
    except ValueError:
        return None
    is_link_local = target.is_link_local
    prefix_len = 16 if is_link_local else 24
    target_net = ipaddress.ip_network(f"{target}/{prefix_len}", strict=False)
    addrs = []
    for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        ip_s = info[4][0]
        if ip_s not in addrs:
            addrs.append(ip_s)
    virt_ips = _win_virtual_ips()
    candidates = [
        ip_s for ip_s in addrs
        if not ip_s.startswith("127.")
        and ip_s not in virt_ips
        and (is_link_local or not ip_s.startswith(EXCLUDED_PREFIXES))
        and all(ipaddress.ip_address(ip_s) not in net for net in VIRTUAL_NETS)
    ]
    for ip_s in candidates:
        if ipaddress.ip_network(f"{ip_s}/{prefix_len}", strict=False) == target_net:
            return ip_s
    return None if is_link_local else (candidates[0] if candidates else None)


def configure_sock(sock: socket.socket):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except (OSError, AttributeError):
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
    except (OSError, AttributeError):
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(sock, "ioctl"):
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 2000))
    except (OSError, AttributeError):
        pass


async def _try_connect_once(remote_host: str, remote_port: int, bind_ip):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    configure_sock(sock)
    if bind_ip:
        try:
            sock.bind((bind_ip, 0))
        except OSError:
            pass
    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(loop.sock_connect(sock, (remote_host, remote_port)), timeout=4.0)
        return await asyncio.open_connection(sock=sock)
    except Exception:
        sock.close()
        raise


async def _connect_direct(remote_host: str, remote_port: int, bind_state: dict):
    bind_ip = bind_state.get("ip")
    try:
        return await _try_connect_once(remote_host, remote_port, bind_ip)
    except Exception:
        # Refresh physical NIC bind IP (e.g. after Wi-Fi reconnect/IP change), persist it, then fallback unbound
        fresh_ip = pick_physical_bind_ip(remote_host)
        if fresh_ip and fresh_ip != bind_ip:
            try:
                conn = await _try_connect_once(remote_host, remote_port, fresh_ip)
                bind_state["ip"] = fresh_ip
                log(f"physical NIC bind IP updated -> {fresh_ip}")
                return conn
            except Exception:
                pass
        if bind_ip:
            conn = await _try_connect_once(remote_host, remote_port, None)
            bind_state["ip"] = None
            log("physical NIC bind failed; switched to OS default route")
            return conn
        raise


async def pipe_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, err_out: list):
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err_out.append(f"{type(exc).__name__}: {exc}")


async def handle_conn(local_r, local_w, remote_host: str, remote_port: int, bind_state: dict):
    local_sock = local_w.get_extra_info("socket")
    if local_sock:
        configure_sock(local_sock)
    t_start = time.monotonic()
    try:
        rem_r, rem_w = await _connect_direct(remote_host, remote_port, bind_state)
    except Exception as exc:
        log(f"direct connect to {remote_host}:{remote_port} failed: {type(exc).__name__}: {exc}")
        try:
            local_w.close()
        except Exception:
            pass
        return
    err_up = []
    err_dn = []
    t1 = asyncio.create_task(pipe_stream(local_r, rem_w, err_up))
    t2 = asyncio.create_task(pipe_stream(rem_r, local_w, err_dn))
    try:
        done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        dur = time.monotonic() - t_start
        if dur >= 5.0 and (err_up or err_dn):
            side = "local->remote" if t1 in done else "remote->local"
            detail = (err_up or err_dn)[0]
            log(f"tunnel closed ({side}) after {dur:.1f}s: {detail}")
    finally:
        for w in (local_w, rem_w):
            try:
                w.close()
            except Exception:
                pass


# --- Minimal RFC 6455 Client WebSocket for /ws/clip --------------------------

def _encode_masked_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    b0 = 0x80 | (opcode & 0x0F)
    mask = os.urandom(4)
    if n < 126:
        hdr = bytes((b0, 0x80 | n))
    elif n < 65536:
        hdr = struct.pack("!BBH", b0, 0x80 | 126, n)
    else:
        hdr = struct.pack("!BBQ", b0, 0x80 | 127, n)
    if n == 0:
        return hdr + mask
    if n <= 64:
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    else:
        rep = (mask * ((n // 4) + 1))[:n]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")
    return hdr + mask + masked


async def ws_send_masked_text(writer: asyncio.StreamWriter, text: str):
    writer.write(_encode_masked_frame(OP_TEXT, text.encode("utf-8")))
    await writer.drain()


async def ws_read_server_msg(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    fragments = []
    msg_opcode = None
    while True:
        hdr = await reader.readexactly(2)
        b0, b1 = hdr[0], hdr[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await reader.readexactly(8))[0]
        if length > 8 * 1024 * 1024:
            raise ValueError("WS frame too large")
        mask_key = await reader.readexactly(4) if masked else None
        raw = await reader.readexactly(length) if length else b""
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(raw)) if masked else raw

        if opcode == OP_PING:
            writer.write(_encode_masked_frame(OP_PONG, payload))
            await writer.drain()
            continue
        if opcode == OP_PONG:
            continue
        if opcode == OP_CLOSE:
            return OP_CLOSE, b""

        if opcode != OP_CONT:
            msg_opcode = opcode
            fragments = [payload]
        else:
            fragments.append(payload)
        if fin:
            return msg_opcode, b"".join(fragments)


async def ws_connect_direct(remote_host: str, remote_port: int, bind_state: dict, path: str):
    reader, writer = await _connect_direct(remote_host, remote_port, bind_state)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {remote_host}:{remote_port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    writer.write(req)
    await writer.drain()
    raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=4.0)
    hdr_txt = raw_hdr.decode("latin1", "replace")
    if "101 " not in hdr_txt.split("\r\n", 1)[0] or expected not in hdr_txt:
        writer.close()
        raise ConnectionError("WebSocket handshake rejected")
    return reader, writer


async def win_clipboard_sync_loop(remote_host: str, remote_port: int, bind_state: dict, token: str):
    path = f"/ws/clip?token={quote(token)}" if token else "/ws/clip"
    last_seq = win_get_clip_seq()
    init_txt = await asyncio.to_thread(win_read_text)
    last_hash = text_hash(init_txt) if init_txt else ""
    was_connected = False

    while True:
        writer = None
        try:
            reader, writer = await ws_connect_direct(remote_host, remote_port, bind_state, path)
            was_connected = True
            last_seq = win_get_clip_seq()
            wlock = asyncio.Lock()

            async def send_text_locked(s: str):
                async with wlock:
                    await ws_send_masked_text(writer, s)

            async def recv_loop():
                nonlocal last_seq, last_hash
                while True:
                    opcode, payload = await asyncio.wait_for(
                        ws_read_server_msg(reader, writer), timeout=30.0
                    )
                    if opcode == OP_CLOSE:
                        break
                    if opcode != OP_TEXT:
                        continue
                    msg = json.loads(payload.decode("utf-8", "replace"))
                    if msg.get("type") == "pong":
                        continue
                    if msg.get("type") == "clip_text":
                        txt = msg.get("text", "")
                        if txt:
                            h = text_hash(txt)
                            if h != last_hash:
                                last_hash = h
                                await asyncio.to_thread(win_write_text, txt)
                                last_seq = win_get_clip_seq()

            async def poll_loop():
                nonlocal last_seq, last_hash
                last_ping = time.monotonic()
                while True:
                    await asyncio.sleep(0.15)
                    now = time.monotonic()
                    if now - last_ping >= 10.0:
                        last_ping = now
                        await send_text_locked('{"t":"ping"}')
                    seq = win_get_clip_seq()
                    if seq != last_seq:
                        last_seq = seq
                        txt = await asyncio.to_thread(win_read_text)
                        if txt:
                            h = text_hash(txt)
                            if h != last_hash:
                                last_hash = h
                                await send_text_locked(
                                    json.dumps({"t": "clip_set", "text": canonical_text(txt)})
                                )

            t_recv = asyncio.create_task(recv_loop())
            t_poll = asyncio.create_task(poll_loop())
            done, pending = await asyncio.wait(
                [t_recv, t_poll], return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                exc = t.exception()
                if exc is not None:
                    raise exc
        except asyncio.CancelledError:
            if writer is not None:
                writer.close()
            raise
        except Exception as exc:
            if was_connected:
                log(f"win_clip disconnected ({type(exc).__name__}: {exc}), reconnecting...")
                was_connected = False
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
        await asyncio.sleep(1.5)


async def main():
    if len(sys.argv) < 4:
        print("Usage: lan_proxy.py <local_port> <remote_host> <remote_port> [token]", flush=True)
        sys.exit(2)
    local_port = int(sys.argv[1])
    remote_host = sys.argv[2]
    remote_port = int(sys.argv[3])
    token = sys.argv[4].strip() if len(sys.argv) >= 5 else ""

    target_ip = socket.gethostbyname(remote_host)
    bind_state = {"ip": pick_physical_bind_ip(target_ip)}

    srv = await asyncio.start_server(
        lambda r, w: handle_conn(r, w, target_ip, remote_port, bind_state),
        host="127.0.0.1",
        port=local_port,
    )
    clip_task = None
    if sys.platform == "win32":
        clip_task = asyncio.create_task(
            win_clipboard_sync_loop(target_ip, remote_port, bind_state, token)
        )
    log(
        f"lan_proxy listening 127.0.0.1:{local_port} -> {target_ip}:{remote_port} "
        f"(bind={bind_state['ip']}, win_clip={'on' if clip_task else 'off'})"
    )
    try:
        async with srv:
            await srv.serve_forever()
    finally:
        if clip_task is not None:
            clip_task.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
