#!/usr/bin/env python3
"""Worker-side WebSocket bridge prototype (stdlib only, RFC 6455 subset).

The home-side ear/mouth (HA addon / relay) normally talks to this worker
over HTTP long-polling.  This module adds an optional, local-prototype
WebSocket path so events, transcript partials/finals and utterance audio
can be pushed to the worker and reply sentences pushed back, without any
third-party dependency.

Wire protocol: JSON text frames only.  Every frame carries ``v: 1`` and,
where applicable, ``id``, ``session_id`` and an optional ``generation``
(opaque client-supplied value echoed back on outbound frames).

Client -> worker:
  hello                 {type, token, client, session_id, generation?}
  ping / pong           {type, id?}
  ack                   {type, ack_id}
  joined/left/heard     {type, id, names, user_ids, payload}
  transcript_partial    {type, id, utterance_client_id, text, seconds,
                         name, user_id}
  transcript_final      {same as partial, plus stt_engine}
  utterance_audio_chunk {type, utterance_client_id, seq, data_b64, format}
  utterance_audio_final {type, id, utterance_client_id, seconds, name,
                         user_id, format, chunks}

Worker -> client:
  hello_ok              {type, session_id}
  error                 {type, error}
  pong / ack            {type, ack_id?}
  reply_sentence        {type, id (synthetic int), in_reply_to, text,
                         delivery: "text", sent_at}
  filler                {type, id, in_reply_to, text, delivery, sent_at}

Rules enforced here (transport layer only; semantics live in the worker):
  * first frame must be ``hello`` within the auth timeout, with a token
    compared in constant time; failure gets ``error`` then close.
    The token is never logged.
  * client frames must be masked (RFC 6455), text only, reassembled
    across fragmentation, max 16 MiB per frame and per message.
  * WS ping opcode -> pong opcode with the same payload; JSON
    ``{"type": "ping"}`` -> JSON ``{"type": "pong"}``.
  * every accepted data frame with an ``id`` is acked
    (``{"type": "ack", "ack_id": <id>}``) once the callback has taken it.
    Duplicate suppression is the callback's job; duplicates are still
    acked so the client can stop resending.

This is a prototype: plain ``ws://`` only (no TLS), intended for a
loopback / LAN / Tailscale path.  Do not expose it to the public
internet as-is.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import socket
import struct
import threading
import time
import uuid

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_HANDSHAKE_BYTES = 16 * 1024
DEFAULT_AUTH_TIMEOUT_SECONDS = 10.0

# Opcodes
_OP_CONTINUATION = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA

_INBOUND_TYPES = {
    "hello", "ping", "pong", "ack",
    "joined", "left", "heard",
    "transcript_partial", "transcript_final",
    "utterance_audio_chunk", "utterance_audio_final",
}
_OUTBOUND_TYPES = {"hello_ok", "error", "pong", "ack",
                   "reply_sentence", "filler"}
_KNOWN_TYPES = _INBOUND_TYPES | _OUTBOUND_TYPES

_MAX_ID_CHARS = 200
_MAX_TEXT_CHARS = 20000
_MAX_NAME_CHARS = 200
_MAX_LIST_ITEMS = 100


# ---------------------------------------------------------------------------
# Frame validation
# ---------------------------------------------------------------------------

def _is_number(value) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _check_id(frame: dict, key: str = "id", required: bool = True):
    value = frame.get(key)
    if value is None:
        return f"{key} is required" if required else None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return f"{key} must be a string or integer"
    if isinstance(value, str) and not (1 <= len(value) <= _MAX_ID_CHARS):
        return f"{key} must be 1..{_MAX_ID_CHARS} characters"
    return None


def _check_optional_str(frame: dict, key: str, max_chars: int):
    value = frame.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_chars:
        return f"{key} must be a string of at most {max_chars} characters"
    return None


def _check_str_list(frame: dict, key: str):
    value = frame.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > _MAX_LIST_ITEMS:
        return f"{key} must be a list of at most {_MAX_LIST_ITEMS} items"
    for item in value:
        if not isinstance(item, (str, int)) or isinstance(item, bool):
            return f"{key} items must be strings or integers"
        if isinstance(item, str) and len(item) > _MAX_NAME_CHARS:
            return f"{key} items must be at most {_MAX_NAME_CHARS} characters"
    return None


def _check_seconds(frame: dict):
    value = frame.get("seconds")
    if value is None:
        return None
    if not _is_number(value) or not (0 <= float(value) <= 3600):
        return "seconds must be a number in 0..3600"
    return None


def _first_error(*errors):
    for error in errors:
        if error:
            return error
    return None


def validate_frame(frame) -> str | None:
    """Return an error string if ``frame`` is not a valid protocol frame.

    Returns None when valid.  Error strings never echo frame contents
    (in particular never the hello token).
    """
    if not isinstance(frame, dict):
        return "frame must be a JSON object"
    version = frame.get("v", 1)
    if version != 1 or isinstance(version, bool):
        return "v must be 1"
    frame_type = frame.get("type")
    if not isinstance(frame_type, str) or frame_type not in _KNOWN_TYPES:
        return "type is missing or unknown"
    error = _first_error(
        _check_optional_str(frame, "session_id", _MAX_ID_CHARS),
        _check_id(frame, "generation", required=False),
    )
    if error:
        return error

    if frame_type == "hello":
        token = frame.get("token")
        if not isinstance(token, str) or not token:
            return "hello.token is required"
        return _first_error(
            _check_optional_str(frame, "client", _MAX_NAME_CHARS))
    if frame_type in ("ping", "pong"):
        return _check_id(frame, required=False)
    if frame_type == "ack":
        return _check_id(frame, "ack_id")
    if frame_type in ("joined", "left", "heard"):
        payload = frame.get("payload")
        if payload is not None and not isinstance(payload, dict):
            return "payload must be an object"
        return _first_error(
            _check_id(frame),
            _check_str_list(frame, "names"),
            _check_str_list(frame, "user_ids"),
        )
    if frame_type in ("transcript_partial", "transcript_final"):
        text = frame.get("text")
        if not isinstance(text, str) or len(text) > _MAX_TEXT_CHARS:
            return f"text must be a string of at most {_MAX_TEXT_CHARS} characters"
        return _first_error(
            _check_id(frame),
            _check_id(frame, "utterance_client_id"),
            _check_seconds(frame),
            _check_optional_str(frame, "name", _MAX_NAME_CHARS),
            _check_id(frame, "user_id", required=False),
            _check_optional_str(frame, "stt_engine", _MAX_NAME_CHARS),
        )
    if frame_type == "utterance_audio_chunk":
        seq = frame.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) \
                or not (0 <= seq <= 100000):
            return "seq must be an integer in 0..100000"
        data_b64 = frame.get("data_b64")
        if not isinstance(data_b64, str) or not data_b64:
            return "data_b64 is required"
        # Decoded size is bounded by the 16 MiB frame cap; a cheap
        # alphabet/length sanity check here, real decode in the worker.
        if len(data_b64) % 4 == 1:
            return "data_b64 has an invalid length"
        return _first_error(
            _check_id(frame, "utterance_client_id"),
            _check_optional_str(frame, "format", 32),
        )
    if frame_type == "utterance_audio_final":
        chunks = frame.get("chunks")
        if chunks is not None and (
                not isinstance(chunks, int) or isinstance(chunks, bool)
                or not (0 <= chunks <= 100000)):
            return "chunks must be an integer in 0..100000"
        return _first_error(
            _check_id(frame),
            _check_id(frame, "utterance_client_id"),
            _check_seconds(frame),
            _check_optional_str(frame, "name", _MAX_NAME_CHARS),
            _check_id(frame, "user_id", required=False),
            _check_optional_str(frame, "format", 32),
        )
    if frame_type == "hello_ok":
        return _check_optional_str(frame, "session_id", _MAX_ID_CHARS)
    if frame_type == "error":
        return _check_optional_str(frame, "error", 500)
    if frame_type in ("reply_sentence", "filler"):
        text = frame.get("text")
        if not isinstance(text, str) or not text \
                or len(text) > _MAX_TEXT_CHARS:
            return f"text must be a non-empty string of at most {_MAX_TEXT_CHARS} characters"
        return _first_error(
            _check_id(frame, required=False),
            _check_id(frame, "in_reply_to", required=False),
            _check_optional_str(frame, "delivery", 32),
            _check_optional_str(frame, "sent_at", 64),
        )
    return "type is missing or unknown"  # pragma: no cover - guarded above


# ---------------------------------------------------------------------------
# RFC 6455 framing helpers
# ---------------------------------------------------------------------------

class _ProtocolError(Exception):
    def __init__(self, message: str, close_code: int = 1002):
        super().__init__(message)
        self.close_code = close_code


def _encode_frame(opcode: int, payload: bytes) -> bytes:
    """Encode one unmasked server frame (FIN always set)."""
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", 0x80 | opcode, length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", 0x80 | opcode, 126, length)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 127, length)
    return header + payload


def _accept_key(client_key: str) -> str:
    digest = hashlib.sha1(
        (client_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


class _Client:
    __slots__ = ("sock", "addr", "send_lock", "authed", "session_id",
                 "client_name", "generation", "closed")

    def __init__(self, sock: socket.socket, addr):
        self.sock = sock
        self.addr = addr
        self.send_lock = threading.Lock()
        self.authed = False
        self.session_id = ""
        self.client_name = ""
        self.generation = None
        self.closed = False


class WsBridgeServer:
    """Threaded stdlib WebSocket server for the worker bridge prototype.

    ``on_frame(frame: dict)`` is called from the client's thread for each
    accepted inbound data frame (everything except hello/ping/pong/ack,
    which are handled internally).  It must be fast and thread-safe --
    enqueue and return; do the real work on the worker's main loop.

    ``log`` is a one-argument callable (defaults to print).  Frame
    contents and the token are never passed to it.
    """

    def __init__(self, host: str, port: int, token: str, on_frame,
                 log=None,
                 auth_timeout: float = DEFAULT_AUTH_TIMEOUT_SECONDS,
                 max_frame_bytes: int = MAX_FRAME_BYTES):
        if not token:
            raise ValueError("ws token must not be empty")
        self.host = host
        self.port = int(port)
        self._token = token
        self._on_frame = on_frame
        self._log = log if callable(log) else (lambda msg: print(msg, flush=True))
        self._auth_timeout = float(auth_timeout)
        self._max_frame_bytes = int(max_frame_bytes)
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._clients: set[_Client] = set()
        self._clients_lock = threading.Lock()
        self._stopping = threading.Event()

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._listener is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((self.host, self.port))
        listener.listen(8)
        listener.settimeout(0.2)
        self._listener = listener
        # Resolve the real port (port=0 in tests).
        self.port = listener.getsockname()[1]
        self._stopping.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="ws-bridge-accept", daemon=True)
        self._accept_thread.start()
        self._log(f"ws: listening on {self.host}:{self.port}")

    def stop(self) -> None:
        self._stopping.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients)
        for client in clients:
            self._close_client(client)
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None

    @property
    def connected(self) -> bool:
        """True when at least one authenticated client is connected."""
        with self._clients_lock:
            return any(c.authed and not c.closed for c in self._clients)

    # -- outbound ----------------------------------------------------------

    def send(self, frame: dict) -> bool:
        """Broadcast ``frame`` to all authenticated clients.

        ``v`` is set to 1 and ``session_id`` / ``generation`` are stamped
        per client when the caller did not provide them.  Returns True if
        at least one client received it.
        """
        with self._clients_lock:
            targets = [c for c in self._clients if c.authed and not c.closed]
        delivered = False
        for client in targets:
            outgoing = dict(frame)
            outgoing.setdefault("v", 1)
            if not outgoing.get("session_id"):
                outgoing["session_id"] = client.session_id
            if outgoing.get("generation") is None \
                    and client.generation is not None:
                outgoing["generation"] = client.generation
            if self._send_json(client, outgoing):
                delivered = True
        return delivered

    def _send_json(self, client: _Client, frame: dict) -> bool:
        try:
            payload = json.dumps(frame, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as e:
            self._log(f"ws: outbound frame not serializable: {e!r}")
            return False
        return self._send_raw(client, _OP_TEXT, payload)

    def _send_raw(self, client: _Client, opcode: int, payload: bytes) -> bool:
        with client.send_lock:
            if client.closed:
                return False
            try:
                client.sock.sendall(_encode_frame(opcode, payload))
                return True
            except OSError:
                client.closed = True
                return False

    def _send_error(self, client: _Client, message: str) -> None:
        frame = {"v": 1, "type": "error", "error": message}
        if client.session_id:
            frame["session_id"] = client.session_id
        self._send_json(client, frame)

    # -- accept / per-client loop -------------------------------------------

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                sock, addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client = _Client(sock, addr)
            with self._clients_lock:
                self._clients.add(client)
            threading.Thread(
                target=self._serve_client, args=(client,),
                name="ws-bridge-client", daemon=True).start()

    def _close_client(self, client: _Client,
                      close_code: int | None = None) -> None:
        if close_code is not None and not client.closed:
            self._send_raw(client, _OP_CLOSE,
                           struct.pack("!H", close_code))
        client.closed = True
        try:
            client.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            client.sock.close()
        except OSError:
            pass
        with self._clients_lock:
            self._clients.discard(client)

    def _serve_client(self, client: _Client) -> None:
        try:
            deadline = time.monotonic() + self._auth_timeout
            client.sock.settimeout(self._auth_timeout)
            if not self._handshake(client):
                return
            self._message_loop(client, deadline)
        except (OSError, _ProtocolError) as e:
            code = e.close_code if isinstance(e, _ProtocolError) else None
            if isinstance(e, _ProtocolError):
                self._log(f"ws: protocol error from {client.addr}: {e}")
            self._close_client(client, close_code=code)
        except Exception as e:  # noqa: BLE001 - one client must not kill us
            self._log(f"ws: client handler error: {e!r}")
            self._close_client(client)
        finally:
            was_authed = client.authed
            self._close_client(client)
            if was_authed:
                self._log(f"ws: client disconnected "
                          f"(session={client.session_id})")

    def _handshake(self, client: _Client) -> bool:
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_HANDSHAKE_BYTES:
                self._http_reject(client, 431)
                return False
            chunk = client.sock.recv(4096)
            if not chunk:
                return False
            buf += chunk
        head, _, _rest = buf.partition(b"\r\n\r\n")
        # Any pipelined bytes after the headers would be WS frames sent
        # before the 101 response; compliant clients do not do this.
        lines = head.decode("iso-8859-1").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
        key = headers.get("sec-websocket-key", "")
        upgrade_ok = (
            lines[0].startswith("GET ")
            and headers.get("upgrade", "").lower() == "websocket"
            and "upgrade" in headers.get("connection", "").lower()
            and bool(key))
        if not upgrade_ok:
            self._http_reject(client, 400)
            return False
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {_accept_key(key)}\r\n"
            "\r\n").encode("ascii")
        client.sock.sendall(response)
        return True

    def _http_reject(self, client: _Client, status: int) -> None:
        try:
            client.sock.sendall(
                f"HTTP/1.1 {status} Bad Request\r\n"
                "Connection: close\r\nContent-Length: 0\r\n\r\n"
                .encode("ascii"))
        except OSError:
            pass

    # -- frame reading -------------------------------------------------------

    def _recv_exact(self, client: _Client, count: int) -> bytes:
        buf = b""
        while len(buf) < count:
            chunk = client.sock.recv(count - len(buf))
            if not chunk:
                raise ConnectionError("client closed connection")
            buf += chunk
        return buf

    def _read_frame(self, client: _Client) -> tuple[bool, int, bytes]:
        """Read one frame -> (fin, opcode, payload).  Client frames must
        be masked; payload is unmasked here."""
        header = self._recv_exact(client, 2)
        fin = bool(header[0] & 0x80)
        rsv = header[0] & 0x70
        opcode = header[0] & 0x0F
        masked = bool(header[1] & 0x80)
        length = header[1] & 0x7F
        if rsv:
            raise _ProtocolError("RSV bits set without negotiated extension")
        if not masked:
            raise _ProtocolError("client frame not masked")
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(client, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(client, 8))[0]
        if length > self._max_frame_bytes:
            raise _ProtocolError(
                f"frame exceeds {self._max_frame_bytes} bytes",
                close_code=1009)
        if opcode >= 0x8 and (not fin or length > 125):
            raise _ProtocolError("invalid control frame")
        mask_key = self._recv_exact(client, 4)
        payload = bytearray(self._recv_exact(client, length)) \
            if length else bytearray()
        for i in range(length):
            payload[i] ^= mask_key[i % 4]
        return fin, opcode, bytes(payload)

    def _message_loop(self, client: _Client, auth_deadline: float) -> None:
        fragment_opcode: int | None = None
        fragment_buf = bytearray()
        while not self._stopping.is_set():
            if not client.authed:
                remaining = auth_deadline - time.monotonic()
                if remaining <= 0:
                    self._send_error(client, "auth timeout")
                    self._log("ws: auth timeout, closing connection")
                    self._close_client(client, close_code=1008)
                    return
                client.sock.settimeout(remaining)
            try:
                fin, opcode, payload = self._read_frame(client)
            except (socket.timeout, TimeoutError):
                if client.authed:
                    raise
                self._send_error(client, "auth timeout")
                self._log("ws: auth timeout, closing connection")
                self._close_client(client, close_code=1008)
                return

            if opcode == _OP_PING:
                self._send_raw(client, _OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                self._send_raw(client, _OP_CLOSE, payload[:2])
                return
            if opcode == _OP_BINARY:
                raise _ProtocolError("binary frames not supported",
                                     close_code=1003)
            if opcode == _OP_TEXT:
                if fragment_opcode is not None:
                    raise _ProtocolError(
                        "new data frame during fragmented message")
                if fin:
                    if not self._handle_text(client, payload):
                        return
                else:
                    fragment_opcode = opcode
                    fragment_buf = bytearray(payload)
                continue
            if opcode == _OP_CONTINUATION:
                if fragment_opcode is None:
                    raise _ProtocolError("unexpected continuation frame")
                fragment_buf += payload
                if len(fragment_buf) > self._max_frame_bytes:
                    raise _ProtocolError(
                        f"message exceeds {self._max_frame_bytes} bytes",
                        close_code=1009)
                if fin:
                    message = bytes(fragment_buf)
                    fragment_opcode = None
                    fragment_buf = bytearray()
                    if not self._handle_text(client, message):
                        return
                continue
            raise _ProtocolError(f"unknown opcode {opcode}")

    # -- JSON frame handling ---------------------------------------------------

    def _handle_text(self, client: _Client, payload: bytes) -> bool:
        """Handle one complete text message.  False means close."""
        try:
            frame = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_error(client, "frame is not valid UTF-8 JSON")
            if not client.authed:
                self._close_client(client, close_code=1008)
                return False
            return True
        error = validate_frame(frame)
        if error:
            self._send_error(client, error)
            if not client.authed:
                self._close_client(client, close_code=1008)
                return False
            return True

        frame_type = frame["type"]
        if not client.authed:
            if frame_type != "hello":
                self._send_error(client, "hello required")
                self._close_client(client, close_code=1008)
                return False
            return self._handle_hello(client, frame)
        if frame_type == "hello":
            self._send_error(client, "already authenticated")
            return True
        if frame_type == "ping":
            pong = {"v": 1, "type": "pong",
                    "session_id": client.session_id}
            if frame.get("id") is not None:
                pong["id"] = frame["id"]
            self._send_json(client, pong)
            return True
        if frame_type in ("pong", "ack"):
            return True
        if frame_type in _OUTBOUND_TYPES:
            self._send_error(client, f"{frame_type} is worker-to-client only")
            return True

        # Data frame: hand to the worker (enqueue only), then ack.
        frame.setdefault("session_id", client.session_id)
        if frame.get("generation") is None \
                and client.generation is not None:
            frame["generation"] = client.generation
        try:
            self._on_frame(frame)
        except Exception as e:  # noqa: BLE001 - keep the connection up
            self._log(f"ws: on_frame error for {frame_type}: {e!r}")
            self._send_error(client, "worker failed to accept frame")
            return True
        if frame.get("id") is not None:
            self._send_json(client, {
                "v": 1, "type": "ack", "ack_id": frame["id"],
                "session_id": client.session_id,
            })
        return True

    def _handle_hello(self, client: _Client, frame: dict) -> bool:
        supplied = str(frame.get("token") or "")
        if not hmac.compare_digest(
                supplied.encode("utf-8"), self._token.encode("utf-8")):
            self._send_error(client, "invalid token")
            self._log("ws: hello rejected (invalid token)")
            self._close_client(client, close_code=1008)
            return False
        client.authed = True
        client.session_id = str(frame.get("session_id") or uuid.uuid4())
        client.client_name = str(frame.get("client") or "")[:100]
        client.generation = frame.get("generation")
        client.sock.settimeout(None)
        hello_ok = {"v": 1, "type": "hello_ok",
                    "session_id": client.session_id}
        if client.generation is not None:
            hello_ok["generation"] = client.generation
        self._send_json(client, hello_ok)
        self._log(f"ws: client connected "
                  f"(client={client.client_name or '?'}, "
                  f"session={client.session_id})")
        return True
