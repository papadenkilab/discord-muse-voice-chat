"""Voice Bridge integration.

Audio hand-off for the Discord voice hybrid setup, exposed through Home
Assistant's own authenticated REST API (no new port is opened, and
nothing is posted to a Discord text channel):

  POST /api/voice_bridge/utterance       multipart file=wav/opus, name, seconds,
                                         user_id? (Discord user id;
                                         utterance items carry it back);
                                         or delivery=text + text field
                                         (transcribed on the HA side,
                                         no audio file)
  GET  /api/voice_bridge/utterances?after=<id>&wait=<seconds>
                                         (wait: long poll, max 30s;
                                         replies/events accept it too)
  GET  /api/voice_bridge/utterance/<id>  wav/opus binary
  POST /api/voice_bridge/reply           multipart file=wav|ogg-opus, text,
                                         in_reply_to?
  GET  /api/voice_bridge/replies?after=<id>
                                         (items carry filename/content_type)
  GET  /api/voice_bridge/reply/<id>      audio binary (wav or opus)
  POST /api/voice_bridge/event           JSON {"type": "joined", ...}
  GET  /api/voice_bridge/events?after=<id>
  GET  /api/voice_bridge/health
  POST /api/voice_bridge/ws_token        short-lived single-use WS
                                         handshake token (for workers
                                         without a real HA token)
  GET  /api/voice_bridge/ws              worker WebSocket (admin HA
                                         token or ws_token)

All views require an *admin* Home Assistant account
(requires_auth=True + requires_admin=True): utterance audio is private
conversation and reply injection makes the bot speak in VC, so a
non-admin HA user must not be able to use this API. The add-on uses its
Supervisor token, the external worker uses an admin long-lived token.

A garbage ``after``/``wait`` query value is rejected with 400
(it never falls back to returning every stored item). Removing the
config entry deletes the stored data directory.

Uploads may carry an idempotency key -- ``idempotency_key`` field
(events: ``idempotency_key`` key) and/or ``Idempotency-Key`` header;
the legacy ``client_id`` field/key is the same key space. Re-posting
the same key (per kind, while the item is retained) returns the
stored item instead of duplicating it, so clients can safely retry
after a lost response; a duplicate reply creates no new item and is
never re-played. Malformed keys, or header/field/client_id values
that disagree, are rejected with 400.

``in_reply_to`` on a reply is the grouping id of the utterance being
answered (or of the joined event for a greeting). Every sentence of
one reply must carry the same value: after a barge-in the add-on
discards not-yet-played replies and later arrivals with that value.
Omitting it leaves the reply ungrouped (only queued items are
discarded). Existence is not checked; the referenced item may
already be pruned.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qsl

from aiohttp import web

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import HomeAssistantView

from .const import DOMAIN
from .ws_hub import (
    MAX_FRAME_BYTES,
    RateLimiter,
    WsHub,
    WsTokenIssuer,
    validate_worker_frame,
)
from .storage import (
    MAX_EVENT_BYTES,
    MAX_FILE_BYTES,
    MAX_UPLOAD_BYTES,
    StorageError,
    StorageWriteError,
    StoreClosedError,
    VoiceBridgeStore,
    collect_capped_chunks,
    delete_store_dir,
    parse_wait_seconds,
    resolve_idempotency_key,
    sanitize_seconds,
)

_LOGGER = logging.getLogger(__name__)

# hass.data key marking that the HTTP views are already registered.
# aiohttp routes cannot be unregistered, so views are registered once
# and resolve the current store dynamically; unloading the entry drops
# the store and every view answers 503 until the entry is loaded again.
_VIEWS_REGISTERED = f"{DOMAIN}_views_registered"
_WS_HUB = f"{DOMAIN}_ws_hub"
_WS_TOKEN_ISSUER = f"{DOMAIN}_ws_token_issuer"
_MAX_FIELDS = 16
_MAX_FIELD_BYTES = 8192


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    store = await hass.async_add_executor_job(
        VoiceBridgeStore, hass.config.path(DOMAIN)
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = store
    if not hass.data.get(_VIEWS_REGISTERED):
        hass.data[_VIEWS_REGISTERED] = True
        for view in (
            HealthView(hass),
            UtteranceUploadView(hass),
            UtterancesView(hass),
            UtteranceFileView(hass),
            ReplyUploadView(hass),
            RepliesView(hass),
            ReplyFileView(hass),
            EventView(hass),
            EventsView(hass),
            WebSocketView(hass),
            WsTokenView(hass),
        ):
            hass.http.register_view(view)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # Dropping the store disables the API (views return 503); the routes
    # themselves stay registered for a later reload (see above).
    # Stored data is kept: unload also happens on HA restart/reload.
    store = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if store is not None:
        store.close()
    hub = hass.data.get(_WS_HUB)
    if hub is not None:
        await hub.close_all()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete stored utterances/replies/events when the entry is removed.

    The audio is private conversation, so removing the integration
    must not leave it behind under the HA config directory. Only
    deletes when no other entry still uses the shared store directory.
    """
    stores = hass.data.get(DOMAIN, {})
    store = stores.pop(entry.entry_id, None)
    if store is not None:
        store.close()
    if stores:
        return  # another entry still uses the same directory
    try:
        removed = await hass.async_add_executor_job(
            delete_store_dir, hass.config.path(DOMAIN)
        )
    except (OSError, StorageError):
        _LOGGER.exception(
            "voice_bridge: failed to delete stored data on removal; "
            "delete the %s directory under the HA config dir manually",
            DOMAIN,
        )
        return
    if removed:
        _LOGGER.info("voice_bridge: deleted stored data on removal")


