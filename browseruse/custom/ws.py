"""A small WebSocket client, because CDP speaks WebSocket and the harness has
no dependencies.

Only what Chrome's DevTools endpoint needs: one text-message channel, client
masking (required by RFC 6455), fragmentation handled both ways, and ping/pong
housekeeping. Binary messages are read but never produced.

The interesting part is that a WebSocket frame is length-prefixed, not
delimiter-based, so every read has to be exact. Everything else is bookkeeping.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
from typing import Any

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocketError(RuntimeError):
    """The socket closed, or said something that is not a WebSocket frame."""


class WebSocketTimeout(WebSocketError):
    """No complete message arrived within the caller's deadline."""


class WebSocket:
    """A connected client socket. Use `connect()`; do not build by hand."""

    def __init__(self, sock: socket.socket, buffered: bytes = b"") -> None:
        self._sock = sock
        self._buf = buffered
        self._closed = False

    # -- connection --------------------------------------------------------- #

    @classmethod
    def connect(cls, host: str, port: int, path: str,
                timeout: float = 10.0) -> "WebSocket":
        """Open a TCP connection and complete the HTTP upgrade handshake."""
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            )
            sock.sendall(request.encode("ascii"))
            head, remainder = _read_headers(sock)
            status = head.split("\r\n", 1)[0]
            if "101" not in status:
                raise WebSocketError(f"websocket upgrade refused: {status}")
            fields = {}
            for line in head.split("\r\n")[1:]:
                name, _, value = line.partition(":")
                fields[name.strip().lower()] = value.strip()
            expected = base64.b64encode(
                hashlib.sha1((key + _GUID).encode("ascii")).digest()
            ).decode("ascii")
            if fields.get("sec-websocket-accept") != expected:
                raise WebSocketError("websocket handshake had a bad accept key")
        except Exception:
            sock.close()
            raise
        sock.settimeout(None)
        return cls(sock, remainder)

    def close(self) -> None:
        """Send a close frame if we can, then hang up. Idempotent."""
        if self._closed:
            return
        self._closed = True
        try:
            self._send(OP_CLOSE, b"", fin=True)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "WebSocket":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- messages ----------------------------------------------------------- #

    def send_text(self, text: str) -> None:
        self._send(OP_TEXT, text.encode("utf-8"), fin=True)

    def send_json(self, payload: dict) -> None:
        self.send_text(json.dumps(payload))

    def recv_text(self, timeout: float | None = None) -> str:
        """Read one complete text message. Control frames are answered inline."""
        previous = self._sock.gettimeout()
        self._sock.settimeout(timeout)
        try:
            pieces: list[bytes] = []
            opcode: int | None = None
            while True:
                fin, frame_op, payload = self._read_frame()
                if frame_op == OP_PING:
                    self._send(OP_PONG, payload, fin=True)
                    continue
                if frame_op == OP_PONG:
                    continue
                if frame_op == OP_CLOSE:
                    self._closed = True
                    raise WebSocketError("websocket closed by the peer")
                if frame_op == OP_CONT:
                    if opcode is None:
                        raise WebSocketError("continuation frame with no message")
                else:
                    if opcode is not None:
                        raise WebSocketError("new message started before the last finished")
                    opcode = frame_op
                if opcode not in {OP_TEXT, OP_BINARY}:
                    raise WebSocketError(f"unexpected opcode {frame_op}")
                pieces.append(payload)
                if fin:
                    data = b"".join(pieces)
                    return data.decode("utf-8", "replace")
        except socket.timeout:
            raise WebSocketTimeout(f"no message within {timeout}s") from None
        except OSError as exc:
            raise WebSocketError(f"websocket failed: {exc}") from exc
        finally:
            try:
                self._sock.settimeout(previous)
            except OSError:
                pass

    # -- frames ------------------------------------------------------------- #

    def _send(self, opcode: int, payload: bytes, fin: bool) -> None:
        if self._closed and opcode != OP_CLOSE:
            raise WebSocketError("websocket is closed")
        header = bytearray()
        header.append((0x80 if fin else 0) | opcode)
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        # Masking is XOR with a four-byte key cycling over the payload. Doing
        # it on an int is much faster than a Python loop over every byte.
        masked = bytes(
            byte ^ mask[i & 3] for i, byte in enumerate(payload)
        )
        self._sock.sendall(bytes(header) + masked)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(byte ^ mask[i & 3] for i, byte in enumerate(payload))
        return fin, opcode, payload

    def _read_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                raise
            except OSError as exc:
                raise WebSocketError(f"websocket read failed: {exc}") from exc
            if not chunk:
                raise WebSocketError("websocket closed while reading")
            self._buf += chunk
        data, self._buf = self._buf[:count], self._buf[count:]
        return data


def _read_headers(sock: socket.socket) -> tuple[str, bytes]:
    """Read the HTTP response head, keeping any bytes that follow it."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise WebSocketError("connection closed during the websocket handshake")
        data += chunk
        if len(data) > 65536:
            raise WebSocketError("websocket handshake response was too large")
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest
