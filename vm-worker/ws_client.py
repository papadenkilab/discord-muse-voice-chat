#!/usr/bin/env python3
"""Worker-side WebSocket client (stdlib only, RFC 6455 subset).

Direction: the VM worker connects *out* to the HA integration, the
same direction as the existing https API traffic::

    wss://<ha-host>/api/voice_bridge/ws

TLS comes from HA's https certificate (verified by default).  Auth is
a Bearer token in the handshake ``Authorization`` header, never
logged: either the admin long-lived token used for the REST API, or
-- when the worker holds no real HA token (Muse
dynamic_credentials surrogate) -- a short-lived single-use token
fetched per connection attempt from ``POST /api/voice_bridge/ws_token``
over the authenticated https path (``token_provider``).  ``ws://``
is accepted for local testing only and logged as a warning.  An
optional ``socket_factory(host, port)`` supplies the raw socket
(e.g. through the environment egress proxy, same as https); it may
return None to fall back to a direct connection.

Frames are JSON text (see custom_components/voice_bridge/ws_hub.py).
The client reconnects with backoff; while disconnected the worker
keeps using the https polling/posting path unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 1024 * 1024
_OP_CONT, _OP_TEXT, _OP_BINARY = 0x0, 0x1, 0x2
_OP_CLOSE, _OP_PING, _OP_PONG = 0x8, 0x9, 0xA


def derive_ws_url(ha_base_url: str) -> str:
    """https://host[:port] -> wss://host[:port]/api/voice_bridge/ws."""
    parsed = urllib.parse.urlparse(str(ha_base_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}/api/voice_bridge/ws"


def validate_ws_url(url: str) -> str:
    """Return an error string, or '' when usable."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        return "ws_url は ws:// または wss:// で始まるURLにしてください"
    if parsed.username or parsed.password:
        return "ws_url に認証情報を埋め込まないでください"
    return ""


class _ProtocolError(Exception):
    pass


class WsBridgeClient:
    def __init__(self, url: str, token: str = "", on_frame=None,
                 log=print, reconnect_initial: float = 1.0,
                 reconnect_max: float = 30.0,
                 ping_interval: float = 25.0,
                 token_provider=None, socket_factory=None) -> None:
        error = validate_ws_url(url)
        if error:
            raise ValueError(error)
        if not token and token_provider is None:
            raise ValueError("WS認証トークンが未設定です")
        self.url = url
        self._token = token
        self._token_provider = token_provider
        self._socket_factory = socket_factory
        self._on_frame = on_frame
        self._log = log
        self._reconnect_initial = reconnect_initial
        self._reconnect_max = reconnect_max
        self._ping_interval = ping_interval
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = threading.Event()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def start(self) -> None:
        if self._thread is not None:
            return
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme == "ws":
            self._log("ws: 警告: ws:// は平文です (ローカル確認用。"
                      "通常は wss:// を使ってください)")
        self._thread = threading.Thread(
            target=self._run, name="ws-bridge-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_socket()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def send(self, frame: dict) -> bool:
        if not self.connected:
            return False
        payload = json.dumps(frame, ensure_ascii=False).encode("utf-8")
        return self._send_frame(_OP_TEXT, payload)

    # -- connection loop -------------------------------------------------
    def _run(self) -> None:
        backoff = self._reconnect_initial
        while not self._stop.is_set():
            try:
                self._connect_once()
                backoff = self._reconnect_initial
            except Exception as e:  # noqa: BLE001 - reconnect below
                if not self._stop.is_set():
                    self._log(f"ws: 接続エラー ({type(e).__name__}: {e})。"
                              f"{backoff:.0f}秒後に再接続します "
                              "(その間はhttps経路で継続)")
            self._connected.clear()
            self._close_socket()
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2, self._reconnect_max)

    def _connect_once(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        token = self._token
        if self._token_provider is not None:
            token = str(self._token_provider() or "")
            if not token:
                raise _ProtocolError(
                    "ws_token をhttps経路で取得できませんでした")
        raw = None
        if self._socket_factory is not None:
            raw = self._socket_factory(host, port)
        if raw is None:
            raw = socket.create_connection((host, port), timeout=15)
        try:
            if parsed.scheme == "wss":
                context = ssl.create_default_context()
                sock = context.wrap_socket(raw, server_hostname=host)
            else:
                sock = raw
            self._sock = sock
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Authorization: Bearer {token}\r\n"
                "\r\n"
            )
            sock.sendall(request.encode("ascii"))
            response = self._read_http_head(sock)
            status_line = response.split("\r\n", 1)[0]
            if " 101 " not in status_line:
                raise _ProtocolError(
                    f"ハンドシェイク失敗: {status_line[:120]}")
            expected = base64.b64encode(hashlib.sha1(
                (key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            if expected not in response:
                raise _ProtocolError("Sec-WebSocket-Accept が一致しません")
            self._connected.set()
            self._log(f"ws: 統合へ接続しました ({parsed.scheme}://"
                      f"{parsed.netloc}{parsed.path})")
            self.send({"v": 1, "type": "hello", "client": "vm-worker"})
            self._message_loop(sock)
        finally:
            self._connected.clear()

    @staticmethod
    def _read_http_head(sock: socket.socket) -> str:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise _ProtocolError("ハンドシェイク応答が途中で切れました")
            data += chunk
            if len(data) > 64 * 1024:
                raise _ProtocolError("ハンドシェイク応答が大きすぎます")
        head, _sep, _rest = data.partition(b"\r\n\r\n")
        return head.decode("iso-8859-1", errors="replace")

    def _message_loop(self, sock: socket.socket) -> None:
        sock.settimeout(self._ping_interval)
        fragments: list[bytes] = []
        while not self._stop.is_set():
            try:
                fin, opcode, payload = self._read_frame(sock)
            except socket.timeout:
                if not self._send_frame(_OP_PING, b""):
                    raise _ProtocolError("ping送信に失敗しました")
                continue
            if opcode == _OP_CLOSE:
                return
            if opcode == _OP_PING:
                self._send_frame(_OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode in (_OP_TEXT, _OP_BINARY, _OP_CONT):
                fragments.append(payload)
                if sum(len(f) for f in fragments) > MAX_FRAME_BYTES:
                    raise _ProtocolError("フレームが大きすぎます")
                if not fin:
                    continue
                message = b"".join(fragments)
                fragments = []
                try:
                    frame = json.loads(message.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._log("ws: 不正なJSONフレームを捨てます")
                    continue
                if isinstance(frame, dict) and self._on_frame is not None:
                    self._on_frame(frame)

    def _read_exact(self, sock: socket.socket, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                raise _ProtocolError("接続が閉じられました")
            data += chunk
        return data

    def _read_frame(self, sock: socket.socket):
        head = self._read_exact(sock, 2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(sock, 8))[0]
        if length > MAX_FRAME_BYTES:
            raise _ProtocolError("フレームが大きすぎます")
        mask = self._read_exact(sock, 4) if masked else None
        payload = self._read_exact(sock, length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _send_frame(self, opcode: int, payload: bytes) -> bool:
        sock = self._sock
        if sock is None:
            return False
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            head = struct.pack("BB", 0x80 | opcode, 0x80 | length)
        elif length < 65536:
            head = struct.pack(">BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            head = struct.pack(">BBQ", 0x80 | opcode, 0x80 | 127, length)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            with self._send_lock:
                sock.sendall(head + mask + masked)
            return True
        except OSError:
            self._connected.clear()
            return False

    def _close_socket(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
