"""voice_bridge 互換APIサーバー (標準ライブラリのみ、HA不要)。

HA統合 voice_bridge と同じ経路・形式を提供するので、VMワーカーは
接続先URLと Bearer トークンを切り替えるだけで中継へ接続できる:

  GET  /api/voice_bridge/health
  POST /api/voice_bridge/utterance   multipart file=wav/opus,name,seconds,user_id?
  GET  /api/voice_bridge/utterances?after=<id>&wait=<秒>
  GET  /api/voice_bridge/utterance/<id>
  POST /api/voice_bridge/reply       multipart file=wav|opus,text,in_reply_to?,
                                     idempotency_key?
  GET  /api/voice_bridge/replies?after=<id>&wait=<秒>
  GET  /api/voice_bridge/reply/<id>
  POST /api/voice_bridge/event       JSON {"type": "joined", ...}
  GET  /api/voice_bridge/events?after=<id>&wait=<秒>

/api を省いた /voice_bridge/... でも同じ応答を返す。
全経路で Authorization: Bearer <bridge_token> が必須 (health含む)。
トークンはログに出さない。wait は最大30秒のロングポーリング。

未認証DoS対策:
- 認証は本文を読む前に行い、401/413/429 等の早期応答では接続を閉じる
  (未読ボディが次リクエストとして解釈される keep-alive 汚染防止)
- 同時接続数 (スレッド数) に上限。超過は 503 で即時切断
- ソケットタイムアウト + 本文読み取り全体の期限 (slowloris 対策)
- TLSハンドシェイクも全体期限付き (滴下で接続枠を占有させない)
- chunked 転送の行長・チャンク数・合計サイズ・トレーラー行数に上限
  (トレーラー超過・不正は 400 + 切断。未読分が次リクエストとして
  解釈される keep-alive 汚染を防ぐ)
- 認証失敗はIPごとにレート制限 (一定回数で 429。成功しても失敗履歴は
  消えない: 同一IP共有時に正規接続で攻撃側の履歴を洗わせない)
- event 本文は専用の小さい上限、JSON深さ・ノード数上限
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .config import MIN_BRIDGE_TOKEN_LENGTH
from .storage import (
    MAX_EVENT_PAYLOAD_BYTES,
    MAX_FILE_BYTES,
    StorageError,
    StorageWriteError,
    VoiceBridgeStore,
    check_json_limits,
    parse_wait_seconds,
    sanitize_seconds,
    validate_idempotency_key,
)

MAX_BODY_BYTES = MAX_FILE_BYTES + 1024 * 1024  # multipart の付随分込み
MAX_EVENT_BODY_BYTES = MAX_EVENT_PAYLOAD_BYTES + 4096
MAX_CONNECTIONS = 32
REQUEST_READ_TIMEOUT_SECONDS = 10.0
# リクエスト行+ヘッダー全体の期限。ソケットタイムアウトだけでは
# 1バイトずつ滴下する slowloris が無期限に接続枠を占有できる。
HEADER_READ_DEADLINE_SECONDS = 15.0
# TLSハンドシェイク全体の期限。ソケットタイムアウトは無通信の
# 期限でしかなく、1バイトずつの滴下でリセットできてしまうため、
# ヘッダーと同様にウォッチドッグで全体期限を課す。
TLS_HANDSHAKE_DEADLINE_SECONDS = 15.0
BODY_READ_DEADLINE_SECONDS = 60.0
MAX_CHUNK_LINE_BYTES = 8192
MAX_CHUNKS = 100000
MAX_TRAILER_LINES = 32
MAX_MULTIPART_PARTS = 16
MAX_MULTIPART_HEADER_BYTES = 8192
MAX_FIELD_CHARS = 8192
AUTH_FAILURE_LIMIT = 10
AUTH_FAILURE_WINDOW_SECONDS = 60.0
AUTH_FAILURE_MAX_IPS = 4096

_LIST_KINDS = {"utterances": "utterances", "replies": "replies",
               "events": "events"}
_FILE_KINDS = {"utterance": "utterances", "reply": "replies"}


def parse_multipart(body: bytes, content_type: str):
    """multipart/form-data を (fields, file_bytes, filename) へ分解する。

    区切りは行頭の ``--boundary`` のみ。ファイル末尾が ``--`` でも
    切り詰めない (旧実装は末尾 ``--`` を剥がして2バイト欠けていた)。
    """
    match = re.search(r"boundary=([^;]+)", content_type or "")
    if not match:
        raise StorageError("multipart の boundary がありません")
    boundary = match.group(1).strip().strip('"')
    if not boundary or len(boundary) > 200:
        raise StorageError("multipart の boundary が不正です")
    try:
        boundary_bytes = boundary.encode("ascii")
    except UnicodeEncodeError:
        raise StorageError("multipart の boundary が不正です")
    delimiter = b"--" + boundary_bytes
    # 先頭パートは delimiter 開始、以降は CRLF + delimiter が区切り。
    # CRLF を区切り側に含めることで payload 末尾を一切剥がさない。
    segments = body.split(b"\r\n" + delimiter)
    if not segments or not segments[0].startswith(delimiter):
        raise StorageError("multipart の形式が不正です")
    segments[0] = segments[0][len(delimiter):]
    if len(segments) > MAX_MULTIPART_PARTS + 1:
        raise StorageError("multipart のパートが多すぎます")
    fields: dict[str, str] = {}
    file_bytes = b""
    filename: str | None = None
    for segment in segments:
        if segment in (b"", b"--", b"--\r\n") or segment.startswith(b"--"):
            continue  # 終端 (--boundary--) 以降
        if segment.startswith(b"\r\n"):
            segment = segment[2:]
        header_blob, sep, payload = segment.partition(b"\r\n\r\n")
        if not sep:
            continue
        if len(header_blob) > MAX_MULTIPART_HEADER_BYTES:
            raise StorageError("multipart のヘッダーが大きすぎます")
        headers = header_blob.decode("utf-8", "replace")
        name_match = re.search(r'name="([^"]*)"', headers)
        if not name_match:
            continue
        name = name_match.group(1)
        file_match = re.search(r'filename="([^"]*)"', headers)
        if name == "file":
            if file_bytes:
                raise StorageError("multiple file fields")
            filename = file_match.group(1) if file_match else None
            file_bytes = payload
        else:
            fields[name] = payload.decode("utf-8", "replace")[:MAX_FIELD_CHARS]
    if not file_bytes:
        raise StorageError("missing file field")
    return fields, file_bytes, filename


class _AuthFailureLimiter:
    """IPごとの認証失敗レート制限 (スライディングウィンドウ)。

    記録IP数が上限に達したら、期限切れを掃除し、それでも満杯なら
    最も古く失敗したIPを追い出して新規IPを必ず記録する。以前は
    満杯時に新規IPの失敗が記録されず、そのIPは無制限に推測できた。
    """

    def __init__(self, limit: int = AUTH_FAILURE_LIMIT,
                 window: float = AUTH_FAILURE_WINDOW_SECONDS,
                 max_ips: int = AUTH_FAILURE_MAX_IPS) -> None:
        self.limit = limit
        self.window = window
        self.max_ips = max(1, int(max_ips))
        # 挿入順 = 直近失敗順 (record_failure で末尾へ回す LRU)
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, ip: str, now: float) -> deque[float]:
        entries = self._failures.get(ip)
        if entries is None:
            entries = deque()
            self._failures[ip] = entries
        cutoff = now - self.window
        while entries and entries[0] < cutoff:
            entries.popleft()
        return entries

    def is_limited(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if ip not in self._failures:
                return False
            entries = self._prune(ip, now)
            if not entries:
                del self._failures[ip]
                return False
            return len(entries) >= self.limit

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            if ip not in self._failures:
                if len(self._failures) >= self.max_ips:
                    for old_ip in list(self._failures):
                        self._prune(old_ip, now)
                        if not self._failures[old_ip]:
                            del self._failures[old_ip]
                    while len(self._failures) >= self.max_ips:
                        # 制限中でない古いIPを優先して追い出す。
                        # 全IP制限中なら最古を追い出す (新規IP未記録
                        # より、古い制限が解ける方がまし)。
                        victim = next(
                            (old for old, entries
                             in self._failures.items()
                             if len(entries) < self.limit),
                            next(iter(self._failures)),
                        )
                        del self._failures[victim]
            entries = self._prune(ip, now)
            entries.append(now)
            self._failures[ip] = self._failures.pop(ip)  # LRU末尾へ

    def record_success(self, ip: str) -> None:
        """成功しても失敗履歴は消さない。

        NAT/プロキシ越しでは正規ワーカーと攻撃者が同一IPになりうる。
        成功でリセットすると、正規接続の合間に無制限に推測できて
        しまう。失敗はウィンドウ経過でのみ失効する。
        """
        return


def _handshake_with_deadline(request,
                             deadline_seconds: float | None = None) -> bool:
    """TLSハンドシェイクを全体期限付きで実施する。成功で True。

    ソケットタイムアウト (無通信期限) だけでは、期限未満の間隔で
    滴下されるとハンドシェイクが無期限に延び、接続枠を占有できる。
    期限でウォッチドッグがソケットを shutdown し、ハンドシェイクを
    エラーで終わらせる。
    """
    if deadline_seconds is None:
        deadline_seconds = TLS_HANDSHAKE_DEADLINE_SECONDS
    request.settimeout(deadline_seconds)
    lock = threading.Lock()
    done = False

    def expire() -> None:
        with lock:
            if done:
                return
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(deadline_seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        request.do_handshake()
        return True
    except (OSError, ssl.SSLError):
        return False
    finally:
        with lock:
            done = True
        timer.cancel()


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """同時接続数に上限を持つ ThreadingHTTPServer (IPv6対応)。"""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address, handler_class,
                 max_connections: int = MAX_CONNECTIONS) -> None:
        host = server_address[0]
        try:
            ip = ipaddress.ip_address(str(host).strip("[]"))
            self.address_family = (
                socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            )
            if ip.version == 6:
                server_address = (str(ip), server_address[1], 0, 0)
        except ValueError:
            infos = socket.getaddrinfo(
                host, server_address[1], type=socket.SOCK_STREAM)
            if not infos:
                raise OSError(f"待ち受けアドレスを解決できません: {host}")
            self.address_family = infos[0][0]
            server_address = infos[0][4]
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(server_address, handler_class)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            # :: 待ち受けでは IPv4 接続も受ける (bind前に設定が必要)
            try:
                self.socket.setsockopt(
                    socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
        super().server_bind()

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(2)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            if isinstance(request, ssl.SSLSocket):
                # TLSハンドシェイクの滴下でも枠を占有させない。
                # (do_handshake_on_connect=False で受け付け、全体
                # 期限付きでここで実施する)
                if not _handshake_with_deadline(request):
                    self.shutdown_request(request)
                    return
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


# リクエストログ: 成功 (2xx/3xx) は出さない。エラーも同一
# (メソッド, パス, ステータス) は60秒に1回までに抑え、抑制件数を
# 次回ログに添える (ポーリング・認証失敗の連打でログを溢れさせない)。
_LOG_INTERVAL_SECONDS = 60.0
_log_lock = threading.Lock()
_log_state: dict[tuple[str, str, int], list] = {}


_LOG_METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH",
                "OPTIONS"}
_LOG_PATHS = {
    "/voice_bridge/health", "/voice_bridge/utterance",
    "/voice_bridge/utterances", "/voice_bridge/reply",
    "/voice_bridge/replies", "/voice_bridge/event",
    "/voice_bridge/events",
}


def _log_path(path: str) -> str:
    """ログ用にパスを正規化する。

    生パスをキー/ログに使うと、認証失敗のたびにパスを変えるだけで
    抑制を回避してログを溢れさせられた (上限到達時の全消去でも
    再開する)。既知経路以外は1つのバケットへ寄せ、ID部分も伏せる。
    """
    clean = (path or "").split("?")[0]
    if clean.startswith("/api/"):
        clean = clean[len("/api"):]
    clean = clean.rstrip("/") or "/"
    if clean in _LOG_PATHS:
        return clean
    match = re.fullmatch(r"/voice_bridge/(utterance|reply)/[^/]+", clean)
    if match:
        return f"/voice_bridge/{match.group(1)}/<id>"
    return "/other"


def _request_log_line(method: str, path: str, status: int,
                      now: float | None = None) -> str | None:
    """出すべきログ行、または抑制するなら None。"""
    if status < 400:
        return None
    now = time.monotonic() if now is None else now
    method = method if method in _LOG_METHODS else "OTHER"
    path = _log_path(path)
    key = (method, path, status)
    with _log_lock:
        state = _log_state.get(key)
        if state is not None and now - state[0] < _LOG_INTERVAL_SECONDS:
            state[1] += 1
            return None
        suppressed = state[1] if state is not None else 0
        if len(_log_state) >= 256 and key not in _log_state:
            _log_state.clear()  # パス細工で無制限に増やさない
        _log_state[key] = [now, 0]
    suffix = f" (直近{int(_LOG_INTERVAL_SECONDS)}秒で他{suppressed}件抑制)" \
        if suppressed else ""
    return f"[relay-api] {method} {path} -> {status}{suffix}"


def _dedup_key(*candidates) -> str | None:
    """冪等キー/client_id の候補を1つの重複判定キーへまとめる。

    ワーカーは返答POSTに ``idempotency_key`` フィールドと
    ``Idempotency-Key`` ヘッダーの両方で同じキーを送る
    (``hybrid-<32桁hex>``)。受け側はそれを client_id と同じ
    キー空間で扱う (HA統合・Android版と同じ契約)。複数候補が
    異なる値ならどれを優先するか曖昧なため StorageError (400)。
    形式不正 (129文字超・空白/制御文字・非文字列) も
    validate_idempotency_key が 400 にする。空/None は「キーなし」。
    """
    key: str | None = None
    for candidate in candidates:
        text = validate_idempotency_key(candidate)
        if text is None:
            continue
        if key is not None and key != text:
            raise StorageError(
                "idempotency_key and client_id differ; "
                "send only one key")
        key = text
    return key


class _Handler(BaseHTTPRequestHandler):
    # 版数を Server ヘッダーで晒さない (応答では Server 自体を出さない。
    # 不正リクエストへの標準エラー応答でも版数は付かない)
    server_version = "DiscordVoiceRelay"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # StreamRequestHandler のソケットタイムアウト (slowloris 対策)。
    # ロングポーリング中は読み取りをしないため応答には影響しない。
    timeout = REQUEST_READ_TIMEOUT_SECONDS

    # ThreadingHTTPServer 側で差し込む
    store: VoiceBridgeStore
    bridge_token: str
    auth_limiter: _AuthFailureLimiter

    def log_message(self, fmt, *args):  # noqa: A003 - 標準の署名
        pass

    # -- ヘッダー全体期限 (slowloris 対策) --
    # handle_one_request はリクエスト行を、parse_request は
    # ヘッダーを読む。どちらも滴下でソケットタイムアウトを
    # リセットできるため、開始から全体期限で接続を切る
    # ウォッチドッグを張り、ヘッダー完了で解除する。
    _header_watchdog: threading.Timer | None = None
    _headers_done = True

    def _start_header_watchdog(self) -> None:
        self._headers_done = False

        def expire() -> None:
            if not self._headers_done:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        timer = threading.Timer(HEADER_READ_DEADLINE_SECONDS, expire)
        timer.daemon = True
        self._header_watchdog = timer
        timer.start()

    def _stop_header_watchdog(self) -> None:
        self._headers_done = True
        timer = self._header_watchdog
        self._header_watchdog = None
        if timer is not None:
            timer.cancel()

    def handle_one_request(self) -> None:
        self._start_header_watchdog()
        try:
            super().handle_one_request()
        finally:
            self._stop_header_watchdog()

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            # ヘッダー読み取り完了 (本文・ロングポーリングは対象外)
            self._stop_header_watchdog()

    @property
    def _client_ip(self) -> str:
        return str(self.client_address[0]) if self.client_address else "?"

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        # 非ASCIIヘッダーでも TypeError にしないよう bytes 同士で比較する。
        # http.server はヘッダーを latin-1 で復号するので元バイト列へ戻す。
        try:
            presented = token.strip().encode("latin-1")
        except UnicodeEncodeError:
            presented = token.strip().encode("utf-8", "replace")
        expected = self.bridge_token.encode("utf-8")
        return hmac.compare_digest(presented, expected)

    def _check_auth(self) -> bool:
        """認証確認。失敗時は 401/429 を送って False (本文は読まない)。"""
        if self.auth_limiter.is_limited(self._client_ip):
            self._json(429, {"error": "too many authentication failures"},
                       close=True,
                       extra_headers={"Retry-After":
                                      str(int(AUTH_FAILURE_WINDOW_SECONDS))})
            return False
        if self._authorized():
            self.auth_limiter.record_success(self._client_ip)
            return True
        self.auth_limiter.record_failure(self._client_ip)
        self._json(401, {"error": "unauthorized"}, close=True)
        return False

    def handle_expect_100(self) -> bool:
        # 既定は認証前に 100 Continue を返して本文送信を促してしまう。
        # 認証が通った場合だけ 100 を返す。
        if self.auth_limiter.is_limited(self._client_ip):
            # 制限中は失敗を積み増さない (Expect 連打で制限期間を
            # 延長できてしまうため)。_check_auth と同じ 429 を返す。
            self._json(429, {"error": "too many authentication failures"},
                       close=True,
                       extra_headers={"Retry-After":
                                      str(int(AUTH_FAILURE_WINDOW_SECONDS))})
            return False
        if not self._authorized():
            self.auth_limiter.record_failure(self._client_ip)
            self._json(401, {"error": "unauthorized"}, close=True)
            return False
        self.send_response_only(100)
        self.end_headers()
        return True

    def _respond(self, status: int, body: bytes,
                 content_type: str = "application/json",
                 extra_headers: dict | None = None,
                 close: bool = False) -> None:
        if close:
            self.close_connection = True
        try:
            self.send_response_only(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if close:
                self.send_header("Connection", "close")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        line = _request_log_line(self.command, self.path, status)
        if line:
            print(line, flush=True)

    def _json(self, status: int, payload: dict, close: bool = False,
              extra_headers: dict | None = None) -> None:
        self._respond(
            status,
            json.dumps(payload, ensure_ascii=False,
                       allow_nan=False).encode("utf-8"),
            extra_headers=extra_headers,
            close=close,
        )

    def _read_exact(self, length: int, deadline: float) -> bytes | None:
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return None
            self.connection.settimeout(
                min(REQUEST_READ_TIMEOUT_SECONDS, timeout))
            try:
                chunk = self.rfile.read1(min(remaining, 65536))
            except (OSError, TimeoutError):
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_chunked(self, max_bytes: int, deadline: float) -> bytes | None:
        """chunked 転送を上限付きで読む。超過・不正は None (応答済み)。"""
        body = bytearray()
        for _ in range(MAX_CHUNKS):
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                self._json(408, {"error": "request timeout"}, close=True)
                return None
            self.connection.settimeout(
                min(REQUEST_READ_TIMEOUT_SECONDS, timeout))
            try:
                line = self.rfile.readline(MAX_CHUNK_LINE_BYTES + 2)
            except (OSError, TimeoutError):
                self.close_connection = True
                return None
            if len(line) > MAX_CHUNK_LINE_BYTES or not line.endswith(b"\n"):
                self._json(400, {"error": "chunk size line too long"},
                           close=True)
                return None
            size_text = line.strip().split(b";", 1)[0]
            try:
                size = int(size_text, 16)
            except ValueError:
                self._json(400, {"error": "invalid chunk size"}, close=True)
                return None
            if size < 0 or len(body) + size > max_bytes:
                self._json(413, {"error": "file too large"}, close=True)
                return None
            if size == 0:
                # トレーラーは空行で終わるまで読む。上限超過・行長
                # 超過・空行なしのEOFを成功扱いにすると、未読の
                # トレーラー行が次リクエストとして解釈される
                # (keep-alive 汚染) ため、400 + 切断にする。
                for _ in range(MAX_TRAILER_LINES):
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        self._json(408, {"error": "request timeout"},
                                   close=True)
                        return None
                    self.connection.settimeout(
                        min(REQUEST_READ_TIMEOUT_SECONDS, timeout))
                    try:
                        trailer = self.rfile.readline(
                            MAX_CHUNK_LINE_BYTES + 2)
                    except (OSError, TimeoutError):
                        self.close_connection = True
                        return None
                    if trailer in (b"\r\n", b"\n"):
                        return bytes(body)
                    if not trailer or len(trailer) > MAX_CHUNK_LINE_BYTES \
                            or not trailer.endswith(b"\n"):
                        self._json(400, {"error": "invalid chunk trailer"},
                                   close=True)
                        return None
                self._json(400, {"error": "too many chunk trailers"},
                           close=True)
                return None
            chunk = self._read_exact(size + 2, deadline)  # 本文 + CRLF
            if chunk is None or not chunk.endswith(b"\r\n"):
                self._json(400, {"error": "invalid chunk"}, close=True)
                return None
            body.extend(chunk[:-2])
        self._json(413, {"error": "too many chunks"}, close=True)
        return None

    def _read_body(self, max_bytes: int = MAX_BODY_BYTES) -> bytes | None:
        """認証後にだけ呼ぶ。本文上限・期限・転送形式を検証する。"""
        deadline = time.monotonic() + BODY_READ_DEADLINE_SECONDS
        transfer_encoding = (
            self.headers.get("Transfer-Encoding", "").lower())
        content_length = self.headers.get("Content-Length")
        if "chunked" in transfer_encoding:
            if content_length is not None:
                self._json(400, {"error": "ambiguous body length"},
                           close=True)
                return None
            return self._read_chunked(max_bytes, deadline)
        if content_length is None:
            return b""
        try:
            length = int(content_length)
        except ValueError:
            self._json(400, {"error": "invalid content-length"}, close=True)
            return None
        if length < 0:
            self._json(400, {"error": "invalid content-length"}, close=True)
            return None
        if length > max_bytes:
            # 本文は読まずに 413 + 切断 (keep-alive 汚染防止)
            self._json(413, {"error": "file too large"}, close=True)
            return None
        if length == 0:
            return b""
        body = self._read_exact(length, deadline)
        if body is None:
            self.close_connection = True
            return None
        return body

    def _route(self) -> tuple[str, dict]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/api/"):
            path = path[len("/api"):]
        query = {
            k: v[0]
            for k, v in urllib.parse.parse_qs(
                parsed.query, keep_blank_values=True).items()
        }
        return path, query

    # -- GET -----------------------------------------------------------
    def do_GET(self):  # noqa: N802 - 標準の署名
        if not self._check_auth():
            return
        has_body = bool(self.headers.get("Content-Length") not in (None, "0")
                        or "chunked" in self.headers.get(
                            "Transfer-Encoding", "").lower())
        path, query = self._route()
        if path == "/voice_bridge/health":
            try:
                counts = self.store.counts()
            except OSError:
                self._json(507, {"error": "storage unavailable"},
                           close=True)
                return
            self._json(200, {"status": "ok", "version": __version__,
                             "utterances": counts["utterances"],
                             "replies": counts["replies"],
                             "events": counts["events"]}, close=has_body)
            return
        match = re.fullmatch(r"/voice_bridge/(\w+)", path)
        if match and match.group(1) in _LIST_KINDS:
            kind = _LIST_KINDS[match.group(1)]
            self._list(kind, match.group(1), query, close=has_body)
            return
        match = re.fullmatch(r"/voice_bridge/(utterance|reply)/([^/]+)", path)
        if match:
            kind = _FILE_KINDS[match.group(1)]
            item_id = urllib.parse.unquote(match.group(2))
            try:
                result = self.store.read_file_bytes(kind, item_id)
            except OSError:
                self._json(507, {"error": "storage unavailable"},
                           close=True)
                return
            if result is None:
                self._json(404, {"error": "not found"}, close=has_body)
                return
            data, filename, content_type = result
            self._respond(
                200, data, content_type,
                {"Content-Disposition":
                 f'attachment; filename="{filename}"'},
                close=has_body,
            )
            return
        self._json(404, {"error": "not found"}, close=has_body)

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def _list(self, kind: str, key: str, query: dict,
              close: bool = False) -> None:
        after = query.get("after")
        try:
            # 不正な after/wait は全件返却に落とさず 400
            wait = parse_wait_seconds(query.get("wait"))
            if wait > 0 and after is not None:
                items, latest = self.store.wait_for_new_thread(
                    kind, after, wait)
            else:
                items, latest = self.store.list_after(kind, after)
        except StorageWriteError as e:
            self._json(507, {"error": str(e)}, close=True)
            return
        except StorageError as e:
            self._json(400, {"error": str(e)}, close=close)
            return
        except OSError:
            self._json(507, {"error": "storage unavailable"}, close=True)
            return
        self._json(200, {key: items, "latest_id": latest}, close=close)

    # -- POST ----------------------------------------------------------
    def do_POST(self):  # noqa: N802 - 標準の署名
        if not self._check_auth():
            return
        path, _query = self._route()
        max_bytes = (MAX_EVENT_BODY_BYTES
                     if path == "/voice_bridge/event" else MAX_BODY_BYTES)
        body = self._read_body(max_bytes)
        if body is None:
            return
        try:
            if path == "/voice_bridge/utterance":
                fields, data, filename = parse_multipart(
                    body, self.headers.get("Content-Type", ""))
                item = self.store.add_utterance(
                    data, fields.get("name", ""),
                    sanitize_seconds(fields.get("seconds")),
                    _dedup_key(fields.get("idempotency_key"),
                               self.headers.get("Idempotency-Key"),
                               fields.get("client_id")),
                    user_id=fields.get("user_id") or None,
                    filename=filename)
                self._json(200, {"id": item["id"],
                                 "created_at": item["created_at"],
                                 "user_id": item.get("user_id"),
                                 "filename": item.get("filename"),
                                 "content_type": item.get("content_type")})
            elif path == "/voice_bridge/reply":
                fields, data, filename = parse_multipart(
                    body, self.headers.get("Content-Type", ""))
                item = self.store.add_reply(
                    data, fields.get("text", ""),
                    fields.get("in_reply_to") or None, filename,
                    _dedup_key(fields.get("idempotency_key"),
                               self.headers.get("Idempotency-Key"),
                               fields.get("client_id")))
                self._json(200, {"id": item["id"],
                                 "created_at": item["created_at"],
                                 "filename": item["filename"],
                                 "content_type": item["content_type"]})
            elif path == "/voice_bridge/event":
                try:
                    payload = json.loads(
                        body.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                except (ValueError, UnicodeDecodeError, RecursionError):
                    self._json(400, {"error": "invalid json"})
                    return
                if not isinstance(payload, dict) or not isinstance(
                        payload.get("type"), str) or not payload["type"]:
                    self._json(400, {"error": "type is required"})
                    return
                check_json_limits(payload)
                rest = {k: v for k, v in payload.items()
                        if k not in ("type", "client_id",
                                     "idempotency_key")}
                item = self.store.add_event(
                    payload["type"], rest or None,
                    _dedup_key(payload.get("idempotency_key"),
                               self.headers.get("Idempotency-Key"),
                               payload.get("client_id")))
                self._json(200, {"id": item["id"],
                                 "created_at": item["created_at"]})
            else:
                self._json(404, {"error": "not found"})
        except StorageWriteError as e:
            self._json(507, {"error": str(e)}, close=True)
        except StorageError as e:
            self._json(400, {"error": str(e)})
        except OSError:
            self._json(507, {"error": "storage unavailable"}, close=True)

    def _method_not_allowed(self):
        if not self._check_auth():
            return
        self._json(405, {"error": "method not allowed"}, close=True)

    do_PUT = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815


def _reject_json_constant(value: str):
    # NaN / Infinity は不正JSONとして弾く (保存すると応答も壊れる)
    raise ValueError(f"invalid json constant: {value}")


class RelayBridgeServer:
    """voice_bridge 互換APIを別スレッドでホストする。"""

    def __init__(self, store: VoiceBridgeStore, bridge_token: str,
                 host: str = "127.0.0.1", port: int = 8765,
                 tls_cert_file: str = "", tls_key_file: str = "",
                 max_connections: int = MAX_CONNECTIONS) -> None:
        # config 経由でなく単体で組み立てた場合も、弱いトークンで
        # 起動しない (config.validate と同じ下限)。
        if not isinstance(bridge_token, str) or not bridge_token:
            raise ValueError("bridge_token が空です (認証なしでは起動しません)")
        if len(bridge_token) < MIN_BRIDGE_TOKEN_LENGTH:
            raise ValueError(
                f"bridge_token が短すぎます "
                f"({MIN_BRIDGE_TOKEN_LENGTH}文字以上のランダム文字列に"
                "してください)")
        handler = type(
            "_BoundHandler", (_Handler,),
            {"store": store, "bridge_token": bridge_token,
             "auth_limiter": _AuthFailureLimiter()},
        )
        self._httpd = _BoundedThreadingHTTPServer(
            (host, port), handler, max_connections=max_connections)
        if tls_cert_file and tls_key_file:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(tls_cert_file, tls_key_file)
            self._httpd.socket = context.wrap_socket(
                self._httpd.socket, server_side=True,
                do_handshake_on_connect=False)
            self.scheme = "https"
        else:
            self.scheme = "http"
        self.host = host
        self.port = self._httpd.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host = self.host.strip("[]")
        if host in ("0.0.0.0", ""):
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        if ":" in host:
            host = f"[{host}]"
        return f"{self.scheme}://{host}:{self.port}"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="relay-bridge-api", daemon=True,
        )
        self._thread.start()
        print(f"[relay] voice_bridge互換APIを待ち受け中: "
              f"{self.scheme}://{self.host}:{self.port}/api/voice_bridge "
              f"(Bearer認証必須)", flush=True)

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
