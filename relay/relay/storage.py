"""voice_bridge 互換ストア (HA統合 storage.py を流用、純Python)。

ID・形式・ロングポーリング仕様は HA統合版と同一。常駐運用向けに
以下を固めている:
- index.json は tmp 書き込み + fsync + 原子的 rename (+ディレクトリ fsync)
- index 破損時は退避コピーを残し、既存ファイル名から seq を復旧して
  ID 再利用を防ぐ (黙って seq=0 に戻さない)
- 読み取り (list_after 等) では変化があったときだけ index を書き直す
  (ロングポーリングのたびに書き直さない)
- 期限切れ (max_age) は一覧・ファイル取得・件数のいずれでも除外し、
  起動時に孤児ファイルも掃除する
- event ペイロード・名前・本文・秒数にサイズ/深さ/有限性の上限
- 保存先ディレクトリは 0700、音声/index ファイルは 0600 (POSIX)。
  発話・返答は会話そのものなので他ユーザーから読めないようにする
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ITEMS = 100
MAX_AGE_SECONDS = 24 * 60 * 60
MAX_WAIT_SECONDS = 30.0
KINDS = ("utterances", "replies", "events")
# event 1件の保存上限 (index 肥大化防止)。joined/left 程度なら十分。
MAX_EVENT_PAYLOAD_BYTES = 16 * 1024
MAX_EVENT_TYPE_LENGTH = 100
MAX_JSON_DEPTH = 20
MAX_JSON_NODES = 1000
MAX_NAME_LENGTH = 200
MAX_TEXT_LENGTH = 2000
MAX_SECONDS = 3600.0
# 音声の総容量上限。件数・1件上限だけだと 2種別x100件x10MiB=2GiB
# まで溜まるため、超過分は古い方から追い出す (件数上限と同じ輪番)。
MAX_TOTAL_BYTES = 512 * 1024 * 1024
# index.json は最大でも小さい項目300件程度 (event 16KiB上限)。
# これより大きいものは破損/細工として読み込まない (メモリ保護)。
MAX_INDEX_BYTES = 16 * 1024 * 1024
# IDは1から連番発行。保存値がこれを超えたら破損として扱う
# (巨大桁IDは int 変換で ValueError になり起動不能だった)。
MAX_ID = 10**18
# ts が [1970, 2100] の外なら破損 (1e308 は fromtimestamp が
# OverflowError になり起動不能だった)。
MAX_TS = 4102444800.0  # 2100-01-01 UTC
# 冪等キー (idempotency_key / Idempotency-Key / 旧名 client_id は
# 同じキー空間。HA統合・Android版と同一契約): 1〜128文字の
# [A-Za-z0-9._~:-]。形式不正は切り詰め/破棄せず StorageError (400)。
# 切り詰めると別キーが衝突し、破棄すると安全な再送が重複になる。
MAX_IDEMPOTENCY_KEY_CHARS = 128
# fullmatch 専用: "$" だと末尾改行がすり抜ける。
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._~:-]+")

_FILENAME_RE = re.compile(r"^(\d{1,19})\.(wav|opus|ogg)$")
# 音声の原子的書き込み用一時名 ".<id>.<ext>.tmp-<pid>-<tid>"。
# orphan掃除は自前生成名だけを消す (任意のドットファイル
# .gitkeep 等は消さない)。
_TEMP_FILENAME_RE = re.compile(
    r"^\.\d{1,19}\.(?:wav|opus|ogg)\.tmp-\d+-\d+$")
# index 項目として信用するキーだけ。これ以外 (未知キー) は読み込み時に
# 除去する: 未知キーの値に NaN/Infinity や深いネストが入っていると
# _save の json.dumps(allow_nan=False) が ValueError で落ち、保存の
# たびに失敗し続けるため。
_ITEM_KEYS = frozenset({
    "id", "created_at", "ts", "filename", "content_type",
    "name", "user_id", "seconds", "text", "in_reply_to",
    "type", "payload", "client_id", "idempotency_key",
})


class StorageError(ValueError):
    """Raised for invalid uploads."""


class StorageWriteError(StorageError):
    """保存失敗 (ディスク不足・権限等)。APIは 507 に変換する。

    生の OSError を漏らすとハンドラスレッドが落ちて接続が切れる。
    """


def validate_idempotency_key(
        value: object, field: str = "idempotency_key") -> str | None:
    """冪等キーの検証。None/"" は「キーなし」。

    1〜128文字の ``[A-Za-z0-9._~:-]`` のみ (数値JSONは文字列化)。
    長すぎる・空白/制御/非ASCIIを含む・文字列でも数値でもない
    (bool含む) ものは StorageError。HA統合 storage.py と同一。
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


