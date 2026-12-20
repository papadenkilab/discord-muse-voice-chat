"""Storage layer for Voice Bridge (pure Python, unit-testable without HA)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

MAX_FILE_BYTES = 10 * 1024 * 1024
# Whole multipart request cap: one audio file plus small text fields.
# Enforced while streaming so many/oversized parts cannot add up past it.
MAX_UPLOAD_BYTES = MAX_FILE_BYTES + 64 * 1024
# Event payloads are tiny ({"type": "joined", "names": [...]}); cap the
# serialized payload so events cannot bloat index.json.
MAX_EVENT_BYTES = 16 * 1024
MAX_ITEMS = 100
MAX_AGE_SECONDS = 24 * 60 * 60
MAX_WAIT_SECONDS = 30.0
MAX_SECONDS = 3600.0
KINDS = ("utterances", "replies", "events")
MAX_JSON_DEPTH = 20
MAX_JSON_NODES = 1000
# Total audio kept on disk. The per-file/per-kind caps alone allowed
# 2 kinds x 100 items x 10 MiB = 2 GiB; oldest items are evicted
# (ring-buffer style, like the count cap) to stay under this.
MAX_TOTAL_BYTES = 512 * 1024 * 1024
# index.json is at most ~300 small items (events capped at 16 KiB);
# anything larger is damaged/hostile and must not be read into memory.
MAX_INDEX_BYTES = 16 * 1024 * 1024
# Ids are issued sequentially from 1; a stored id/seq beyond this is
# damaged. Bounding it also keeps int() conversion and filenames sane
# (a 100k-digit id raised ValueError and made the store unstartable).
MAX_ID = 10**18
# Stored timestamps outside [1970, 2100] are damaged; fromtimestamp()
# on e.g. 1e308 raised OverflowError during startup recovery.
MAX_TS = 4102444800.0  # 2100-01-01 UTC
# Idempotency keys (``idempotency_key`` field / ``Idempotency-Key``
# header, legacy alias ``client_id``). The VM worker sends
# "hybrid-" + 32 hex chars, the add-on sends a uuid4 hex; 128 chars of
# URL-safe ASCII leaves room for other clients. Keys are rejected
# (400) when malformed instead of truncated: truncating used to merge
# distinct long keys that shared a 100-char prefix into one item.
MAX_IDEMPOTENCY_KEY_CHARS = 128
# fullmatch only: "$" would let a trailing newline slip through.
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._~:-]+")
# in_reply_to is an opaque grouping id (utterance id, or joined-event
# id for greetings); bounded so it stays a sane index value.
MAX_IN_REPLY_TO_CHARS = 100
_FILENAME_RE = re.compile(r"^(\d{1,19})\.(wav|opus|ogg)$")
# Atomic-write temporaries for audio files: ".<id>.<ext>.tmp-<pid>-<tid>".
# Orphan cleanup removes only names we generate; an arbitrary
# dotfile (.gitkeep etc.) in the store dir is not ours to delete.
_TEMP_FILENAME_RE = re.compile(
    r"^\.\d{1,19}\.(?:wav|opus|ogg)\.tmp-\d+-\d+$")


class StorageError(ValueError):
    """Raised for invalid uploads."""


class StoreClosedError(StorageError):
    """Raised when the store was closed (entry unloaded/removed)."""


class StorageWriteError(StorageError):
    """Raised when persisting failed (disk full, permissions, ...).

    Views map this to 507 instead of letting a raw OSError escape as
    an unhandled 500 / dropped connection.
    """


async def collect_capped_chunks(chunks, limit: int) -> bytes | None:
    """Collect an async byte-chunk stream up to ``limit`` bytes.

    Returns None as soon as the total exceeds the limit (the rest
    is not read). Callers must feed a chunked stream: aiohttp's
    ``StreamReader.read(n)`` returns only what is already buffered,
    so a single read(n) can silently truncate a body that arrived
    in several packets.
    """
    parts: list[bytes] = []
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > limit:
            return None
        parts.append(chunk)
    return b"".join(parts)


def parse_after_id(after: object) -> int | None:
    """Validate an ``after`` cursor; None means "latest only".

    Anything that is not a non-negative decimal id is rejected instead
    of silently falling back to 0, which used to return every stored
    item for a garbage cursor (``after=garbage``).
    """
    if after is None:
        return None
    if isinstance(after, bool):
        raise StorageError("invalid after id")
    if isinstance(after, int):
        if after < 0:
            raise StorageError("invalid after id")
        return after
    text = str(after)
    if not text.isdigit() or len(text) > 19:
        raise StorageError("invalid after id")
    return int(text)


def parse_wait_seconds(value: object) -> float:
    """Validate a long-poll ``wait``; empty means no waiting.

    Non-numeric / negative / non-finite values are rejected (400)
    rather than silently treated as 0. Values above the cap clamp.
    """
    if value is None or value == "":
        return 0.0
    try:
        wait = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise StorageError("invalid wait seconds") from None
    if not math.isfinite(wait) or wait < 0:
        raise StorageError("invalid wait seconds")
    return min(wait, MAX_WAIT_SECONDS)


def delete_store_dir(base_dir: str | Path,
                     expected_name: str = "voice_bridge") -> bool:
    """Remove a store directory tree (integration removal cleanup).

    Guarded: only a directory whose name matches ``expected_name``
    (and which is not a filesystem root) is deleted, so a misresolved
    path can never wipe an unrelated tree. Returns True if removed.
    """
    path = Path(base_dir)
    if path.name != expected_name or path.resolve().parent == path.resolve():
        raise StorageError(f"refusing to delete unexpected path: {path}")
    if not path.exists():
        return False
    shutil.rmtree(path)
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_size(data: bytes, max_bytes: int) -> None:
    if not data:
        raise StorageError("empty file")
    if len(data) > max_bytes:
        raise StorageError("file too large")


def sanitize_seconds(value: object) -> float:
    """Coerce an utterance duration to a finite, sane number of seconds.

    NaN/inf/garbage become 0.0 instead of being stored (NaN would make
    index.json and API responses invalid JSON).
    """
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(seconds):
        return 0.0
    return max(0.0, min(seconds, MAX_SECONDS))


def validate_idempotency_key(
    value: object, field: str = "idempotency_key"
) -> str | None:
    """Validate an idempotency key; None/"" means "no key".

    Accepts 1..128 chars of ``[A-Za-z0-9._~:-]`` (the worker's
    ``hybrid-<32 hex>`` and the add-on's uuid hex both fit). Anything
    else -- too long, whitespace/control/non-ASCII characters, a
    non-string JSON value -- is a StorageError (400), never silently
    truncated or dropped: a dropped key would turn a safe retry into
    a duplicate, a truncated one could merge distinct posts.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise StorageError(f"invalid {field}")
    text = str(value)
    if len(text) > MAX_IDEMPOTENCY_KEY_CHARS \
            or not _IDEMPOTENCY_KEY_RE.fullmatch(text):
        raise StorageError(f"invalid {field}")
    return text


def resolve_idempotency_key(
    client_id: object = None, idempotency_key: object = None
) -> str | None:
    """Merge the legacy ``client_id`` alias and ``idempotency_key``.

    Both name the same per-kind key space, so a retry may switch
    spelling and still dedupe. Sending both with different values is
    ambiguous and rejected instead of guessing which one wins.
    """
    legacy = validate_idempotency_key(client_id, "client_id")
    key = validate_idempotency_key(idempotency_key)
    if legacy is not None and key is not None and legacy != key:
        raise StorageError(
            "client_id and idempotency_key differ; send only one key")
    return key if key is not None else legacy


def validate_in_reply_to(value: object) -> str | None:
    """Validate a reply's ``in_reply_to`` grouping id.

    Contract: the id of the utterance being answered, or of the
    joined event for a greeting (ids share one sequence across
    kinds). It is opaque here -- existence is not checked, because
    the referenced item may already be pruned -- but every sentence
    of one reply must carry the same value so the add-on can discard
    the rest of a reply after a barge-in. None/"" means ungrouped.
    Overlong or whitespace/control-bearing values are rejected
    instead of truncated (truncation could merge two groups).
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise StorageError("invalid in_reply_to")
    text = str(value)
    if len(text) > MAX_IN_REPLY_TO_CHARS or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
            for ch in text):
        raise StorageError("invalid in_reply_to")
    return text


def sanitize_user_id(value: object) -> str | None:
    """Discord user id as a digit string, or None if not plausible.

    Display names are mutable and can collide, so consumers key
    speakers by user_id; anything that is not a snowflake-like digit
    string is dropped instead of stored.
    """
    if isinstance(value, bool):
        return None
    text = str(value).strip() if value is not None else ""
    if text.isdigit() and 0 < len(text) <= 20 and int(text) > 0:
        return text
    return None


def sanitize_user_ids(value: object) -> list[str]:
    """A de-duplicated list of valid user ids (event payloads)."""
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    for entry in value[:100]:
        uid = sanitize_user_id(entry)
        if uid is not None and uid not in result:
            result.append(uid)
    return result


def check_json_limits(value: object) -> None:
    """Reject deeply nested / oversized JSON values iteratively.

    Recursive ``json.dumps`` on attacker-controlled nesting raises
    RecursionError; walking with an explicit stack turns that into a
    clean StorageError before anything is stored or serialized.
    """
    nodes = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise StorageError("json payload has too many values")
        if depth > MAX_JSON_DEPTH:
            raise StorageError("json payload is nested too deeply")
        if isinstance(current, dict):
            for key, item in current.items():
                if not isinstance(key, str) or len(key) > 200:
                    raise StorageError("json key is too long")
                stack.append((item, depth + 1))
        elif isinstance(current, (list, tuple)):
            stack.extend((item, depth + 1) for item in current)
        elif isinstance(current, float):
            if not math.isfinite(current):
                raise StorageError("json number must be finite")
        elif isinstance(current, str):
            if len(current) > 4000:
                raise StorageError("json string is too long")
        elif current is None or isinstance(current, (bool, int)):
            pass
        else:
            raise StorageError("unsupported json value")


def _is_wav(data: bytes) -> bool:
    return len(data) >= 44 and data[0:4] == b"RIFF" and data[8:12] == b"WAVE"


# wav ヘッダー妥当性の範囲 (Python中継 relay/audio_decode.py と同一)。
# RIFF/WAVE のマジックだけでは、異常なチャンネル数・サンプルレート・
# 長さを申告する細工wavを保存して下流 (再生・文字起こし) で
# 巨大化させる余地が残るため、fmt/data チャンクまで検証する。
_WAV_MIN_RATE = 4000
_WAV_MAX_RATE = 192000
_WAV_MAX_CHANNELS = 8
_WAV_MAX_SECONDS = 300.0


def _validate_wav_header(data: bytes) -> None:
    """fmt/data チャンクを歩いて形式・長さの妥当性を確認する。

    対応形式は PCM (8/16/24/32bit) と float32 (WAVE_FORMAT_EXTENSIBLE
    の SubFormat がそのどちらかなら可)。チャンク宣言サイズが実データ
    を超えるもの、data が無い/空のもの、300秒を超えるものは弾く。
    """
    fmt = None
    data_bytes = None
    pos = 12
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = pos + 8
        if size > len(data) - body:
            raise StorageError("wav chunk is truncated")
        if chunk_id == b"fmt " and fmt is None:
            if size < 16:
                raise StorageError("wav fmt chunk is too small")
            audio_format = int.from_bytes(data[body:body + 2], "little")
            if audio_format == 0xFFFE and size >= 40:
                # WAVE_FORMAT_EXTENSIBLE: SubFormat 先頭2バイトが実形式
                audio_format = int.from_bytes(
                    data[body + 24:body + 26], "little")
            fmt = (
                audio_format,
                int.from_bytes(data[body + 2:body + 4], "little"),
                int.from_bytes(data[body + 4:body + 8], "little"),
                int.from_bytes(data[body + 14:body + 16], "little"),
            )
        elif chunk_id == b"data" and data_bytes is None:
            data_bytes = size
        pos = body + size + (size & 1)
    if fmt is None:
        raise StorageError("wav fmt chunk is missing")
    if data_bytes is None:
        raise StorageError("wav data chunk is missing")
    audio_format, channels, rate, bits = fmt
    if audio_format == 3:
        if bits != 32:
            raise StorageError("float wav must be 32bit")
    elif audio_format != 1 or bits not in (8, 16, 24, 32):
        raise StorageError(
            f"unsupported wav format: format={audio_format} bits={bits}")
    if not (1 <= channels <= _WAV_MAX_CHANNELS):
        raise StorageError(f"invalid wav channel count: {channels}")
    if not (_WAV_MIN_RATE <= rate <= _WAV_MAX_RATE):
        raise StorageError(f"invalid wav sample rate: {rate}")
    frames = data_bytes // (channels * (bits // 8))
    if frames <= 0:
        raise StorageError("wav has no audio data")
    if frames / rate > _WAV_MAX_SECONDS:
        raise StorageError(
            f"wav is too long: {frames / rate:.0f}s "
            f"> {_WAV_MAX_SECONDS:.0f}s")


def _is_ogg_opus(data: bytes) -> bool:
    # Ogg container whose first page carries the OpusHead identification
    # header (rejects e.g. Ogg Vorbis).
    return data[0:4] == b"OggS" and b"OpusHead" in data[:128]


def validate_wav(data: bytes, max_bytes: int = MAX_FILE_BYTES) -> None:
    _check_size(data, max_bytes)
    if not _is_wav(data):
        raise StorageError("not a wav file")
    _validate_wav_header(data)


# extension -> content type for accepted reply audio
REPLY_FORMATS = {
    "wav": "audio/wav",
    "opus": "audio/opus",
    "ogg": "audio/ogg",
}


def detect_reply_format(
    data: bytes,
    filename: str | None = None,
    max_bytes: int = MAX_FILE_BYTES,
) -> tuple[str, str]:
    """Validate reply audio; returns (extension, content_type).

    Accepts wav and Ogg Opus. For Opus, a ``.ogg`` upload filename is
    preserved as ``.ogg``; anything else is stored as ``.opus``.
    """
    _check_size(data, max_bytes)
    if _is_wav(data):
        _validate_wav_header(data)
        return "wav", REPLY_FORMATS["wav"]
    if _is_ogg_opus(data):
        ext = "ogg" if (filename or "").lower().endswith(".ogg") else "opus"
        return ext, REPLY_FORMATS[ext]
    raise StorageError("not a wav or ogg opus file")


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class VoiceBridgeStore:
    """File + JSON index store for utterances, replies and events."""

    def __init__(
        self,
        base_dir: str | Path,
        max_items: int = MAX_ITEMS,
        max_age_seconds: float = MAX_AGE_SECONDS,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_event_bytes: int = MAX_EVENT_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
    ) -> None:
        self.base = Path(base_dir)
        self.max_items = max(1, int(max_items))
        self.max_age_seconds = max_age_seconds
        self.max_file_bytes = max_file_bytes
        self.max_event_bytes = max_event_bytes
        self.max_total_bytes = max(1, int(max_total_bytes))
        self._lock = threading.Lock()
        # Long-poll waiters: (kind, loop, event). Adds run in executor
        # threads while waiters live on the HA event loop, so waking
        # goes through loop.call_soon_threadsafe.
        self._waiters: list[
            tuple[str, asyncio.AbstractEventLoop, asyncio.Event]
        ] = []
        self._waiters_lock = threading.Lock()
        self._closed = False
        self.base.mkdir(parents=True, exist_ok=True)
        for kind in ("utterances", "replies"):
            (self.base / kind).mkdir(exist_ok=True)
        self._index_path = self.base / "index.json"
        self._index_backup_path = self.base / "index.json.bak"
        self._index, recovered = self._load()
        with self._lock:
            changed = recovered
            for kind in KINDS:
                changed = self._prune(kind) or changed
            changed = self._cleanup_orphans() or changed
            changed = self._enforce_total_limit() or changed
            self._cleanup_index_artifacts()
            if changed:
                # A full disk must not make the store unstartable;
                # the in-memory index is already repaired and the
                # next successful add rewrites it.
                self._save_best_effort()

    def close(self) -> None:
        """Mark closed and wake long-poll waiters (unload/removal)."""
        self._closed = True
        with self._waiters_lock:
            waiters = self._waiters
            self._waiters = []
        for _kind, loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def _check_open(self) -> None:
        if self._closed:
            raise StoreClosedError("voice_bridge store is closed")

    # -- index ---------------------------------------------------------
    def _scan_max_file_id(self) -> int:
        """Highest numeric id among stored audio files (0 if none)."""
        highest = 0
        for kind in ("utterances", "replies"):
            try:
                names = os.listdir(self.base / kind)
            except OSError:
                continue
            for name in names:
                match = _FILENAME_RE.match(name)
                if match:
                    value = int(match.group(1))
                    if value <= MAX_ID:
                        highest = max(highest, value)
        return highest

    @staticmethod
    def _valid_id(value: object) -> bool:
        return (
            isinstance(value, str)
            and value.isdigit()
            and len(value) <= 19
            and 0 < int(value) <= MAX_ID
        )

    @classmethod
    def _valid_item(cls, item: object) -> bool:
        if not isinstance(item, dict) or not cls._valid_id(item.get("id")):
            return False
        ts = item.get("ts")
        return (
            isinstance(ts, (int, float))
            and not isinstance(ts, bool)
            and math.isfinite(float(ts))
            and 0 <= float(ts) <= MAX_TS
        )

    def _normalize_item(self, item: dict) -> dict:
        """Repair fields a damaged index may be missing/mistyped.

        ``created_at`` in particular must exist: the public view used
        to raise KeyError for every listing when one stored item
        lacked it. Oversized strings/payloads are truncated/dropped
        so one damaged item cannot bloat every listing or re-save.
        """
        if not isinstance(item.get("created_at"), str) \
                or not item["created_at"] \
                or len(item["created_at"]) > 64:
            item["created_at"] = datetime.fromtimestamp(
                float(item["ts"]), timezone.utc).isoformat()
        filename = item.get("filename")
        if filename is not None and not (
                isinstance(filename, str)
                and _FILENAME_RE.match(filename)
                and filename.split(".")[0] == item["id"]):
            item.pop("filename", None)
        if item.get("content_type") not in (
                *REPLY_FORMATS.values(), "text/plain"):
            item.pop("content_type", None)
        if item.get("delivery") not in (None, "audio", "text"):
            item.pop("delivery", None)
        if "user_id" in item:
            item["user_id"] = sanitize_user_id(item["user_id"])
        for key, limit in (("name", 200), ("text", 2000), ("type", 100),
                           ("stt_engine", 100)):
            if key in item and item[key] is not None:
                item[key] = str(item[key])[:limit]
        # Idempotency keys / in_reply_to from a damaged index: keep
        # only values that pass today's validation, drop the rest
        # (a malformed stored key must never match a real retry).
        for key in ("client_id", "idempotency_key"):
            if key in item:
                try:
                    item[key] = validate_idempotency_key(item[key], key)
                except StorageError:
                    item[key] = None
                if item[key] is None:
                    item.pop(key, None)
        if "in_reply_to" in item:
            try:
                item["in_reply_to"] = validate_in_reply_to(
                    item["in_reply_to"])
            except StorageError:
                item["in_reply_to"] = None
        if "seconds" in item:
            item["seconds"] = sanitize_seconds(item["seconds"])
        payload = item.get("payload")
        if payload is not None:
            try:
                if not isinstance(payload, dict):
                    raise StorageError("payload is not an object")
                check_json_limits(payload)
                if len(json.dumps(payload, ensure_ascii=False,
                                  allow_nan=False).encode("utf-8")) \
                        > self.max_event_bytes:
                    raise StorageError("payload too large")
            except (StorageError, TypeError, ValueError, RecursionError):
                item.pop("payload", None)
        return item

    @staticmethod
    def _read_index_file(path: Path) -> dict:
        """Parse an index file with a hard size cap (no unbounded read)."""
        with open(path, "rb") as f:
            raw = f.read(MAX_INDEX_BYTES + 1)
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError("index file is too large")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("index is not an object")
        return data

    def _load(self) -> tuple[dict, bool]:
        """Load index.json, recovering instead of failing or reusing ids.

        Every save also writes index.json.bak. A corrupt/missing main
        index is restored from that backup first -- rebuilding empty
        used to rewind latest_id to 0 for event-only stores (no audio
        files to recover seq from), making consumers replay. Only if
        both copies are unreadable is the index rebuilt empty, with
        ``seq`` resuming above every id still on disk. Individual
        damaged values (huge ids, out-of-range ts, ...) are dropped
        per item/field instead of discarding the whole index.
        Returns (index, needs_save).
        """
        data: dict = {}
        needs_save = False
        loaded = False
        if self._index_path.is_file():
            try:
                data = self._read_index_file(self._index_path)
                loaded = True
            except (OSError, ValueError, RecursionError) as err:
                backup = self._index_path.with_name(
                    f"index.json.corrupt-{int(time.time())}-{os.getpid()}"
                )
                try:
                    self._index_path.replace(backup)
                except OSError:
                    backup = self._index_path  # type: ignore[assignment]
                _LOGGER.warning(
                    "voice_bridge index was unreadable (%s); moved to %s",
                    err, backup,
                )
                needs_save = True
        if not loaded and self._index_backup_path.is_file():
            try:
                data = self._read_index_file(self._index_backup_path)
                loaded = True
                needs_save = True
                _LOGGER.warning(
                    "voice_bridge index restored from index.json.bak")
            except (OSError, ValueError, RecursionError):
                pass
        index: dict = {"seq": 0, "high_water": {kind: 0 for kind in KINDS}}
        for kind in KINDS:
            index[kind] = []
        seq = data.get("seq", 0)
        if isinstance(seq, int) and not isinstance(seq, bool) \
                and 0 <= seq <= MAX_ID:
            index["seq"] = seq
        elif data:
            needs_save = True
        stored_high = data.get("high_water")
        if isinstance(stored_high, dict):
            for kind in KINDS:
                value = stored_high.get(kind)
                if isinstance(value, int) \
                        and not isinstance(value, bool) \
                        and 0 < value <= MAX_ID:
                    index["high_water"][kind] = value
        elif data:
            needs_save = True
        for kind in KINDS:
            items = data.get(kind)
            if not isinstance(items, list):
                if items is not None:
                    needs_save = True
                continue
            if len(items) > self.max_items * 4:
                # A real store never holds more than max_items; keep
                # only the newest tail of a bloated/damaged list.
                items = items[-self.max_items * 4:]
                needs_save = True
            by_id: dict[str, dict] = {}
            for item in items:
                if self._valid_item(item):
                    by_id[item["id"]] = self._normalize_item(item)
                else:
                    needs_save = True
            index[kind] = sorted(by_id.values(),
                                 key=lambda i: int(i["id"]))
        # Never reuse an id that a surviving item or file already has,
        # even if seq was lost/reset.
        highest = self._scan_max_file_id()
        for kind in KINDS:
            for item in index[kind]:
                highest = max(highest, int(item["id"]))
                index["high_water"][kind] = max(
                    index["high_water"][kind], int(item["id"]))
        index["seq"] = max(index["seq"], highest)
        # Migration / recovery: a kind with no surviving items may
        # still have had items pruned before high_water existed.
        # Flooring at seq keeps latest_id from rewinding to 0 (which
        # made consumers replay from the start); future ids are all
        # above seq, so nothing is skipped.
        for kind in KINDS:
            if not index[kind]:
                index["high_water"][kind] = max(
                    index["high_water"][kind], index["seq"])
        return index, needs_save

    def _cleanup_index_artifacts(self) -> None:
        """Bound index side-files: stale tmp files, old corrupt copies.

        Keeps only the newest index.json.corrupt-* (forensics) and
        removes interrupted-save temporaries, which otherwise pile up
        in the store directory forever. Single-instance store assumed
        (the config flow enforces one entry).
        """
        try:
            names = os.listdir(self.base)
        except OSError:
            return
        corrupt = []
        for name in names:
            if name == "index.tmp" or (
                    name.startswith(".index.json") and ".tmp-" in name):
                try:
                    (self.base / name).unlink(missing_ok=True)
                except OSError:
                    pass
            elif name.startswith("index.json.corrupt-"):
                corrupt.append(name)
        corrupt.sort()
        for name in corrupt[:-1]:
            try:
                (self.base / name).unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        tmp = path.with_name(
            f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            with open(tmp, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
            _fsync_dir(path.parent)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _save(self) -> None:
        payload = json.dumps(
            self._index, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        self._atomic_write(self._index_path, payload)
        try:
            # Same content, for corrupt-main recovery (see _load).
            self._atomic_write(self._index_backup_path, payload)
        except OSError:
            pass  # backup failure must not fail the save itself

    def _save_best_effort(self) -> None:
        """Save for prune/recovery paths: log, never raise.

        Read paths prune expired items; a full disk there must not
        turn listings/health into errors.
        """
        try:
            self._save()
        except OSError as err:
            _LOGGER.warning(
                "voice_bridge could not persist index (%s); "
                "continuing with the in-memory index", err)

    def _next_id(self, kind: str | None = None) -> str:
        if self._index["seq"] >= MAX_ID:
            raise StorageError("id space exhausted")
        self._index["seq"] += 1
        if kind in KINDS:
            self._index["high_water"][kind] = self._index["seq"]
        return str(self._index["seq"])

    # -- prune ---------------------------------------------------------
    def _prune(self, kind: str) -> bool:
        """Drop expired/overflow items. Returns True if anything changed."""
        items = self._index[kind]
        cutoff = time.time() - self.max_age_seconds
        kept = []
        changed = False
        for item in items:
            if item.get("ts", 0) < cutoff:
                self._unlink(kind, item["id"], item.get("filename"))
                changed = True
            else:
                kept.append(item)
        while len(kept) > self.max_items:
            old = kept.pop(0)
            self._unlink(kind, old["id"], old.get("filename"))
            changed = True
        self._index[kind] = kept
        return changed

    def _cleanup_orphans(self) -> bool:
        """Delete audio files the index does not reference.

        Covers crash/interrupted writes and corrupt-index recovery,
        which used to leave private audio on disk forever. Only the
        generated "<id>.<ext>" names (and our dot-temp files) are
        removed; unrelated files are left alone.
        """
        changed = False
        for kind in ("utterances", "replies"):
            referenced = {
                item.get("filename") or f"{item['id']}.wav"
                for item in self._index[kind]
            }
            try:
                existing = os.listdir(self.base / kind)
            except OSError:
                continue
            for name in existing:
                if name in referenced:
                    continue
                if _FILENAME_RE.match(name) \
                        or _TEMP_FILENAME_RE.match(name):
                    try:
                        (self.base / kind / name).unlink(missing_ok=True)
                        changed = True
                    except OSError:
                        pass
        return changed

    def _unlink(self, kind: str, item_id: str, filename: str | None = None) -> None:
        if kind == "events":
            return
        if filename and _FILENAME_RE.match(filename) \
                and filename.split(".")[0] == str(item_id):
            names = [filename]
        else:
            names = [f"{item_id}.{ext}" for ext in REPLY_FORMATS]
        for name in names:
            try:
                (self.base / kind / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _file_size(self, kind: str, item: dict) -> int:
        filename = item.get("filename") or f"{item['id']}.wav"
        if not _FILENAME_RE.match(str(filename)):
            return 0
        try:
            return (self.base / kind / filename).stat().st_size
        except OSError:
            return 0

    def _enforce_total_limit(self, exclude_id: str | None = None) -> bool:
        """Evict oldest audio until total size fits. Lock held.

        ``exclude_id`` protects the item just added. Returns True if
        anything was evicted.
        """
        sizes: dict[tuple[str, str], int] = {}
        total = 0
        for kind in ("utterances", "replies"):
            for item in self._index[kind]:
                size = self._file_size(kind, item)
                sizes[(kind, item["id"])] = size
                total += size
        changed = False
        while total > self.max_total_bytes:
            candidates = [
                (int(item["id"]), kind, item)
                for kind in ("utterances", "replies")
                for item in self._index[kind]
                if item["id"] != exclude_id
            ]
            if not candidates:
                break
            _id, kind, old = min(candidates)
            total -= sizes.pop((kind, old["id"]), 0)
            self._index[kind] = [
                i for i in self._index[kind] if i["id"] != old["id"]
            ]
            self._unlink(kind, old["id"], old.get("filename"))
            changed = True
        return changed

    # -- add -----------------------------------------------------------
    def _find_by_idempotency_key(
        self, kind: str, key: str | None
    ) -> dict | None:
        """Stored item for ``key`` in ``kind``, or None. Lock held.

        ``client_id`` (legacy) and ``idempotency_key`` are the same
        key space, so either stored spelling matches. Callers must
        prune first: an expired item must not be returned as the
        "existing" record of a retry.
        """
        if not key:
            return None
        for item in self._index[kind]:
            if key in (item.get("idempotency_key"),
                       item.get("client_id")):
                return item
        return None

    def _existing_for_key(
        self, kind: str, key: str | None
    ) -> dict | None:
        """Public view of the item already stored for ``key``.

        Prunes expired/overflow items before matching, so a retry
        after the original expired creates a fresh item instead of
        resurrecting the expired record. Checked before payload
        validation so a retry is answered with the stored record
        even if the re-sent payload would no longer validate.
        """
        if not key:
            return None
        self._check_open()
        with self._lock:
            if self._prune(kind):
                self._save_best_effort()
            existing = self._find_by_idempotency_key(kind, key)
            if existing is not None:
                return self._public(kind, existing)
        return None

    @staticmethod
    def _key_meta(key: str | None) -> dict:
        # Store both spellings: older builds dedupe on client_id
        # only, so a downgrade keeps recognising retries.
        if not key:
            return {}
        return {"client_id": key, "idempotency_key": key}

    def _add_file(
        self, kind: str, data: bytes, meta: dict, ext: str, content_type: str
    ) -> dict:
        self._check_open()
        if len(data) > self.max_total_bytes:
            raise StorageError("file exceeds total storage limit")
        with self._lock:
            # Prune before matching (see _existing_for_key); the
            # re-check under the lock closes the race with a
            # concurrent first post of the same key. A duplicate
            # returns without _notify, so no consumer re-plays it.
            if self._prune(kind):
                self._save_best_effort()
            existing = self._find_by_idempotency_key(
                kind, meta.get("idempotency_key"))
            if existing is not None:
                return self._public(kind, existing)
            item_id = self._next_id(kind)
            filename = f"{item_id}.{ext}"
            path = self.base / kind / filename
            try:
                with open(path, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as err:
                # Disk full etc.: no partial/unindexed file, and a
                # typed error the view maps to 507 (not a raw 500).
                self._unlink(kind, item_id, filename)
                raise StorageWriteError(
                    f"could not store audio file: {err}") from err
            item = {
                "id": item_id,
                "created_at": _now_iso(),
                "ts": time.time(),
                "filename": filename,
                "content_type": content_type,
                **meta,
            }
            self._index[kind].append(item)
            self._prune(kind)
            self._enforce_total_limit(exclude_id=item_id)
            try:
                self._save()
            except OSError as err:
                # Do not leave an unindexed (orphan) audio file behind.
                self._index[kind] = [
                    i for i in self._index[kind] if i["id"] != item_id
                ]
                self._unlink(kind, item_id, filename)
                raise StorageWriteError(
                    f"could not persist index: {err}") from err
            result = self._public(kind, item)
        self._notify(kind)
        return result

    def add_utterance(
        self,
        data: bytes,
        name: str,
        seconds: float,
        client_id: str | None = None,
        user_id: object = None,
        idempotency_key: str | None = None,
        filename: str | None = None,
    ) -> dict:
        key = resolve_idempotency_key(client_id, idempotency_key)
        existing = self._existing_for_key("utterances", key)
        if existing is not None:
            return existing
        # 発話はwavに加えてOgg Opus (圧縮送信) も受け付ける。
        ext, content_type = detect_reply_format(
            data, filename, self.max_file_bytes
        )
        meta: dict = {
            "name": str(name)[:200],
            "user_id": sanitize_user_id(user_id),
            "seconds": sanitize_seconds(seconds),
            **self._key_meta(key),
        }
        return self._add_file(
            "utterances", data, meta, ext, content_type
        )

    def add_utterance_text(
        self,
        text: str,
        name: str,
        seconds: float,
        client_id: str | None = None,
        user_id: object = None,
        idempotency_key: str | None = None,
        stt_engine: str | None = None,
    ) -> dict:
        """Store a transcript-only utterance (transcribed on HA side).

        No audio file: filename is None, delivery="text". The worker
        reads ``text`` from the listing and skips its own STT.
        """
        text = str(text or "").strip()
        if not text:
            raise StorageError("text utterance is empty")
        key = resolve_idempotency_key(client_id, idempotency_key)
        existing = self._existing_for_key("utterances", key)
        if existing is not None:
            return existing
        self._check_open()
        with self._lock:
            if self._prune("utterances"):
                self._save_best_effort()
            existing = self._find_by_idempotency_key("utterances", key)
            if existing is not None:
                return self._public("utterances", existing)
            item = {
                "id": self._next_id("utterances"),
                "created_at": _now_iso(),
                "ts": time.time(),
                "filename": None,
                "content_type": "text/plain",
                "delivery": "text",
                "text": text[:2000],
                "name": str(name)[:200],
                "user_id": sanitize_user_id(user_id),
                "seconds": sanitize_seconds(seconds),
                "stt_engine": str(stt_engine or "")[:100],
                **self._key_meta(key),
            }
            self._index["utterances"].append(item)
            self._prune("utterances")
            try:
                self._save()
            except OSError as err:
                self._index["utterances"] = [
                    i for i in self._index["utterances"]
                    if i["id"] != item["id"]
                ]
                raise StorageWriteError(
                    f"could not persist index: {err}") from err
            result = self._public("utterances", item)
        self._notify("utterances")
        return result

    def add_reply(
        self,
        data: bytes,
        text: str,
        in_reply_to: str | None,
        filename: str | None = None,
        client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        key = resolve_idempotency_key(client_id, idempotency_key)
        existing = self._existing_for_key("replies", key)
        if existing is not None:
            return existing
        ext, content_type = detect_reply_format(
            data, filename, self.max_file_bytes
        )
        meta: dict = {
            "text": str(text)[:2000],
            "in_reply_to": validate_in_reply_to(in_reply_to),
            **self._key_meta(key),
        }
        return self._add_file("replies", data, meta, ext, content_type)

    def add_reply_text(
        self,
        text: str,
        in_reply_to: str | None,
        client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Store a text-only reply (synthesized on the HA side).

        No audio file: filename is None, delivery="text". The addon
        reads ``text`` from the listing and synthesizes locally.
        """
        text = str(text or "").strip()
        if not text:
            raise StorageError("text reply is empty")
        key = resolve_idempotency_key(client_id, idempotency_key)
        existing = self._existing_for_key("replies", key)
        if existing is not None:
            return existing
        self._check_open()
        with self._lock:
            if self._prune("replies"):
                self._save_best_effort()
            existing = self._find_by_idempotency_key("replies", key)
            if existing is not None:
                return self._public("replies", existing)
            item = {
                "id": self._next_id("replies"),
                "created_at": _now_iso(),
                "ts": time.time(),
                "filename": None,
                "content_type": "text/plain",
                "delivery": "text",
                "text": text[:2000],
                "in_reply_to": validate_in_reply_to(in_reply_to),
                **self._key_meta(key),
            }
            self._index["replies"].append(item)
            self._prune("replies")
            try:
                self._save()
            except OSError as err:
                self._index["replies"] = [
                    i for i in self._index["replies"]
                    if i["id"] != item["id"]
                ]
                raise StorageWriteError(
                    f"could not persist index: {err}") from err
            result = self._public("replies", item)
        self._notify("replies")
        return result

    def add_event(
        self,
        event_type: str,
        payload: dict | None = None,
        client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        self._check_open()
        key = resolve_idempotency_key(client_id, idempotency_key)
        existing = self._existing_for_key("events", key)
        if existing is not None:
            return existing
        event_type = str(event_type)[:100]
        if payload is not None:
            if not isinstance(payload, dict):
                raise StorageError("event payload must be an object")
            check_json_limits(payload)
            payload = dict(payload)
            if "user_ids" in payload:
                payload["user_ids"] = sanitize_user_ids(payload["user_ids"])
            if "user_id" in payload:
                payload["user_id"] = sanitize_user_id(payload["user_id"])
            try:
                serialized = json.dumps(
                    payload, ensure_ascii=False, allow_nan=False
                )
            except (TypeError, ValueError, RecursionError) as err:
                raise StorageError("event payload is not valid JSON") from err
            if len(serialized.encode("utf-8")) > self.max_event_bytes:
                raise StorageError("event payload too large")
        with self._lock:
            if self._prune("events"):
                self._save_best_effort()
            existing = self._find_by_idempotency_key("events", key)
            if existing is not None:
                return self._public("events", existing)
            item = {
                "id": self._next_id("events"),
                "type": event_type,
                "created_at": _now_iso(),
                "ts": time.time(),
                **self._key_meta(key),
            }
            if payload:
                item["payload"] = payload
            self._index["events"].append(item)
            self._prune("events")
            try:
                self._save()
            except OSError as err:
                self._index["events"] = [
                    i for i in self._index["events"]
                    if i["id"] != item["id"]
                ]
                raise StorageWriteError(
                    f"could not persist index: {err}") from err
            result = self._public("events", item)
        self._notify("events")
        return result

    # -- long polling --------------------------------------------------
    def _notify(self, kind: str) -> None:
        """Wake long-poll waiters for ``kind`` (thread-safe, one-shot)."""
        with self._waiters_lock:
            waiters = [w for w in self._waiters if w[0] == kind]
            self._waiters = [w for w in self._waiters if w[0] != kind]
        for _kind, loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # loop already closed; waiter is gone

    async def wait_for_new(
        self, kind: str, after: str | None, wait_seconds: float
    ) -> tuple[list[dict], str]:
        """``list_after`` with long polling.

        Returns immediately when items newer than ``after`` exist.
        Otherwise waits up to ``wait_seconds`` (clamped to
        ``MAX_WAIT_SECONDS``) for a new item of this kind, returning
        as soon as one is added. ``after=None`` and non-positive
        waits keep the immediate ``list_after`` behaviour.
        """
        parse_after_id(after)  # garbage cursor: reject before waiting
        self._check_open()
        loop = asyncio.get_running_loop()
        wait = sanitize_seconds(wait_seconds)
        wait = min(wait, MAX_WAIT_SECONDS)
        if after is None or wait <= 0:
            return await loop.run_in_executor(
                None, self.list_after, kind, after
            )
        deadline = loop.time() + wait
        while True:
            event = asyncio.Event()
            waiter = (kind, loop, event)
            # Register before checking so an add racing the check
            # still wakes us instead of being missed until timeout.
            with self._waiters_lock:
                self._waiters.append(waiter)
            try:
                items, latest = await loop.run_in_executor(
                    None, self.list_after, kind, after
                )
                if items:
                    return items, latest
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return items, latest
                try:
                    await asyncio.wait_for(event.wait(), remaining)
                except asyncio.TimeoutError:
                    return await loop.run_in_executor(
                        None, self.list_after, kind, after
                    )
            finally:
                with self._waiters_lock:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)

    # -- read ----------------------------------------------------------
    @staticmethod
    def _public(kind: str, item: dict) -> dict:
        created_at = item.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            created_at = ""
        out = {"id": item["id"], "created_at": created_at}
        if kind == "utterances":
            out["name"] = str(item.get("name", ""))[:200]
            out["user_id"] = sanitize_user_id(item.get("user_id"))
            out["seconds"] = sanitize_seconds(item.get("seconds", 0))
            if item.get("delivery") == "text":
                out["delivery"] = "text"
                out["text"] = str(item.get("text", ""))[:2000]
                out["stt_engine"] = str(item.get("stt_engine", ""))[:100]
                out["filename"] = None
                out["content_type"] = "text/plain"
            else:
                out["delivery"] = "audio"
                out["filename"] = item.get("filename") or f"{item['id']}.wav"
                out["content_type"] = item.get("content_type") or "audio/wav"
        elif kind == "replies":
            out["text"] = str(item.get("text", ""))[:2000]
            out["in_reply_to"] = item.get("in_reply_to")
            if item.get("delivery") == "text":
                out["delivery"] = "text"
                out["filename"] = None
                out["content_type"] = "text/plain"
            else:
                out["delivery"] = "audio"
                # Items stored before opus support have no filename.
                out["filename"] = item.get("filename") or f"{item['id']}.wav"
                out["content_type"] = item.get("content_type") or "audio/wav"
        elif kind == "events":
            out["type"] = str(item.get("type", ""))[:100]
            if "payload" in item:
                out["payload"] = item["payload"]
        return out

    def latest_id(self, kind: str) -> str:
        """Newest id ever issued for ``kind`` (per-kind high water).

        Never rewinds to "0" just because every item was pruned:
        consumers use this as their cursor, and a rewind made them
        replay old items (or, for replies, re-play audio).
        """
        items = self._index[kind]
        latest = int(items[-1]["id"]) if items else 0
        return str(max(latest, self._index["high_water"].get(kind, 0)))

    def list_after(
        self, kind: str, after: str | None
    ) -> tuple[list[dict], str]:
        """Items newer than ``after`` plus the latest id.

        ``after=None`` returns an empty list with only the latest id, so
        a freshly started consumer does not react to old items.
        Reads do not rewrite index.json unless pruning actually
        removed something (long polling must not wear the disk).
        """
        after_num = parse_after_id(after)
        self._check_open()
        with self._lock:
            if self._prune(kind):
                self._save_best_effort()
            latest = self.latest_id(kind)
            if after_num is None:
                return [], latest
            items = [
                self._public(kind, item)
                for item in self._index[kind]
                if int(item["id"]) > after_num
            ]
            return items, latest

    def file_info(
        self, kind: str, item_id: str
    ) -> tuple[Path, str, str] | None:
        """(path, filename, content_type) for a stored file, or None.

        Expired items are pruned and reported as missing, matching the
        documented 24h retention.
        """
        if not item_id.isdigit():
            return None
        self._check_open()
        with self._lock:
            if self._prune(kind):
                self._save_best_effort()
            item = next(
                (i for i in self._index[kind] if i["id"] == item_id), None
            )
            if item is None or item.get("delivery") == "text":
                return None
            filename = item.get("filename") or f"{item_id}.wav"
            content_type = item.get("content_type") or "audio/wav"
            # Only ever serve the generated "<id>.<ext>" name.
            if Path(filename).name != filename or not filename.startswith(
                f"{item_id}."
            ):
                return None
            path = self.base / kind / filename
            if not path.is_file():
                return None
            return path, filename, content_type

    def file_path(self, kind: str, item_id: str) -> Path | None:
        info = self.file_info(kind, item_id)
        return info[0] if info else None

    def counts(self) -> dict:
        self._check_open()
        with self._lock:
            changed = False
            for kind in KINDS:
                changed = self._prune(kind) or changed
            if changed:
                self._save_best_effort()
            return {
                "utterances": len(self._index["utterances"]),
                "replies": len(self._index["replies"]),
                "events": len(self._index["events"]),
            }
