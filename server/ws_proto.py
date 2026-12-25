"""Minimal zero-dependency HTTP/1.1 + RFC 6455 WebSocket asyncio server helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HEADER_BYTES = 32 * 1024
MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024
MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024


class ProtocolError(Exception):
    """Raised on malformed HTTP or WebSocket framing."""


@dataclass
class HttpRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def is_websocket_upgrade(self) -> bool:
        return (
            self.method == "GET"
            and "websocket" in self.headers.get("upgrade", "").lower()
            and "upgrade" in self.headers.get("connection", "").lower()
            and bool(self.headers.get("sec-websocket-key"))
        )


def compute_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key.strip() + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


async def read_http_request(reader: asyncio.StreamReader) -> HttpRequest | None:
    raw_head = bytearray()
    while b"\r\n\r\n" not in raw_head:
        chunk = await reader.readuntil(b"\r\n") if False else await reader.read(4096)
        if not chunk:
            return None if not raw_head else (_ for _ in ()).throw(ProtocolError("truncated HTTP headers"))
        raw_head.extend(chunk)
        if len(raw_head) > MAX_HEADER_BYTES + MAX_HTTP_BODY_BYTES:
            raise ProtocolError("HTTP request too large")
        if b"\r\n\r\n" not in raw_head and len(raw_head) > MAX_HEADER_BYTES:
            raise ProtocolError("HTTP headers exceed maximum size")

    sep = raw_head.index(b"\r\n\r\n")
    head_bytes = bytes(raw_head[:sep])
    rest = bytearray(raw_head[sep + 4 :])

    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    if not lines or len(lines[0].split(" ")) < 2:
        raise ProtocolError("invalid HTTP request line")
    parts = lines[0].split(" ")
    method, path = parts[0].upper(), parts[1]

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise ProtocolError("malformed HTTP header")
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()

    content_length = 0
    if "content-length" in headers:
        try:
            content_length = int(headers["content-length"])
        except ValueError as exc:
            raise ProtocolError("invalid Content-Length") from exc
        if content_length < 0 or content_length > MAX_HTTP_BODY_BYTES:
            raise ProtocolError("Content-Length out of bounds")

    while len(rest) < content_length:
        more = await reader.read(min(65536, content_length - len(rest)))
        if not more:
            raise ProtocolError("truncated HTTP body")
        rest.extend(more)

    return HttpRequest(method=method, path=path, headers=headers, body=bytes(rest[:content_length]))


async def send_json_response(
    writer: asyncio.StreamWriter,
    status: int | HTTPStatus,
    payload: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> None:
    code = int(status)
    phrase = HTTPStatus(code).phrase
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
        "Connection": "close",
    }
    if extra_headers:
        headers.update(extra_headers)
    head = f"HTTP/1.1 {code} {phrase}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    writer.write(head.encode("iso-8859-1") + body)
    await writer.drain()


class WebSocketConnection:
    """Server-side RFC 6455 WebSocket connection over asyncio streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._write_lock = asyncio.Lock()
        self.closed = False

    @classmethod
    async def accept(cls, req: HttpRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> "WebSocketConnection":
        key = req.headers.get("sec-websocket-key", "")
        if not key:
            raise ProtocolError("missing Sec-WebSocket-Key")
        accept = compute_accept_key(key)
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        writer.write(resp.encode("iso-8859-1"))
        await writer.drain()
        return cls(reader, writer)

    async def recv_json(self) -> dict[str, Any] | None:
        raw = await self.recv_text()
        if raw is None:
            return None
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ProtocolError("invalid JSON in WebSocket text frame") from exc
        if not isinstance(parsed, dict):
            raise ProtocolError("expected JSON object in WebSocket message")
        return parsed

    async def recv_text(self) -> str | None:
        fragments = bytearray()
        expecting_continuation = False
        while True:
            fin, opcode, payload = await self._read_frame()
            if opcode == 0x8:  # Close
                self.closed = True
                await self._send_frame(0x8, b"")
                return None
            if opcode == 0x9:  # Ping
                await self._send_frame(0xA, payload[:125])
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x1:  # Text
                if expecting_continuation:
                    raise ProtocolError("unexpected new text frame during fragmentation")
                fragments.extend(payload)
                if len(fragments) > MAX_WS_MESSAGE_BYTES:
                    raise ProtocolError("WebSocket message exceeds size limit")
                if fin:
                    return fragments.decode("utf-8")
                expecting_continuation = True
            elif opcode == 0x0:  # Continuation
                if not expecting_continuation:
                    raise ProtocolError("unexpected continuation frame")
                fragments.extend(payload)
                if len(fragments) > MAX_WS_MESSAGE_BYTES:
                    raise ProtocolError("WebSocket message exceeds size limit")
                if fin:
                    return fragments.decode("utf-8")
            else:
                raise ProtocolError(f"unsupported WebSocket opcode {opcode}")

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        await self._send_frame(0x1, data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        body = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        try:
            await self._send_frame(0x8, body)
        except OSError:
            pass
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except OSError:
            pass

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        try:
            b1, b2 = await self.reader.readexactly(2)
        except asyncio.IncompleteReadError:
            self.closed = True
            return True, 0x8, b""
        fin = bool(b1 & 0x80)
        rsv = b1 & 0x70
        if rsv != 0:
            raise ProtocolError("nonzero RSV bits are not supported")
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        if not masked:
            raise ProtocolError("client WebSocket frames must be masked")
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await self.reader.readexactly(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", await self.reader.readexactly(8))
        if length > MAX_WS_MESSAGE_BYTES:
            raise ProtocolError("WebSocket frame exceeds size limit")
        mask_key = await self.reader.readexactly(4)
        masked_payload = await self.reader.readexactly(length) if length else b""
        if not masked_payload:
            return fin, opcode, b""
        unmasked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(masked_payload))
        return fin, opcode, unmasked

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        async with self._write_lock:
            self.writer.write(bytes(header) + payload)
            await self.writer.drain()