def parse_after_id(after: object) -> int | None:
    """``after`` カーソルの検証。None は「最新IDのみ」。

    数値IDでない値は 0 へ黙って落とさず拒否する (旧実装は
    ``after=garbage`` で全件返していた)。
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
    """ロングポーリング ``wait`` の検証。空は待ちなし。

    非数値・負数・非有限は黙って0にせず拒否する。上限超は丸める。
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_size(data: bytes, max_bytes: int) -> None:
    if not data:
        raise StorageError("empty file")
    if len(data) > max_bytes:
        raise StorageError("file too large")


def _is_wav(data: bytes) -> bool:
    return len(data) >= 44 and data[0:4] == b"RIFF" and data[8:12] == b"WAVE"


def _is_ogg_opus(data: bytes) -> bool:
    # Ogg container whose first page carries the OpusHead identification
    # header (rejects e.g. Ogg Vorbis).
    return data[0:4] == b"OggS" and b"OpusHead" in data[:128]


def validate_wav(data: bytes, max_bytes: int = MAX_FILE_BYTES) -> None:
    _check_size(data, max_bytes)
    if not _is_wav(data):
        raise StorageError("not a wav file")
    # サンプルレート等の妥当性 (細工wavの保存・下流OOM防止)
    from .audio_decode import AudioDecodeError, validate_wav_header

    try:
        validate_wav_header(data)
    except AudioDecodeError as e:
        raise StorageError(str(e)) from e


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
    mp3 等は受け付けない (400)。
    """
    _check_size(data, max_bytes)
    if _is_wav(data):
        validate_wav(data, max_bytes)
        return "wav", REPLY_FORMATS["wav"]
    if _is_ogg_opus(data):
        ext = "ogg" if (filename or "").lower().endswith(".ogg") else "opus"
        return ext, REPLY_FORMATS[ext]
    raise StorageError("not a wav or ogg opus file")


def check_json_limits(value, *, max_depth: int = MAX_JSON_DEPTH,
                      max_nodes: int = MAX_JSON_NODES) -> None:
    """JSON値の深さ・ノード数・有限性を反復走査で検証する。

    深いネストで RecursionError / スタック枯渇を起こさないよう
    再帰を使わない。NaN/Infinity (不正JSONになる) も弾く。
    """
    nodes = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            raise StorageError("json payload has too many values")
        if depth > max_depth:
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


def sanitize_seconds(value) -> float:
    try:
        seconds = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(seconds):
        return 0.0
    return max(0.0, min(seconds, MAX_SECONDS))


def sanitize_user_id(value) -> str | None:
    """Discord ユーザーIDを数字文字列として検証する (不正なら None)。

    表示名は変更可能で衝突もするため、話者の同定は user_id で行う。
    snowflake らしくない値は保存しない。
    """
    if isinstance(value, bool):
        return None
    text = str(value).strip() if value is not None else ""
    if text.isdigit() and 0 < len(text) <= 20 and int(text) > 0:
        return text
    return None


def sanitize_user_ids(value) -> list[str]:
    """有効なユーザーIDだけの重複なしリスト (event ペイロード用)。"""
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    for entry in value[:100]:
        uid = sanitize_user_id(entry)
        if uid is not None and uid not in result:
            result.append(uid)
    return result


def _fsync_dir(path: Path) -> None:
    """ディレクトリ自体を fsync して rename を永続化する (可能な環境のみ)。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # Windows 等では不可。ファイル側 fsync は実施済み
    finally:
        os.close(fd)


