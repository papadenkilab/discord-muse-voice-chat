"""中継内部の受け渡し (同一プロセスのストア直結)。

従来アドオンは HA API へHTTPで発話をPOSTし返答をポーリングしていた。
中継版はAPIサーバーとボットが同一プロセスなので、HTTPを介さず
ストアへ直接読み書きする (外部ワーカー向けには同じストアを
bridge_server が voice_bridge 互換APIとして公開する)。
インターフェースは従来 voice_bridge.VoiceBridgeClient と同形。
"""

from __future__ import annotations

import asyncio

from .storage import VoiceBridgeStore


class LocalBridge:
    def __init__(self, store: VoiceBridgeStore) -> None:
        self.store = store

    async def close(self) -> None:
        pass

    async def post_utterance(self, name: str, seconds: float,
                             audio_bytes: bytes,
                             client_id: str | None = None,
                             user_id=None, filename: str | None = None):
        item = await asyncio.to_thread(
            lambda: self.store.add_utterance(
                audio_bytes, name, seconds, client_id, user_id=user_id,
                filename=filename))
        return item["id"]

    async def post_event(self, event_type: str,
                         payload: dict | None = None,
                         client_id: str | None = None) -> None:
        await asyncio.to_thread(
            self.store.add_event, event_type, payload, client_id)

    async def fetch_replies(self, after=None, wait: float | None = None):
        """返答一覧と最新ID。after=None は最新ID取得のみ (古い返答は再生しない)。"""
        if wait and after is not None:
            replies, latest = await self.store.wait_for_new(
                "replies", str(after), wait)
        else:
            replies, latest = await asyncio.to_thread(
                self.store.list_after, "replies",
                None if after is None else str(after))
        if after is None:
            return [], latest
        return replies, latest

    async def download_reply(self, reply_id) -> bytes:
        # prune と競合しても落ちないよう、開いてから読む経路を使う
        result = await asyncio.to_thread(
            self.store.read_file_bytes, "replies", str(reply_id))
        if result is None:
            raise FileNotFoundError(f"返答 {reply_id} が見つかりません")
        return result[0]