class _BaseView(HomeAssistantView):
    requires_auth = True
    requires_admin = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    @property
    def store(self) -> VoiceBridgeStore:
        stores = self._hass.data.get(DOMAIN) or {}
        for store in stores.values():
            return store
        raise web.HTTPServiceUnavailable(
            text='{"error": "voice_bridge is not loaded"}',
            content_type="application/json",
        )

    @property
    def ws_token_issuer(self) -> WsTokenIssuer:
        issuer = self._hass.data.get(_WS_TOKEN_ISSUER)
        if issuer is None:
            issuer = WsTokenIssuer()
            self._hass.data[_WS_TOKEN_ISSUER] = issuer
        return issuer

    @property
    def hub(self) -> WsHub:
        hub = self._hass.data.get(_WS_HUB)
        if hub is None:
            hub = WsHub()
            self._hass.data[_WS_HUB] = hub
        return hub

    async def _notify_workers(self, kind: str, item: dict) -> None:
        """Push a stored utterance/event to WS-connected workers.

        Best effort: the worker also polls over https, so a failed
        push only loses latency, never the item.
        """
        try:
            await self.hub.broadcast_store_item(kind, item)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("voice_bridge ws push failed", exc_info=True)


async def _read_multipart(
    request: web.Request, allow_missing_file: bool = False,
) -> tuple[bytes, dict[str, str], str | None]:
    """Read a multipart upload; returns (audio bytes, fields, filename).

    The whole request is capped at MAX_UPLOAD_BYTES while streaming,
    so extra/oversized parts cannot add up past the file limit.
    """
    if (request.content_type or "").startswith(
            "application/x-www-form-urlencoded"):
        # ファイルなし FormData (aiohttp) は urlencoded になる。
        # text配送の旧クライアント互換として fields だけ受け付ける
        # (音声ファイルは従来どおり multipart 必須)
        if (
            request.content_length is not None
            and request.content_length > MAX_UPLOAD_BYTES
        ):
            raise StorageError("upload too large")
        raw = await request.content.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise StorageError("upload too large")
        pairs = parse_qsl(
            raw.decode("utf-8", errors="replace"),
            keep_blank_values=True)
        if len(pairs) > _MAX_FIELDS:
            raise StorageError("too many form fields")
        fields = {}
        for name, value in pairs:
            if len(value.encode("utf-8")) > _MAX_FIELD_BYTES:
                raise StorageError("form field too large")
            fields[name] = value[:2000]
        return b"", fields, None
    if not (request.content_type or "").startswith("multipart/"):
        raise StorageError("expected multipart/form-data")
    if (
        request.content_length is not None
        and request.content_length > MAX_UPLOAD_BYTES
    ):
        raise StorageError("upload too large")
    reader = await request.multipart()
    data = b""
    fields: dict[str, str] = {}
    filename: str | None = None
    total = 0
    part_count = 0
    async for part in reader:
        part_count += 1
        if part_count > _MAX_FIELDS:
            raise StorageError("too many form fields")
        if part.name == "file":
            if data:
                raise StorageError("multiple file fields")
            filename = part.filename
            chunks = []
            size = 0
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                size += len(chunk)
                total += len(chunk)
                if size > MAX_FILE_BYTES or total > MAX_UPLOAD_BYTES:
                    raise StorageError("file too large")
                chunks.append(chunk)
            data = b"".join(chunks)
        elif part.name:
            raw = b""
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                raw += chunk
                total += len(chunk)
                if len(raw) > _MAX_FIELD_BYTES or total > MAX_UPLOAD_BYTES:
                    raise StorageError("form field too large")
            fields[part.name] = raw.decode("utf-8", errors="replace")[:2000]
    if not data and not allow_missing_file:
        raise StorageError("missing file field")
    return data, fields, filename