def _chmod_private(path: Path, mode: int) -> None:
    """POSIXで権限を絞る (失敗しても保存自体は止めない)。"""
    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 既存ディレクトリ (旧版が 0755 で作った等) も絞る
    _chmod_private(path, 0o700)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        # 作成時点から 0600 (umask 次第で一瞬でも他ユーザー可読に
        # ならないよう open の mode で指定し、残骸再利用時も fchmod)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        if os.name == "posix":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class VoiceBridgeStore:
    """File + JSON index store for utterances, replies and events."""

    def __init__(
        self,
        base_dir: str | Path,
        max_items: int = MAX_ITEMS,
        max_age_seconds: float = MAX_AGE_SECONDS,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
    ) -> None:
        self.base = Path(base_dir)
        self.max_items = max(1, int(max_items))
        self.max_age_seconds = float(max_age_seconds)
        self.max_file_bytes = int(max_file_bytes)
        self.max_total_bytes = max(1, int(max_total_bytes))
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        # Long-poll waiters: (kind, loop, event). Adds may run in other
        # threads while waiters live on the bot event loop, so waking
        # goes through loop.call_soon_threadsafe.
        self._waiters: list[
            tuple[str, asyncio.AbstractEventLoop, asyncio.Event]
        ] = []
        self._waiters_lock = threading.Lock()
        _ensure_private_dir(self.base)
        for kind in ("utterances", "replies"):
            _ensure_private_dir(self.base / kind)
        # 既存ファイル (旧版が緩い権限で書いた音声/index) も絞る
        for name in ("index.json", "index.json.bak"):
            if (self.base / name).is_file():
                _chmod_private(self.base / name, 0o600)
        for kind in ("utterances", "replies"):
            try:
                entries = list((self.base / kind).iterdir())
            except OSError:
                continue
            for entry in entries:
                if _FILENAME_RE.match(entry.name) and entry.is_file():
                    _chmod_private(entry, 0o600)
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
                # ディスク不足でも起動不能にしない (メモリ上の
                # index は復旧済み。次回の保存成功で書き直る)
                self._save_best_effort()

    # -- index ---------------------------------------------------------
    def _scan_max_file_id(self) -> int:
        """既存音声ファイル名から最大IDを読む (seq復旧用)。"""
        max_id = 0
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
                        max_id = max(max_id, value)
        return max_id

    @staticmethod
    def _valid_id(value) -> bool:
        return (
            isinstance(value, str)
            and value.isdigit()
            and len(value) <= 19
            and 0 < int(value) <= MAX_ID
        )

    @classmethod
    def _valid_item(cls, item) -> bool:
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
        """破損 index の欠落・型違い・巨大値を補修/切り捨てる。

        未知キーは除去する (値が NaN/Infinity 等でも保存時に
        落ちないように。既知キーは下で個別に正規化する)。
        """
        for key in [k for k in item if k not in _ITEM_KEYS]:
            del item[key]
        if not isinstance(item.get("created_at"), str) \
                or not item["created_at"] \
                or len(item["created_at"]) > 64:
            item["created_at"] = datetime.fromtimestamp(
                float(item["ts"]), timezone.utc).isoformat()
        if "user_id" in item:
            item["user_id"] = sanitize_user_id(item["user_id"])
        if item.get("content_type") not in REPLY_FORMATS.values():
            item.pop("content_type", None)
        # filename は自前生成形式のみ信用する (パストラバーサル防止)
        filename = item.get("filename")
        if filename is not None and not (
                isinstance(filename, str)
                and _FILENAME_RE.match(filename)
                and filename.split(".")[0] == item["id"]):
            item.pop("filename", None)
        for key, limit in (("name", MAX_NAME_LENGTH),
                           ("text", MAX_TEXT_LENGTH),
                           ("type", MAX_EVENT_TYPE_LENGTH),
                           ("in_reply_to", 32)):
            if key in item and item[key] is not None:
                item[key] = str(item[key])[:limit]
        # 破損 index の冪等キー: 現行検証を通るものだけ残す
        # (形式不正な保存キーが実在の再送に一致してはいけない)。
        for key in ("client_id", "idempotency_key"):
            if key in item:
                try:
                    item[key] = validate_idempotency_key(item[key], key)
                except StorageError:
                    item[key] = None
                if item[key] is None:
                    item.pop(key, None)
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
                        > MAX_EVENT_PAYLOAD_BYTES:
                    raise StorageError("payload too large")
            except (StorageError, TypeError, ValueError, RecursionError):
                item.pop("payload", None)
        return item

    @staticmethod
    def _read_index_file(path: Path) -> dict:
        """サイズ上限付きで index を読む (無制限読み込み防止)。"""
        with open(path, "rb") as f:
            raw = f.read(MAX_INDEX_BYTES + 1)
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError("index file is too large")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("index is not an object")
        return data

    def _load(self) -> tuple[dict, bool]:
        """index を読み、(index, 書き直しが必要か) を返す。

        本体破損/欠落時は index.json.bak から復旧する (eventだけの
        場合も seq/latest_id を 0 へ巻き戻さない)。両方読めない
        ときだけ空から復旧し、seq は既存ファイル名・残存項目の
        最大ID以上に保ってID再利用を防ぐ。巨大ID・範囲外ts等の
        個別の破損値は、その項目/項目だけ落として起動を続ける。
        """
        data: dict = {}
        needs_save = False
        loaded = False
        if self._index_path.is_file():
            try:
                data = self._read_index_file(self._index_path)
                loaded = True
            except (OSError, ValueError, RecursionError) as e:
                backup = self._index_path.with_name(
                    f"index.json.corrupt-{int(time.time())}-{os.getpid()}")
                try:
                    os.replace(self._index_path, backup)
                    print(f"[relay] index.json が破損していたため "
                          f"{backup.name} へ退避して復旧します: {e}",
                          flush=True)
                except OSError:
                    print(f"[relay] index.json が破損しています "
                          f"(退避も失敗): {e}", flush=True)
                needs_save = True
        if not loaded and self._index_backup_path.is_file():
            try:
                data = self._read_index_file(self._index_backup_path)
                loaded = True
                needs_save = True
                print("[relay] index.json.bak から復旧しました",
                      flush=True)
            except (OSError, ValueError, RecursionError):
                pass
        index: dict = {"seq": 0, "high_water": {kind: 0 for kind in KINDS},
                       **{kind: [] for kind in KINDS}}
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
                if isinstance(value, int) and not isinstance(value, bool) \
                        and 0 < value <= MAX_ID:
                    index["high_water"][kind] = value
        elif data:
            needs_save = True  # high_water 無しの旧 index は移行して保存
        for kind in KINDS:
            items = data.get(kind)
            if not isinstance(items, list):
                if items is not None:
                    needs_save = True
                continue
            if len(items) > self.max_items * 4:
                items = items[-self.max_items * 4:]
                needs_save = True
            by_id: dict[str, dict] = {}
            for item in items:
                if self._valid_item(item):
                    if any(k not in _ITEM_KEYS for k in item):
                        needs_save = True  # 未知キー除去をディスクへも反映
                    by_id[item["id"]] = self._normalize_item(item)
                else:
                    needs_save = True
            index[kind] = sorted(by_id.values(),
                                 key=lambda i: int(i["id"]))
            for item in index[kind]:
                index["seq"] = max(index["seq"], int(item["id"]))
                index["high_water"][kind] = max(
                    index["high_water"][kind], int(item["id"]))
        scanned = self._scan_max_file_id()
        if scanned > index["seq"]:
            index["seq"] = scanned
            needs_save = True
        # 移行/復旧時: 項目が残っていない種別でも、過去に発行したIDが
        # ありうる。latest_id が 0 へ巻き戻ると消費側が再再生する
        # ため seq を下限にする (今後のIDは全て seq より大きい)。
        for kind in KINDS:
            if not index[kind] and index["high_water"][kind] < index["seq"]:
                index["high_water"][kind] = index["seq"]
                needs_save = True
        return index, needs_save

    def _cleanup_index_artifacts(self) -> None:
        """index 付随ファイルの掃除: 書きかけ tmp と古い破損退避。

        corrupt 退避は最新1件だけ残す (調査用)。放置すると保存先に
        無制限に溜まる。単一プロセス運用前提。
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

    def _save(self) -> None:
        """index を fsync 付きで原子的に書き直す。呼び出し側で lock 保持。

        破損復旧用に直前の正常コピー (index.json.bak) も同じ内容で保つ。
        書き直しは変化があったときだけなので、読み取り頻度には影響しない。
        """
        payload = json.dumps(
            self._index, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        _atomic_write_bytes(self._index_path, payload)
        try:
            _atomic_write_bytes(self._index_backup_path, payload)
        except OSError:
            pass  # バックアップ失敗で本体保存を失敗扱いにしない

    def _save_best_effort(self) -> None:
        """掃除・復旧経路の保存: 失敗しても読み取りを落とさない。"""
        try:
            self._save()
        except (OSError, ValueError) as e:
            # ValueError は allow_nan=False 違反等。掃除・復旧経路では
            # 読み取りを落とさず、次回の保存成功で書き直す
            print(f"[relay] index を保存できませんでした ({e})。"
                  "メモリ上の index で続行します", flush=True)

    def _next_id(self, kind: str | None = None) -> str:
        if self._index["seq"] >= MAX_ID:
            raise StorageError("id space exhausted")
        self._index["seq"] += 1
        if kind in KINDS:
            self._index["high_water"][kind] = self._index["seq"]
        return str(self._index["seq"])

    # -- prune ---------------------------------------------------------
    def _prune(self, kind: str) -> bool:
        """期限切れ・件数超過を除く。変化があれば True。lock 保持前提。"""
        items = self._index[kind]
        cutoff = time.time() - self.max_age_seconds
        kept = []
        changed = False
        for item in items:
            if float(item.get("ts", 0)) < cutoff:
                self._unlink(kind, item["id"], item.get("filename"))
                changed = True
            else:
                kept.append(item)
        while len(kept) > self.max_items:
            old = kept.pop(0)
            self._unlink(kind, old["id"], old.get("filename"))
            changed = True
        if changed:
            self._index[kind] = kept
        return changed

    def _prune_and_save(self, kind: str) -> None:
        if self._prune(kind):
            self._save_best_effort()

    def _cleanup_orphans(self) -> bool:
        """index に無い音声ファイル (破損復旧時・書きかけ) を掃除する。"""
        referenced: dict[str, set[str]] = {
            kind: {
                item.get("filename") or f"{item['id']}.wav"
                for item in self._index[kind]
            }
            for kind in ("utterances", "replies")
        }
        changed = False
        for kind, names in referenced.items():
            try:
                existing = os.listdir(self.base / kind)
            except OSError:
                continue
            for name in existing:
                if name in names:
                    continue
                if _FILENAME_RE.match(name) \
                        or _TEMP_FILENAME_RE.match(name):
                    try:
                        (self.base / kind / name).unlink(missing_ok=True)
                        changed = True
                    except OSError:
                        pass  # 使用中 (Windows) 等。次回掃除に任せる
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
                pass  # 使用中 (Windows) 等。次回掃除に任せる

    def _file_size(self, kind: str, item: dict) -> int:
        filename = item.get("filename") or f"{item['id']}.wav"
        if not _FILENAME_RE.match(str(filename)):
            return 0
        try:
            return (self.base / kind / filename).stat().st_size
        except OSError:
            return 0

    def _enforce_total_limit(self, exclude_id: str | None = None) -> bool:
        """総容量超過分を古い音声から追い出す。lock保持前提。

        exclude_id は追加直後の項目を守る。変化があれば True。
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
    def _find_by_idempotency_key(self, kind: str,
                                 key: str | None) -> dict | None:
        """冪等性: 同じキーの再送は既存項目を返す (HA統合と同仕様)。

        client_id (旧名) と idempotency_key は同じキー空間なので、
        保存側のどちらの綴りでも一致する。呼び出し側は先に prune
        すること (期限切れ項目を既存として返さないため)。
        """
        if not key:
            return None
        for item in self._index[kind]:
            if key in (item.get("idempotency_key"),
                       item.get("client_id")):
                return item
        return None

    def _existing_for_key(self, kind: str,
                          key: str | None) -> dict | None:
        """キーに対応する保存済み項目の公開形、無ければ None。

        本文検証より先に判定する (再送本文が壊れていても既存を
        返す。HA統合・Android版と同一)。期限切れは先に掃除する。
        """
        if not key:
            return None
        with self._lock:
            pruned = self._prune(kind)
            existing = self._find_by_idempotency_key(kind, key)
            if existing is not None:
                if pruned:
                    self._save_best_effort()
                return self._public(kind, existing)
        return None

    @staticmethod
    def _key_meta(key: str | None) -> dict:
        # 両綴りで保存する: client_id しか見ない旧版へ戻しても
        # 再送を重複として認識できる (HA統合と同一)。
        if not key:
            return {}
        return {"client_id": key, "idempotency_key": key}

    def _add_file(
        self, kind: str, data: bytes, meta: dict, ext: str, content_type: str
    ) -> dict:
        if len(data) > self.max_total_bytes:
            raise StorageError("file exceeds total storage limit")
        with self._lock:
            # 期限切れを先に掃除する: 掃除前の重複判定だと、期限切れ
            # 項目を「既存」として返してしまい再送が再生されない
            pruned = self._prune(kind)
            existing = self._find_by_idempotency_key(
                kind, meta.get("idempotency_key"))
            if existing is not None:
                if pruned:
                    self._save_best_effort()
                return self._public(kind, existing)
            item_id = self._next_id(kind)
            filename = f"{item_id}.{ext}"
            path = self.base / kind / filename
            try:
                _atomic_write_bytes(path, data)
            except OSError as e:
                # ディスク不足等: 部分ファイル/孤児を残さず型付き
                # エラーにする (APIは507、生OSErrorで落とさない)
                self._unlink(kind, item_id, filename)
                raise StorageWriteError(
                    f"could not store audio file: {e}") from e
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
            except OSError as e:
                # index に残せなかったファイルは孤児化させず巻き戻す
                self._index[kind] = [
                    i for i in self._index[kind] if i["id"] != item_id
                ]
                self._unlink(kind, item_id, filename)
                raise StorageWriteError(
                    f"could not persist index: {e}") from e
            result = self._public(kind, item)
            self._changed.notify_all()
        self._notify(kind)
        return result

    def add_utterance(self, data: bytes, name: str, seconds: float,
                      client_id: str | None = None,
                      user_id=None, filename: str | None = None) -> dict:
        key = validate_idempotency_key(client_id, "client_id")
        existing = self._existing_for_key("utterances", key)
        if existing is not None:
            return existing
        # 発話はwavに加えてOgg Opus (圧縮送信) も受け付ける。
        # 形式はマジックバイト判定 (detect_reply_formatと共通)。
        ext, content_type = detect_reply_format(
            data, filename, self.max_file_bytes)
        meta: dict = {"name": str(name or "")[:MAX_NAME_LENGTH],
                      "user_id": sanitize_user_id(user_id),
                      "seconds": sanitize_seconds(seconds),
                      **self._key_meta(key)}
        return self._add_file(
            "utterances", data, meta, ext, content_type)

    def add_reply(
        self,
        data: bytes,
        text: str,
        in_reply_to: str | None,
        filename: str | None = None,
        client_id: str | None = None,
    ) -> dict:
        key = validate_idempotency_key(client_id, "client_id")
        existing = self._existing_for_key("replies", key)
        if existing is not None:
            return existing
        ext, content_type = detect_reply_format(
            data, filename, self.max_file_bytes
        )
        meta: dict = {
            "text": str(text or "")[:MAX_TEXT_LENGTH],
            "in_reply_to": (str(in_reply_to)[:32]
                            if in_reply_to is not None else None),
            **self._key_meta(key),
        }
        return self._add_file("replies", data, meta, ext, content_type)

    def add_event(self, event_type: str, payload: dict | None = None,
                  client_id: str | None = None) -> dict:
        key = validate_idempotency_key(client_id, "client_id")
        existing = self._existing_for_key("events", key)
        if existing is not None:
            return existing
        event_type = str(event_type or "")[:MAX_EVENT_TYPE_LENGTH]
        if not event_type:
            raise StorageError("type is required")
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
                encoded = json.dumps(
                    payload, ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
            except (TypeError, ValueError, RecursionError) as e:
                raise StorageError(f"event payload is not valid json: {e}")
            if len(encoded) > MAX_EVENT_PAYLOAD_BYTES:
                raise StorageError("event payload too large")
        with self._lock:
            pruned = self._prune("events")  # 期限切れは重複として返さない
            existing = self._find_by_idempotency_key("events", key)
            if existing is not None:
                if pruned:
                    self._save_best_effort()
                return self._public("events", existing)
            item = {
                "id": self._next_id("events"),
                "type": event_type,
                "created_at": _now_iso(),
                "ts": time.time(),
            }
            if payload:
                item["payload"] = payload
            item.update(self._key_meta(key))
            self._index["events"].append(item)
            self._prune("events")
            try:
                self._save()
            except OSError as e:
                self._index["events"] = [
                    i for i in self._index["events"] if i["id"] != item["id"]
                ]
                raise StorageWriteError(
                    f"could not persist index: {e}") from e
            result = self._public("events", item)
            self._changed.notify_all()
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
        """``list_after`` with long polling (asyncio 版)。

        ``after=None`` and non-positive waits keep the immediate
        ``list_after`` behaviour.
        """
        parse_after_id(after)  # 不正カーソルは待たずに拒否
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

    def wait_for_new_thread(
        self, kind: str, after: str | None, wait_seconds: float
    ) -> tuple[list[dict], str]:
        """``list_after`` with long polling (スレッド版、HTTPハンドラ用)。

        Condition で待つため、ポーリング間隔の index 書き直しは起きない。
        """
        parse_after_id(after)
        wait = min(sanitize_seconds(wait_seconds), MAX_WAIT_SECONDS)
        if after is None or wait <= 0:
            return self.list_after(kind, after)
        deadline = time.monotonic() + wait
        with self._changed:
            while True:
                items, latest = self._list_after_locked(kind, after)
                if items:
                    return items, latest
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return items, latest
                self._changed.wait(timeout=remaining)

    # -- read ----------------------------------------------------------
    @staticmethod
    def _public(kind: str, item: dict) -> dict:
        created_at = item.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            created_at = ""
        out = {"id": item["id"], "created_at": created_at}
        if kind == "utterances":
            out["name"] = str(item.get("name", ""))[:MAX_NAME_LENGTH]
            out["user_id"] = sanitize_user_id(item.get("user_id"))
            out["seconds"] = sanitize_seconds(item.get("seconds", 0))
            out["filename"] = item.get("filename") or f"{item['id']}.wav"
            out["content_type"] = item.get("content_type") or "audio/wav"
        elif kind == "replies":
            out["text"] = str(item.get("text", ""))[:MAX_TEXT_LENGTH]
            out["in_reply_to"] = item.get("in_reply_to")
            # Items stored before opus support have no filename recorded.
            out["filename"] = item.get("filename") or f"{item['id']}.wav"
            out["content_type"] = item.get("content_type") or "audio/wav"
        elif kind == "events":
            out["type"] = item.get("type", "")
            if "payload" in item:
                out["payload"] = item["payload"]
        return out

    def _latest_id_locked(self, kind: str) -> str:
        # 種別ごとの高水位。全件期限切れ/掃除後も 0 へ巻き戻さない
        # (消費側カーソルの巻き戻り = 古い返答の再再生を防ぐ)。
        items = self._index[kind]
        latest = int(items[-1]["id"]) if items else 0
        return str(max(latest, self._index["high_water"].get(kind, 0)))

    def latest_id(self, kind: str) -> str:
        with self._lock:
            self._prune_and_save(kind)
            return self._latest_id_locked(kind)

    def _list_after_locked(
        self, kind: str, after: str | None
    ) -> tuple[list[dict], str]:
        after_num = parse_after_id(after)
        self._prune_and_save(kind)
        latest = self._latest_id_locked(kind)
        if after_num is None:
            return [], latest
        items = [
            self._public(kind, item)
            for item in self._index[kind]
            if int(item["id"]) > after_num
        ]
        return items, latest

    def list_after(
        self, kind: str, after: str | None
    ) -> tuple[list[dict], str]:
        """Items newer than ``after`` plus the latest id.

        ``after=None`` returns an empty list with only the latest id, so
        a freshly started consumer does not react to old items.
        期限切れの掃除で変化があったときだけ index を書き直す。
        """
        with self._lock:
            return self._list_after_locked(kind, after)

    def file_info(
        self, kind: str, item_id: str
    ) -> tuple[Path, str, str] | None:
        """(path, filename, content_type) for a stored file, or None.

        期限切れ項目は返さない (README の自動削除どおり)。
        """
        if not str(item_id).isdigit():
            return None
        with self._lock:
            self._prune_and_save(kind)
            item = next(
                (i for i in self._index[kind] if i["id"] == str(item_id)),
                None,
            )
            if item is None:
                return None
            filename = item.get("filename") or f"{item_id}.wav"
            if not _FILENAME_RE.match(filename):
                filename = f"{item_id}.wav"
            content_type = item.get("content_type") or "audio/wav"
            path = self.base / kind / filename
            if not path.is_file():
                return None
            return path, filename, content_type

    def read_file_bytes(
        self, kind: str, item_id: str
    ) -> tuple[bytes, str, str] | None:
        """(data, filename, content_type) を返す。無ければ None。

        lock 内でファイルを開いてから読むため、prune と競合しても
        FileNotFoundError にならない (開いた fd が実体を保持する)。
        """
        if not str(item_id).isdigit():
            return None
        with self._lock:
            self._prune_and_save(kind)
            item = next(
                (i for i in self._index[kind] if i["id"] == str(item_id)),
                None,
            )
            if item is None:
                return None
            filename = item.get("filename") or f"{item_id}.wav"
            if not _FILENAME_RE.match(filename):
                filename = f"{item_id}.wav"
            content_type = item.get("content_type") or "audio/wav"
            path = self.base / kind / filename
            try:
                handle = open(path, "rb")
            except OSError:
                return None
        with handle:
            try:
                return handle.read(), filename, content_type
            except OSError:
                return None

    def file_path(self, kind: str, item_id: str) -> Path | None:
        info = self.file_info(kind, item_id)
        return info[0] if info else None

    def counts(self) -> dict:
        with self._lock:
            changed = False
            for kind in KINDS:
                changed = self._prune(kind) or changed
            if changed:
                self._save_best_effort()
            return {kind: len(self._index[kind]) for kind in KINDS}
