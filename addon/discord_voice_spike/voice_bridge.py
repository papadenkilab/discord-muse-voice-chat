#!/usr/bin/env python3
"""HA統合 voice_bridge API クライアント (hybridモードの受け渡し)。

アドオンからは HA Core API へ Supervisor 経由でアクセスする:
  http://supervisor/core/api/voice_bridge/...
  Authorization: Bearer $SUPERVISOR_TOKEN
(config.yaml の homeassistant_api: true が前提。これで Supervisor が
 SUPERVISOR_TOKEN を渡し、http://supervisor/core/ 経由で HA Core API を
 呼べる。hassio_api は Supervisor 自体のAPI用で別物。トークンは
 ログに出さない)

投稿には冪等キー (client_id と idempotency_key の両フィールド＋
Idempotency-Key ヘッダー、同じ値) を付け、応答が失われた場合の
再送でも統合側で重複登録されないようにする (統合は
idempotency_key と client_id の両方を見る。旧統合では
無視される)。再送時は呼び出し側が同じ client_id を渡すこと。

API:
- POST /voice_bridge/utterance  multipart file=wav/opus,name,user_id,seconds
       または delivery=text,text,name,user_id,seconds,stt_engine
       (HA側で文字起こし済み。統合0.1.3以上)
       -> {"id": ...}。user_id はVMワーカーの発話者許可リスト
       (ID方式) 判定用。表示名だけでは同名・改名で判定が崩れるため
       両方送る (ログには出さない)
- GET  /voice_bridge/replies?after=<id>&wait=25 -> [{"id","text","created_at"}, ...]
       wait はロングポーリング秒数。未対応サーバーでは即時応答になる
       after未指定時は空一覧＋最新ID ({"replies": [], "latest_id": ...} 形式も許容)
- GET  /voice_bridge/reply/<id> -> 返答音声 (opus/wav)
- POST /voice_bridge/event      JSON {"type": "joined", "names": [...],
       "user_ids": [...]} (user_ids も許可リストID方式の判定用)
"""

from __future__ import annotations

import json
import math
import re
import os
import urllib.parse
import uuid

DEFAULT_BASE_URL = "http://supervisor/core/api"
MAX_REPLY_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 10 * 1024 * 1024
# 返答IDとして受け付ける最大値 (SQLite の INTEGER 上限)。
# 壊れた巨大IDをカーソルに採用すると after=<巨大ID> のまま
# 新着を永久に取りこぼすため、範囲外は無効として捨てる
MAX_REPLY_ID = 2**63 - 1