def _request_idempotency_key(
    request: web.Request, field_value: object
) -> str | None:
    """Merge ``Idempotency-Key`` header and body field into one key.

    The VM worker sends both (same value); either alone is accepted.
    Disagreeing or malformed values raise StorageError (400) via
    resolve_idempotency_key instead of silently picking one.
    """
    return resolve_idempotency_key(
        request.headers.get("Idempotency-Key"), field_value
    )


class HealthView(_BaseView):
    url = "/api/voice_bridge/health"
    name = "api:voice_bridge:health"

    async def get(self, request: web.Request) -> web.Response:
        try:
            counts = await request.app["hass"].async_add_executor_job(
                self.store.counts
            )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        return web.json_response(
            {
                "status": "ok",
                "utterances": counts["utterances"],
                "replies": counts["replies"],
            }
        )


class UtteranceUploadView(_BaseView):
    url = "/api/voice_bridge/utterance"
    name = "api:voice_bridge:utterance"

    async def post(self, request: web.Request) -> web.Response:
        try:
            # delivery=text は file なし (HA側で文字起こし済み)。
            # それ以外は従来どおり音声ファイル必須
            data, fields, filename = await _read_multipart(
                request, allow_missing_file=True)
            key = _request_idempotency_key(
                request, fields.get("idempotency_key"))
            if fields.get("delivery") == "text" and not data:
                item = await request.app["hass"].async_add_executor_job(
                    lambda: self.store.add_utterance_text(
                        fields.get("text", ""),
                        fields.get("name", ""),
                        sanitize_seconds(fields.get("seconds")),
                        fields.get("client_id") or None,
                        user_id=fields.get("user_id") or None,
                        idempotency_key=key,
                        stt_engine=fields.get("stt_engine") or None,
                    )
                )
            elif not data:
                raise StorageError("missing file field")
            else:
                item = await request.app["hass"].async_add_executor_job(
                    lambda: self.store.add_utterance(
                        data,
                        fields.get("name", ""),
                        sanitize_seconds(fields.get("seconds")),
                        fields.get("client_id") or None,
                        user_id=fields.get("user_id") or None,
                        idempotency_key=key,
                        filename=filename,
                    )
                )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        await self._notify_workers("utterances", item)
        return web.json_response(
            {
                "id": item["id"],
                "created_at": item["created_at"],
                "user_id": item.get("user_id"),
                "filename": item.get("filename"),
                "content_type": item.get("content_type"),
                "delivery": item.get("delivery", "audio"),
            }
        )


class ReplyUploadView(_BaseView):
    url = "/api/voice_bridge/reply"
    name = "api:voice_bridge:reply"

    async def post(self, request: web.Request) -> web.Response:
        try:
            # delivery=text は file なし (宅内合成用)。それ以外は従来どおり
            data, fields, filename = await _read_multipart(
                request, allow_missing_file=True)
            key = _request_idempotency_key(
                request, fields.get("idempotency_key"))
            if fields.get("delivery") == "text" and not data:
                item = await request.app["hass"].async_add_executor_job(
                    lambda: self.store.add_reply_text(
                        fields.get("text", ""),
                        fields.get("in_reply_to") or None,
                        fields.get("client_id") or None,
                        idempotency_key=key,
                    )
                )
            elif not data:
                raise StorageError("missing file field")
            else:
                item = await request.app["hass"].async_add_executor_job(
                    lambda: self.store.add_reply(
                        data,
                        fields.get("text", ""),
                        fields.get("in_reply_to") or None,
                        filename,
                        fields.get("client_id") or None,
                        idempotency_key=key,
                    )
                )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        return web.json_response(
            {
                "id": item["id"],
                "created_at": item["created_at"],
                "filename": item["filename"],
                "content_type": item["content_type"],
                "delivery": item.get("delivery", "audio"),
            }
        )


def _storage_error_response(err: StorageError) -> web.Response:
    if isinstance(err, StoreClosedError):
        status = 503
    elif isinstance(err, StorageWriteError):
        status = 507  # disk full / unwritable store directory
    else:
        status = 400
    return web.json_response({"error": str(err)}, status=status)


