"""WebSocket hub for the voice_bridge integration (pure logic, no HA).

Direction (corrected prototype): the HA integration is the WebSocket
*server* at ``/api/voice_bridge/ws`` -- reached by the VM worker as
``wss://<ha-host>/api/voice_bridge/ws`` so HA's own https certificate
provides TLS.  The worker connects out (it already reaches HA over
https with an admin long-lived token; the same Bearer token
authenticates the WS handshake via HA auth.  A worker that holds
no real HA token (Muse dynamic_credentials surrogate) instead
fetches a short-lived single-use token from
``POST /api/voice_bridge/ws_token`` over its authenticated https
path and presents that in the handshake).

The add-on hop is unchanged: supervisor-internal HTTP posts plus
long-polling (``wait=25``) for replies, which wakes immediately when a
reply is stored, so it is push-triggered in practice.

Frames (JSON text, ``v: 1``):
  worker -> integration:
    hello           {type, client?, session_id?}
    ping / pong     {type, id?}
    ack             {type, ack_id}
    reply_sentence  {type, id, in_reply_to?, text, idempotency_key?}
    filler          {same as reply_sentence}
  integration -> worker:
    hello_ok            {type, latest: {utterances, events, replies}}
    pong / ack          {type, ack_id?, stored_id?}
    error               {type, error}
    utterance_available {type, item}   (text items carry text; audio
                                        items are metadata only, the
                                        worker fetches audio via https)
    event_available     {type, item}
    transcript_partial  {type, item, ...payload}  (record only)

No token or transcript/reply content is ever logged here.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

MAX_FRAME_BYTES = 64 * 1024
MAX_TEXT_CHARS = 2000
MAX_ID_CHARS = 200
WORKER_FRAME_TYPES = {"hello", "ping", "pong", "ack",
                      "reply_sentence", "filler"}


def validate_worker_frame(frame) -> str | None:
    """Return an error string, or None when the frame is acceptable."""
    if not isinstance(frame, dict):
        return "frame must be an object"
    frame_type = frame.get("type")
    if frame_type not in WORKER_FRAME_TYPES:
        return "unknown frame type"
    if frame.get("v", 1) != 1:
        return "unsupported frame version"
    if frame_type in ("reply_sentence", "filler"):
        text = frame.get("text")
        if not isinstance(text, str) or not text.strip():
            return "text is required"
        if len(text) > MAX_TEXT_CHARS:
            return "text too long"
        for key in ("id", "in_reply_to", "idempotency_key"):
            value = frame.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (str, int))
                or (isinstance(value, str)
                    and not (1 <= len(value) <= MAX_ID_CHARS))
            ):
                return f"{key} is invalid"
    return None


def store_item_frame(kind: str, item: dict) -> dict | None:
    """Frame pushing a newly stored item to connected workers.

    Replies are not pushed to the worker (it authored them); the
    add-on receives them via its long poll.  ``transcript_partial``
    events are forwarded as their own frame type so the worker can
    record progress without replying.
    """
    if not isinstance(item, dict) or "id" not in item:
        return None
    if kind == "utterances":
        return {"v": 1, "type": "utterance_available", "item": item}
    if kind == "events":
        if item.get("type") == "transcript_partial":
            payload = item.get("payload") or {}
            frame = {"v": 1, "type": "transcript_partial", "item": item}
            for key in ("utterance_client_id", "text", "seconds",
                        "name", "user_id"):
                if key in payload:
                    frame[key] = payload[key]
            return frame
        return {"v": 1, "type": "event_available", "item": item}
    return None


class RateLimiter:
    """Simple sliding-window frame rate limiter (per connection)."""

    def __init__(self, max_frames: int = 120, window: float = 10.0,
                 clock=time.monotonic) -> None:
        self.max_frames = max_frames
        self.window = window
        self._clock = clock
        self._stamps: list[float] = []

    def allow(self) -> bool:
        now = self._clock()
        cutoff = now - self.window
        self._stamps = [t for t in self._stamps if t > cutoff]
        if len(self._stamps) >= self.max_frames:
            return False
        self._stamps.append(now)
        return True


class WsTokenIssuer:
    """Short-lived, single-use WS handshake tokens.

    Issued over the authenticated https API (admin long-lived token,
    or a surrogate that the egress proxy swaps for one) so a worker
    that never holds the real HA token can still open the wss
    connection: it fetches a token via https, then presents it in
    the handshake ``Authorization: Bearer`` header.  Only the
    SHA-256 hash is kept, in memory; tokens expire after ``ttl``
    seconds and are consumed on first successful verification.
    Issuance is rate limited so the endpoint cannot be used to
    mint tokens in bulk.
    """

    def __init__(self, ttl: float = 60.0, max_issue_per_minute: int = 30,
                 clock=time.monotonic) -> None:
        self.ttl = ttl
        self._clock = clock
        self._tokens: dict[str, float] = {}  # sha256 hex -> expiry
        self._issue_limiter = RateLimiter(
            max_frames=max_issue_per_minute, window=60.0, clock=clock)

    def issue(self) -> str | None:
        """Mint a token, or None when issuance is rate limited."""
        if not self._issue_limiter.allow():
            return None
        self._prune()
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        self._tokens[digest] = self._clock() + self.ttl
        return token

    def verify(self, token: object) -> bool:
        """Consume ``token``; True only for a live, unused token."""
        if not isinstance(token, str) or not (16 <= len(token) <= 200):
            return False
        self._prune()
        digest = hashlib.sha256(
            token.encode("utf-8", errors="replace")).hexdigest()
        for stored in list(self._tokens):
            if hmac.compare_digest(stored, digest):
                del self._tokens[stored]  # single use
                return True
        return False

    def _prune(self) -> None:
        now = self._clock()
        expired = [d for d, exp in self._tokens.items() if exp <= now]
        for digest in expired:
            del self._tokens[digest]


class WsHub:
    """Registry of connected worker sockets (objects with send_json)."""

    def __init__(self) -> None:
        self._workers: set = set()

    def register(self, conn) -> None:
        self._workers.add(conn)

    def unregister(self, conn) -> None:
        self._workers.discard(conn)

    @property
    def worker_count(self) -> int:
        return len(self._workers)

    async def broadcast_store_item(self, kind: str, item: dict) -> int:
        """Push a stored utterance/event to workers; returns deliveries."""
        frame = store_item_frame(kind, item)
        if frame is None or not self._workers:
            return 0
        delivered = 0
        for conn in list(self._workers):
            try:
                await conn.send_json(frame)
                delivered += 1
            except Exception:  # noqa: BLE001 - dead socket, drop it
                self.unregister(conn)
        return delivered

    async def close_all(self) -> None:
        for conn in list(self._workers):
            self.unregister(conn)
            close = getattr(conn, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