def valid_reply_id(value):
    """返答IDを検証して int に正規化する。不正なら None。

    bool・dict・list・負数・巨大値・非整数 float・数字でない文字列は
    カーソルに採用しない (壊れた latest_id で固まらないため)。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= MAX_REPLY_ID else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() \
                and 0 <= value <= MAX_REPLY_ID:
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        # 先行ゼロ付きも数値として正規化する。桁数が多すぎるものは
        # int 変換前に弾く (巨大桁の変換コスト・範囲外を避ける)
        if text.isascii() and text.isdigit() and len(text) <= 19:
            number = int(text)
            return number if number <= MAX_REPLY_ID else None
        return None
    return None


class VoiceBridgeError(Exception):
    """voice_bridge API への接続・応答エラー (トークンは含めない)。

    HTTPステータスが分かる場合は status に入れる (呼び出し側が
    opus発話のHTTP 400拒否を判別してwavへフォールバックするため)。
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class VoiceBridgeClient:
    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        session=None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("HA_API_BASE") or DEFAULT_BASE_URL).rstrip("/")
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        self._session = session  # テスト用に差し替え可能
        self._owns_session = session is None
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        if not self.token:
            raise VoiceBridgeError(
                "SUPERVISOR_TOKEN が未設定です (config.yaml の homeassistant_api: true を確認)"
            )
        return {"Authorization": f"Bearer {self.token}"}

    async def _get_session(self):
        if self._session is None:
            import aiohttp

            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    @staticmethod
    async def _read_body_capped(resp, limit: int, label: str) -> bytes:
        """応答本文を上限付きで全量読む。

        aiohttp の StreamReader.read(n) は n バイトに満たない
        部分読みで返ることがあるため、空チャンク (EOF) まで
        ループする。1回だけ読むと本文が途中で切れる。
        """
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await resp.content.read(
                min(64 * 1024, limit + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise VoiceBridgeError(f"{label} の応答が大きすぎます")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _request_json(self, method: str, path: str, **kwargs):
        session = await self._get_session()
        headers = {**self._headers(), **kwargs.pop("headers", {})}
        timeout = kwargs.pop("timeout", None)
        if timeout is not None:
            import aiohttp

            kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
        try:
            async with session.request(
                method, f"{self.base_url}{path}", headers=headers, **kwargs
            ) as resp:
                if resp.status >= 400:
                    # エラー理由は統合の静的メッセージだけを拾う。
                    # 本文全体はログへ流さない (話者名・文字起こし等を
                    # 反響するサーバー実装でも漏れないよう、英数字と
                    # 基本記号だけの短い error 値に限る)
                    detail = ""
                    try:
                        raw = await self._read_body_capped(
                            resp, 4096, f"{method} {path}")
                        err = json.loads(raw).get("error", "")
                        if isinstance(err, str) and re.fullmatch(
                                r"[A-Za-z0-9][A-Za-z0-9 _.:;/()\-]{0,119}",
                                err):
                            detail = f" ({err})"
                    except Exception:  # noqa: BLE001
                        detail = ""
                    raise VoiceBridgeError(
                        f"{method} {path} が HTTP {resp.status}{detail}",
                        status=resp.status,
                    )
                if resp.status == 204:
                    return None
                body = await self._read_body_capped(
                    resp, MAX_JSON_BYTES, f"{method} {path}")
                if not body:
                    return None
                try:
                    return json.loads(body)
                except ValueError as e:
                    raise VoiceBridgeError(
                        f"{method} {path} の応答がJSONではありません"
                    ) from e
        except VoiceBridgeError:
            raise
        except Exception as e:  # noqa: BLE001 - 接続失敗は呼び出し側で再試行
            raise VoiceBridgeError(f"{method} {path} に接続できません: {e!r}") from e

    async def post_utterance(
        self, name: str, seconds: float, audio_bytes: bytes,
        client_id: str | None = None, user_id=None,
        filename: str = "utterance.wav",
    ):
        """発話音声 (16kHzモノラルwav/opus) を送信し、IDを返す。

        user_id (DiscordユーザーID) はVMワーカーの許可リストID方式の
        判定用に送る。未指定なら送らない (旧呼び出し互換)。
        """
        import aiohttp

        form = aiohttp.FormData()
        content_type = ("audio/opus" if filename.endswith(".opus")
                        else "audio/wav")
        form.add_field(
            "file", audio_bytes, filename=filename,
            content_type=content_type
        )
        form.add_field("name", name)
        if user_id is not None and str(user_id).strip():
            form.add_field("user_id", str(user_id).strip()[:100])
        form.add_field("seconds", f"{seconds:.3f}")
        key = client_id or uuid.uuid4().hex
        form.add_field("client_id", key)
        form.add_field("idempotency_key", key)
        data = await self._request_json(
            "POST", "/voice_bridge/utterance", data=form,
            headers={"Idempotency-Key": key},
        )
        if isinstance(data, dict):
            return data.get("id")
        return None

    async def post_transcript(
        self, name: str, seconds: float, text: str,
        client_id: str | None = None, user_id=None,
        stt_engine: str = "",
    ):
        """文字起こし済み発話 (text) を送信し、IDを返す。"""
        import aiohttp

        # aiohttp FormData はファイル part が無いと
        # application/x-www-form-urlencoded になってしまい、統合の
        # multipart 必須チェックで400になる。MultipartWriter で
        # 明示的に multipart/form-data を組み立てる
        key = client_id or uuid.uuid4().hex
        fields = [
            ("delivery", "text"),
            ("text", text),
            ("name", name),
        ]
        if user_id is not None and str(user_id).strip():
            fields.append(("user_id", str(user_id).strip()[:100]))
        fields.append(("seconds", f"{seconds:.3f}"))
        if stt_engine:
            fields.append(("stt_engine", stt_engine[:100]))
        fields.append(("client_id", key))
        fields.append(("idempotency_key", key))
        form = aiohttp.MultipartWriter("form-data")
        for field_name, value in fields:
            part = form.append(value)
            part.set_content_disposition(
                "form-data", name=field_name)
        data = await self._request_json(
            "POST", "/voice_bridge/utterance", data=form,
            headers={"Idempotency-Key": key},
        )
        if isinstance(data, dict):
            return data.get("id")
        return None

    async def post_event(self, event_type: str,
                         payload: dict | None = None,
                         client_id: str | None = None) -> None:
        key = client_id or uuid.uuid4().hex
        body = {"type": event_type, "client_id": key,
                "idempotency_key": key}
        if payload:
            body.update(payload)
            # payload 側に同名キーがあっても冪等キーは上書きさせない
            body["client_id"] = key
            body["idempotency_key"] = key
        await self._request_json(
            "POST", "/voice_bridge/event", json=body,
            headers={"Idempotency-Key": key},
        )

    async def fetch_replies(
        self, after=None, wait: float | None = None
    ) -> tuple[list[dict], object]:
        """返答一覧と最新IDを返す。

        after=None (初回) は最新IDの取得だけが目的で、一覧は返さない
        (起動前の古い返答を再生しないため)。
        wait を指定するとロングポーリングで、
        新着が来るか wait 秒経つまで応答が返らない。
        未対応サーバーでは wait を無視して即時応答になるため、
        呼び出し側で短時間の空応答を検知して間隔を空けること。
        """
        params = {} if after is None else {"after": str(after)}
        kwargs = {}
        if wait:
            params["wait"] = str(int(wait))
            # ロングポーリング中はセッション既定タイムアウトより長く待つ
            kwargs["timeout"] = wait + 10
        data = await self._request_json(
            "GET", "/voice_bridge/replies", params=params, **kwargs
        )
        replies: list[dict] = []
        latest = None
        raw_replies: list = []
        if isinstance(data, list):
            raw_replies = data
        elif isinstance(data, dict):
            raw = data.get("replies") or data.get("items") or []
            if isinstance(raw, list):
                raw_replies = raw
            for key in ("latest_id", "last_id", "max_id", "latest"):
                if data.get(key) is not None:
                    # 壊れた latest_id (巨大値・型違い等) は採用せず
                    # 次の候補・返答一覧の最大IDへ倒す
                    latest = valid_reply_id(data[key])
                    if latest is not None:
                        break
        for reply in raw_replies:
            if not isinstance(reply, dict):
                continue
            reply_id = valid_reply_id(reply.get("id"))
            if reply_id is None:
                continue
            replies.append({**reply, "id": reply_id})
        replies.sort(key=lambda r: r["id"])
        if replies:
            # 一覧の最大IDより小さい latest は矛盾しているため
            # 大きい方を採る (カーソルが後戻りして再再生しない)
            latest = max(replies[-1]["id"],
                         latest if latest is not None else 0)
        if after is None:
            # 初回は古い返答を再生しない。最新IDだけ拾う
            return [], latest
        return replies, latest

    async def download_reply(self, reply_id) -> bytes:
        session = await self._get_session()
        path = "/voice_bridge/reply/" + urllib.parse.quote(
            str(reply_id), safe=""
        )
        try:
            async with session.get(
                f"{self.base_url}{path}", headers=self._headers()
            ) as resp:
                if resp.status >= 400:
                    raise VoiceBridgeError(
                        f"GET {path} が HTTP {resp.status}",
                        status=resp.status,
                    )
                return await self._read_body_capped(
                    resp, MAX_REPLY_BYTES, f"GET {path}")
        except VoiceBridgeError:
            raise
        except Exception as e:  # noqa: BLE001
            raise VoiceBridgeError(f"GET {path} に接続できません: {e!r}") from e