def _os_error_response(err: OSError) -> web.Response:
    _LOGGER.warning("voice_bridge storage I/O failed: %s", err)
    return web.json_response(
        {"error": "storage unavailable"}, status=507)


class _ListView(_BaseView):
    kind = ""
    key = ""

    async def get(self, request: web.Request) -> web.Response:
        after = request.query.get("after")
        try:
            # Garbage after/wait is a 400, not "return everything".
            wait = parse_wait_seconds(request.query.get("wait"))
            if wait > 0 and after is not None:
                # Long poll: returns as soon as a new item is posted,
                # without blocking the HA event loop.
                items, latest = await self.store.wait_for_new(
                    self.kind, after, wait
                )
            else:
                items, latest = await request.app["hass"].async_add_executor_job(
                    self.store.list_after, self.kind, after
                )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        return web.json_response({self.key: items, "latest_id": latest})


class UtterancesView(_ListView):
    url = "/api/voice_bridge/utterances"
    name = "api:voice_bridge:utterances"
    kind = "utterances"
    key = "utterances"


class RepliesView(_ListView):
    url = "/api/voice_bridge/replies"
    name = "api:voice_bridge:replies"
    kind = "replies"
    key = "replies"


class EventsView(_ListView):
    url = "/api/voice_bridge/events"
    name = "api:voice_bridge:events"
    kind = "events"
    key = "events"


class _FileView(_BaseView):
    kind = ""

    async def get(
        self, request: web.Request, item_id: str
    ) -> web.Response:
        try:
            info = await request.app["hass"].async_add_executor_job(
                self.store.file_info, self.kind, item_id
            )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        if info is None:
            return web.json_response({"error": "not found"}, status=404)
        path, filename, content_type = info
        return web.FileResponse(
            path,
            headers={
                "Content-Type": content_type,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )


class UtteranceFileView(_FileView):
    url = "/api/voice_bridge/utterance/{item_id}"
    name = "api:voice_bridge:utterance_file"
    kind = "utterances"


class ReplyFileView(_FileView):
    url = "/api/voice_bridge/reply/{item_id}"
    name = "api:voice_bridge:reply_file"
    kind = "replies"


class EventView(_BaseView):
    url = "/api/voice_bridge/event"
    name = "api:voice_bridge:event"

    async def post(self, request: web.Request) -> web.Response:
        # Read with a hard cap instead of request.json() so an oversized
        # body is rejected without buffering it all first.
        limit = MAX_EVENT_BYTES + 4096
        if (
            request.content_length is not None
            and request.content_length > limit
        ):
            return web.json_response(
                {"error": "event payload too large"}, status=413
            )
        # iter_chunked で全量読む: content.read(n) はバッファ済み分
        # だけの部分読みになり、分割到着したJSONが途中で切れる。
        raw = await collect_capped_chunks(
            request.content.iter_chunked(8192), limit)
        if raw is None:
            return web.json_response(
                {"error": "event payload too large"}, status=413
            )
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            # Deeply nested JSON must be a 400, not a crashed handler.
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict) or not isinstance(
            body.get("type"), str
        ) or not body["type"]:
            return web.json_response(
                {"error": "type is required"}, status=400
            )
        client_id = body.get("client_id")
        payload = {
            k: v
            for k, v in body.items()
            if k not in ("type", "client_id", "idempotency_key")
        } or None
        try:
            key = _request_idempotency_key(
                request, body.get("idempotency_key"))
            item = await request.app["hass"].async_add_executor_job(
                lambda: self.store.add_event(
                    str(body["type"])[:100],
                    payload,
                    client_id,
                    idempotency_key=key,
                )
            )
        except StorageError as err:
            return _storage_error_response(err)
        except OSError as err:
            return _os_error_response(err)
        await self._notify_workers("events", item)
        return web.json_response(
            {"id": item["id"], "created_at": item["created_at"]}
        )


class WsTokenView(_BaseView):
    """Issue a short-lived single-use WS handshake token.

    Authenticated like every other view (admin HA token; a Muse
    dynamic_credentials surrogate is swapped for the real token by
    the egress proxy on this https request, so the worker itself
    never holds it).  The worker then presents the issued token in
    the wss handshake ``Authorization: Bearer`` header.
    """

    url = "/api/voice_bridge/ws_token"
    name = "api:voice_bridge:ws_token"

    async def post(self, request: web.Request) -> web.Response:
        # 503 when the integration is not loaded (store property).
        _ = self.store
        issuer = self.ws_token_issuer
        token = issuer.issue()
        if token is None:
            return web.json_response(
                {"error": "ws token issuance rate limited"}, status=429)
        return web.json_response(
            {"token": token, "expires_in": int(issuer.ttl),
             "ws_path": "/api/voice_bridge/ws"})


