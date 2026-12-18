#!/usr/bin/env python3
"""Minimal zero-dependency RFC 6455 asyncio WebSocket protocol helpers."""

import asyncio
import base64
import hashlib
import struct

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BIN = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def make_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_header(opcode: int, payload_len: int) -> bytes:
    b0 = 0x80 | (opcode & 0x0F)
    if payload_len < 126:
        return bytes((b0, payload_len))
    if payload_len < 65536:
        return struct.pack("!BBH", b0, 126, payload_len)
    return struct.pack("!BBQ", b0, 127, payload_len)


def encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    return encode_ws_header(opcode, len(payload)) + payload


def _unmask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    if n <= 64:
        m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
        masks = (m0, m1, m2, m3)
        return bytes(b ^ masks[i & 3] for i, b in enumerate(data))
    rep = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")


async def read_ws_message(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    send_fn=None,
    idle_timeout: float | None = None,
):
    """Read a complete WebSocket message (handling Ping/Pong and continuations)."""
    fragments = []
    msg_opcode = None

    async def _read_exact(n: int) -> bytes:
        if idle_timeout is not None:
            return await asyncio.wait_for(reader.readexactly(n), timeout=idle_timeout)
        return await reader.readexactly(n)

    while True:
        hdr = await _read_exact(2)
        b0, b1 = hdr[0], hdr[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F

        if length == 126:
            length = struct.unpack("!H", await _read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await _read_exact(8))[0]
        if length > 16 * 1024 * 1024:
            raise ValueError("WebSocket frame too large")

        mask_key = await _read_exact(4) if masked else None
        raw = await _read_exact(length) if length else b""
        payload = _unmask(raw, mask_key) if masked else raw

        if opcode == OP_PING:
            frame = encode_ws_frame(OP_PONG, payload)
            if send_fn is not None:
                await send_fn(frame)
            else:
                writer.write(frame)
                await writer.drain()
            continue
        if opcode == OP_PONG:
            continue
        if opcode == OP_CLOSE:
            frame = encode_ws_frame(OP_CLOSE, b"")
            try:
                if send_fn is not None:
                    await send_fn(frame)
                else:
                    writer.write(frame)
                    await writer.drain()
            except Exception:
                pass
            return OP_CLOSE, b""

        if opcode != OP_CONT:
            msg_opcode = opcode
            fragments = [payload]
        else:
            fragments.append(payload)

        if fin:
            return msg_opcode, b"".join(fragments)
