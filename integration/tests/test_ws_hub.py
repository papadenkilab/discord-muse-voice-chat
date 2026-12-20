"""voice_bridge ws_hub (統合側WSサーバー純ロジック) の単体テスト。"""

import asyncio
import sys
from pathlib import Path

# __init__.py は aiohttp/HA を要求するため、ws_hub.py を直接読む
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ws_hub",
    Path(__file__).parent.parent.parent
    / "custom_components" / "voice_bridge" / "ws_hub.py")
ws_hub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ws_hub)
RateLimiter = ws_hub.RateLimiter
WsHub = ws_hub.WsHub
WsTokenIssuer = ws_hub.WsTokenIssuer
store_item_frame = ws_hub.store_item_frame
validate_worker_frame = ws_hub.validate_worker_frame


def test_validate_worker_frames():
    assert validate_worker_frame({"v": 1, "type": "hello"}) is None
    assert validate_worker_frame({"v": 1, "type": "ping"}) is None
    assert validate_worker_frame({
        "v": 1, "type": "reply_sentence", "id": "k1",
        "in_reply_to": "12", "text": "返答です。",
        "idempotency_key": "k1"}) is None
    assert validate_worker_frame({"type": "joined"}) is not None
    assert validate_worker_frame(
        {"v": 1, "type": "reply_sentence", "text": ""}) is not None
    assert validate_worker_frame(
        {"v": 1, "type": "reply_sentence",
         "text": "あ" * 2001}) is not None
    assert validate_worker_frame("nope") is not None
    assert validate_worker_frame({"v": 2, "type": "hello"}) is not None


def test_store_item_frames():
    item = {"id": "5", "delivery": "text", "text": "こんにちは"}
    frame = store_item_frame("utterances", item)
    assert frame == {"v": 1, "type": "utterance_available", "item": item}
    event = {"id": "6", "type": "joined", "payload": {"names": ["a"]}}
    assert store_item_frame("events", event)["type"] == "event_available"
    partial = {"id": "7", "type": "transcript_partial",
               "payload": {"utterance_client_id": "u1", "text": "途中",
                           "seconds": 3.5, "name": "a", "user_id": "10"}}
    frame = store_item_frame("events", partial)
    assert frame["type"] == "transcript_partial"
    assert frame["text"] == "途中" and frame["utterance_client_id"] == "u1"
    # 返答はワーカーへpushしない (アドオンのロングポーリングが受ける)
    assert store_item_frame("replies", {"id": "8"}) is None
    assert store_item_frame("utterances", {}) is None


def test_rate_limiter():
    now = [100.0]
    limiter = RateLimiter(max_frames=3, window=10.0,
                          clock=lambda: now[0])
    assert [limiter.allow() for _ in range(4)] == [True, True, True, False]
    now[0] += 11.0
    assert limiter.allow()


def test_hub_broadcast_and_dead_socket_drop():
    class FakeConn:
        def __init__(self, fail=False):
            self.sent = []
            self.fail = fail

        async def send_json(self, frame):
            if self.fail:
                raise ConnectionError("dead")
            self.sent.append(frame)

    async def scenario():
        hub = WsHub()
        good, dead = FakeConn(), FakeConn(fail=True)
        hub.register(good)
        hub.register(dead)
        delivered = await hub.broadcast_store_item(
            "utterances", {"id": "1", "delivery": "text", "text": "x"})
        assert delivered == 1
        assert good.sent[0]["type"] == "utterance_available"
        assert hub.worker_count == 1  # dead socket dropped
        assert await hub.broadcast_store_item("replies", {"id": "2"}) == 0

    asyncio.run(scenario())


def test_ws_token_issue_verify_single_use_and_expiry():
    now = [1000.0]
    issuer = WsTokenIssuer(ttl=60, clock=lambda: now[0])
    token = issuer.issue()
    assert token and len(token) >= 16
    assert issuer.verify("wrong-token-value-0123456789") is False
    assert issuer.verify(token) is True
    assert issuer.verify(token) is False  # single use
    token2 = issuer.issue()
    now[0] += 61
    assert issuer.verify(token2) is False  # expired
    assert issuer.verify("") is False
    assert issuer.verify(None) is False


def test_ws_token_issue_rate_limit():
    issuer = WsTokenIssuer(max_issue_per_minute=3, clock=lambda: 0.0)
    assert [issuer.issue() is not None for _ in range(4)] == \
        [True, True, True, False]


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)} tests passed")