class WebSocketView(_BaseView):
    """Worker WebSocket endpoint: wss://<ha>/api/voice_bridge/ws.

    TLS comes from HA's https setup.  The worker connects out to
    HA -- no port is opened on the worker and the add-on hop stays
    supervisor HTTP + long-poll.

    Auth is checked manually (``requires_auth = False``) because
    two credentials are accepted: an admin HA long-lived Bearer
    token (HA auth middleware populates ``hass_user``), or a
    short-lived single-use token from ``POST .../ws_token`` for
    workers that hold no real HA token (surrogate environments).
    Anything else gets 401 before the upgrade.
    """

    url = "/api/voice_bridge/ws"
    name = "api:voice_bridge:ws"
    requires_auth = False
    requires_admin = False

    def _authorized(self, request: web.Request) -> bool:
        user = request.get("hass_user")
        if user is not None and getattr(user, "is_admin", False):
            return True
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return self.ws_token_issuer.verify(header[7:].strip())
        return False

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        if not self._authorized(request):
            raise web.HTTPUnauthorized(
                text='{"error": "unauthorized"}',
                content_type="application/json")
        store = self.store  # 503 when the integration is not loaded
        ws = web.WebSocketResponse(
            heartbeat=30.0, max_msg_size=MAX_FRAME_BYTES)
        await ws.prepare(request)
        hub = self.hub
        limiter = RateLimiter()
        invalid = 0
        greeted = False
        try:
            async for msg in ws:
                if msg.type is not web.WSMsgType.TEXT:
                    if msg.type in (web.WSMsgType.ERROR,
                                    web.WSMsgType.CLOSE):
                        break
                    continue
                if not limiter.allow():
                    await ws.close(code=1008, message=b"rate limited")
                    break
                try:
                    frame = json.loads(msg.data)
                except (ValueError, RecursionError):
                    frame = None
                error = validate_worker_frame(frame)
                if error is not None:
                    invalid += 1
                    await ws.send_json(
                        {"v": 1, "type": "error", "error": error})
                    if invalid >= 5 or not greeted:
                        await ws.close(code=1008)
                        break
                    continue
                frame_type = frame["type"]
                if not greeted:
                    if frame_type != "hello":
                        await ws.send_json(
                            {"v": 1, "type": "error",
                             "error": "hello required"})
                        await ws.close(code=1008)
                        break
                    greeted = True
                    hub.register(ws)
                    latest = {}
                    for kind in ("utterances", "events", "replies"):
                        try:
                            latest[kind] = await request.app[
                                "hass"].async_add_executor_job(
                                store.latest_id, kind)
                        except Exception:  # noqa: BLE001
                            latest[kind] = None
                    await ws.send_json(
                        {"v": 1, "type": "hello_ok", "latest": latest})
                    _LOGGER.info(
                        "voice_bridge ws: worker connected (%d total)",
                        hub.worker_count)
                    continue
                if frame_type == "ping":
                    await ws.send_json(
                        {"v": 1, "type": "pong", "id": frame.get("id")})
                elif frame_type in ("reply_sentence", "filler"):
                    try:
                        item = await request.app[
                            "hass"].async_add_executor_job(
                            lambda: store.add_reply_text(
                                str(frame["text"])[:2000],
                                str(frame["in_reply_to"])
                                if frame.get("in_reply_to") is not None
                                else None,
                                str(frame["id"])
                                if frame.get("id") is not None else None,
                                idempotency_key=(
                                    str(frame["idempotency_key"])
                                    if frame.get("idempotency_key")
                                    else None),
                            )
                        )
                    except StorageError as err:
                        await ws.send_json(
                            {"v": 1, "type": "error",
                             "error": str(err),
                             "ack_id": frame.get("id")})
                        continue
                    # Stored reply wakes the add-on long poll at once.
                    await ws.send_json(
                        {"v": 1, "type": "ack",
                         "ack_id": frame.get("id"),
                         "stored_id": item["id"]})
                # pong / ack from worker: nothing to do
        finally:
            hub.unregister(ws)
            if greeted:
                _LOGGER.info(
                    "voice_bridge ws: worker disconnected (%d left)",
                    hub.worker_count)
        return ws
