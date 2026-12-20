"""反射層 (reflex) と WS直結 (ws_proto/ws_client/voice_bot配線) の単体テスト。

aiohttp が無い環境でも回るよう、WSクライアントはスタブセッションで
検証する。pytest でも直接実行 (python test_reflex_ws.py) でも動く。
"""

import array
import asyncio
import base64
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(
    0, str(Path(__file__).parent.parent / "discord_voice_spike")
)
os.environ.setdefault("VAD_ENGINE", "energy")

import reflex  # noqa: E402
import run_addon  # noqa: E402
import voice_bot  # noqa: E402
import ws_proto  # noqa: E402
from vad import BYTES_PER_SECOND  # noqa: E402
from ws_client import WsClient  # noqa: E402


def pcm(seconds: float, amplitude: int = 2000) -> bytes:
    frames = int(seconds * BYTES_PER_SECOND)
    frames -= frames % 4
    sample = array.array("h", [amplitude, amplitude])
    return sample.tobytes() * (frames // 4)


def feed_seconds(layer, uid, seconds, start, amplitude=2000,
                 playback_start=0.0):
    actions = []
    now = start
    remaining = seconds
    while remaining > 0:
        step = min(0.05, remaining)
        action, _reason = layer.feed(
            uid, pcm(step, amplitude), now, playback_start)
        if action:
            actions.append(action)
        now += step
        remaining -= step
    return actions, now


# -- ReflexLayer -----------------------------------------------------------

def test_reflex_duck_then_restore():
    layer = reflex.ReflexLayer()
    actions, now = feed_seconds(layer, 10, 0.3, start=1.0)
    assert actions == ["duck"]
    assert layer.ducked_by == 10
    action, reason = layer.feed(10, pcm(0.05, 0), now + 0.4, 0.0)
    assert (action, reason) == ("restore", "short_speech_backchannel")
    assert layer.ducked_by is None


def test_reflex_cancel_and_poll_restore():
    layer = reflex.ReflexLayer(cancel_seconds=0.8)
    actions, _ = feed_seconds(layer, 10, 1.0, start=1.0)
    assert actions == ["duck", "cancel"]

    layer = reflex.ReflexLayer()
    _, now = feed_seconds(layer, 11, 0.3, start=1.0)
    assert layer.ducked_by == 11
    assert layer.poll(now + 0.4) == [
        (11, "restore", "short_speech_backchannel")]
    assert layer.ducked_by is None
    assert layer.poll(now + 1.0) == []


def test_reflex_echo_guard_and_reset():
    layer = reflex.ReflexLayer(echo_guard_factor=1.25, grace=0.3)
    action, reason = layer.feed(10, pcm(0.05, 3000), 0.1, 0.0)
    assert (action, reason) == ("echo", "echo_guard")
    feed_seconds(layer, 10, 0.3, start=1.0)
    assert layer.ducked_by == 10
    layer.reset_playback()
    assert layer.ducked_by is None
    assert not layer.judge(10).ducked
    layer.drop_speaker(10)
    assert 10 not in layer.judges


def test_reflex_should_filler():
    layer = reflex.ReflexLayer(filler_delay_seconds=2.5)
    assert layer.should_filler(10.0, None, False) == (False, "not_awaiting")
    assert layer.should_filler(11.0, 10.0, False) == (False, "too_early")
    assert layer.should_filler(13.0, 10.0, True) == (
        False, "already_playing")
    assert layer.should_filler(13.0, 10.0, False) == (
        True, "reply_wait_long")


def test_partial_tracker_pause_once_per_pause():
    tracker = reflex.PartialTracker()
    # 3秒未満では出さない
    assert not tracker.check(
        10.0, in_speech=True, buffer_seconds=2.9, last_voiced_at=9.0)
    client_id = tracker.utterance_client_id
    assert client_id
    # 3秒以上 + 0.7秒ポーズで1回だけ
    assert tracker.check(
        10.0, in_speech=True, buffer_seconds=3.5, last_voiced_at=9.2)
    assert not tracker.check(
        11.5, in_speech=True, buffer_seconds=3.5, last_voiced_at=9.2)
    # 有声が戻って次のポーズになったらまた出せる
    assert tracker.check(
        12.5, in_speech=True, buffer_seconds=5.0, last_voiced_at=12.4)
    assert tracker.check(
        13.6, in_speech=True, buffer_seconds=5.5, last_voiced_at=12.8)
    # セッションIDは安定し、finish で取り出せる
    assert tracker.utterance_client_id == client_id
    assert tracker.finish() == client_id
    assert tracker.utterance_client_id is None


def test_partial_tracker_chunk_timer():
    tracker = reflex.PartialTracker()
    # 長い発話中は1秒ごとのチャンクタイマーで出す
    assert tracker.check(
        10.0, in_speech=True, buffer_seconds=3.2, last_voiced_at=9.95)
    assert not tracker.check(
        10.5, in_speech=True, buffer_seconds=3.7, last_voiced_at=10.45)
    assert tracker.check(
        11.05, in_speech=True, buffer_seconds=4.2, last_voiced_at=11.0)
    assert not tracker.check(
        12.5, in_speech=False, buffer_seconds=0.0, last_voiced_at=None)


# -- ws_proto --------------------------------------------------------------

def test_ws_proto_builders_and_validate():
    hello = ws_proto.hello_frame("secret", "sess-1")
    assert hello == {"v": 1, "type": "hello", "token": "secret",
                     "client": "ha-addon", "session_id": "sess-1"}
    assert ws_proto.decode_frame(ws_proto.encode_frame(hello)) == hello

    partial = ws_proto.transcript_partial_frame(
        utterance_client_id="u1", text="途中", seconds=3.5,
        name="alice", user_id=10)
    assert partial["id"] and partial["utterance_client_id"] == "u1"
    final = ws_proto.transcript_final_frame(
        utterance_client_id="u1", text="全文", seconds=4.0,
        name="alice", user_id=10, stt_engine="sensevoice")
    assert final["id"] == "u1" and final["stt_engine"] == "sensevoice"

    reply = ws_proto.decode_frame(json.dumps({
        "v": 1, "type": "reply_sentence", "id": "r1",
        "in_reply_to": "u1", "text": "返答", "delivery": "text"}))
    assert reply["id"] == "r1"
    filler = ws_proto.decode_frame(json.dumps({
        "v": 1, "type": "filler", "in_reply_to": "u1", "text": "うん"}))
    assert filler["type"] == "filler"


def test_ws_proto_rejects_invalid():
    bad_frames = [
        {"v": 2, "type": "ping"},
        {"v": 1, "type": "unknown"},
        {"v": 1, "type": "ack"},  # ack_id 欠落
        {"v": 1, "type": "hello", "client": "ha-addon",
         "session_id": "s"},  # token 欠落
        {"v": 1, "type": "utterance_audio_chunk",
         "utterance_client_id": "u", "seq": -1,
         "data_b64": "AA==", "format": "opus"},
        {"v": 1, "type": "utterance_audio_chunk",
         "utterance_client_id": "u", "seq": 0,
         "data_b64": "!!not-b64!!", "format": "opus"},
        {"v": 1, "type": "reply_sentence", "id": "r",
         "in_reply_to": "u", "text": 3, "delivery": "text"},
        "not-a-dict",
    ]
    for frame in bad_frames:
        try:
            ws_proto.validate_frame(frame)
        except ValueError:
            continue
        raise AssertionError(f"should reject: {frame!r}")
    for raw in ("not json", "[1,2]"):
        try:
            ws_proto.decode_frame(raw)
        except ValueError:
            continue
        raise AssertionError(f"should reject: {raw!r}")


def test_ws_proto_audio_chunks():
    data = b"x" * (256 * 1024 * 2 + 10)
    chunks = ws_proto.audio_chunk_frames(
        data, utterance_client_id="u1", audio_format="opus")
    assert [c["seq"] for c in chunks] == [0, 1, 2]
    joined = b"".join(base64.b64decode(c["data_b64"]) for c in chunks)
    assert joined == data
    final = ws_proto.audio_final_frame(
        utterance_client_id="u1", seconds=5.0, name="alice", user_id=10,
        audio_format="opus", chunks=len(chunks))
    assert final["chunks"] == 3 and final["id"] == "u1"
    assert ws_proto.audio_chunk_frames(
        b"", utterance_client_id="u", audio_format="wav") == []


# -- ws_client (stub session) ----------------------------------------------

class FakeWS:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []
        self.closed = False
        self._queue = asyncio.Queue()
        for frame in incoming:
            self._queue.put_nowait(frame)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def send_str(self, payload):
        self.sent.append(json.loads(payload))

    async def close(self):
        if not self.closed:
            self.closed = True
            self._queue.put_nowait(None)

    def push(self, frame):
        self._queue.put_nowait(json.dumps(frame))


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, ws):
        self.ws = ws
        self.urls = []

    def ws_connect(self, url):
        self.urls.append(url)
        return FakeConnect(self.ws)

    async def close(self):
        pass


async def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def test_ws_client_hello_send_receive_ack_ping():
    async def scenario():
        received = []
        ws = FakeWS([json.dumps({"v": 1, "type": "hello_ok"})])
        session = FakeSession(ws)
        client = WsClient(
            "ws://example.invalid/ws", "secret-token",
            received.append, session_id="sess-1",
            ping_interval=0.05, reconnect_min=0.05, reconnect_max=0.1,
            session_factory=lambda: session)
        task = asyncio.create_task(client.run())
        try:
            await _wait_until(lambda: client.connected)
            hello = ws.sent[0]
            assert hello["type"] == "hello"
            assert hello["client"] == "ha-addon"
            assert hello["session_id"] == "sess-1"
            assert hello["token"] == "secret-token"

            # 送信 + ack待ち
            frame = ws_proto.transcript_final_frame(
                utterance_client_id="u1", text="全文", seconds=4.0,
                name="alice", user_id=10, stt_engine="sensevoice")
            assert await client.send_frame(frame, expect_ack=True)
            ws.push({"v": 1, "type": "ack", "ack_id": "u1"})
            assert await client.wait_ack("u1", timeout=1.0)

            # 受信フレームは on_frame へ、ping には pong
            ws.push({"v": 1, "type": "reply_sentence", "id": "r1",
                     "in_reply_to": "u1", "text": "返答",
                     "delivery": "text"})
            ws.push({"v": 1, "type": "ping"})
            await _wait_until(lambda: len(received) == 1)
            assert received[0]["type"] == "reply_sentence"
            await _wait_until(
                lambda: any(f["type"] == "pong" for f in ws.sent))
            # 定期pingも飛んでいる
            await _wait_until(
                lambda: any(f["type"] == "ping" for f in ws.sent))
        finally:
            await client.stop()
            await asyncio.wait_for(task, timeout=3.0)
        assert not client.connected
        assert not await client.send_frame(ws_proto.ping_frame())

    asyncio.run(scenario())


def test_ws_client_reconnects_after_hello_error():
    async def scenario():
        sessions = []

        def factory():
            if not sessions:
                ws = FakeWS([json.dumps(
                    {"v": 1, "type": "error", "message": "bad token"})])
            else:
                ws = FakeWS([json.dumps({"v": 1, "type": "hello_ok"})])
            session = FakeSession(ws)
            sessions.append(session)
            return session

        client = WsClient(
            "ws://example.invalid/ws", "secret-token",
            lambda frame: None, ping_interval=60.0,
            reconnect_min=0.05, reconnect_max=0.1,
            session_factory=factory)
        task = asyncio.create_task(client.run())
        try:
            await _wait_until(lambda: client.connected)
            assert len(sessions) == 2  # error後に再接続して成功
        finally:
            await client.stop()
            await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(scenario())
    assert WsClient.next_backoff(1.0) == 2.0
    assert WsClient.next_backoff(20.0) == 30.0
    assert WsClient.next_backoff(30.0) == 30.0


# -- voice_bot 配線 ----------------------------------------------------------

def make_bot(ws_enabled=False):
    os.environ["ALLOWED_USER_IDS"] = ""
    os.environ["VAD_ENGINE"] = "energy"
    os.environ["MODE"] = "hybrid"
    os.environ["STT_LOCATION"] = "ha"
    os.environ["WS_ENABLED"] = "1" if ws_enabled else "0"
    os.environ["WS_URL"] = "ws://example.invalid/ws" if ws_enabled else ""
    os.environ["WS_TOKEN"] = "secret-token" if ws_enabled else ""
    cfg = voice_bot.Config()
    return voice_bot.VoiceBot(cfg)


class FakeWsClient:
    def __init__(self, connected=True, send_ok=True):
        self.connected = connected
        self.send_ok = send_ok
        self.sent = []

    async def send_frame(self, frame, **kwargs):
        if not self.connected or not self.send_ok:
            return False
        self.sent.append(frame)
        return True


class FakeBridge:
    def __init__(self):
        self.events = []
        self.transcripts = []
        self.utterances = []

    async def post_event(self, event_type, payload, client_id=None):
        self.events.append((event_type, payload))
        return {"ok": True}

    async def post_transcript(self, name, seconds, text, **kwargs):
        self.transcripts.append((name, seconds, text, kwargs))
        return 4242

    async def post_utterance(self, name, seconds, audio, **kwargs):
        self.utterances.append((name, seconds, audio, kwargs))
        return 4343


def test_config_ws_defaults_off():
    bot = make_bot(ws_enabled=False)
    assert bot.cfg.ws_enabled is False
    assert bot._ws_client is None
    bot = make_bot(ws_enabled=True)
    assert bot.cfg.ws_enabled is True
    env = run_addon.options_to_env({})
    assert env["WS_ENABLED"] == "0" and env["WS_URL"] == ""
    env = run_addon.options_to_env(
        {"ws_enabled": True, "ws_url": "ws://h/ws", "ws_token": "t"})
    assert env["WS_ENABLED"] == "1"
    assert env["WS_URL"] == "ws://h/ws" and env["WS_TOKEN"] == "t"


def test_post_bridge_event_ws_first_and_fallback():
    async def scenario():
        bot = make_bot(ws_enabled=True)
        bot.bridge = FakeBridge()
        bot._ws_client = FakeWsClient(connected=True)
        assert await bot.post_joined_event(["alice"], ["10"])
        assert bot._ws_client.sent[0]["type"] == "joined"
        assert bot._ws_client.sent[0]["names"] == ["alice"]
        assert bot._ws_client.sent[0]["user_ids"] == ["10"]
        assert bot.bridge.events == []

        # 送信失敗時はHTTPへフォールバック
        bot._ws_client = FakeWsClient(connected=True, send_ok=False)
        assert await bot.post_left_event()
        assert bot.bridge.events[0][0] == "left"

        # 未接続時もHTTPへ
        bot._ws_client = FakeWsClient(connected=False)
        assert await bot.post_bridge_event(
            "heard", extra_payload={"in_reply_to": "u1",
                                    "heard_reply_ids": ["r1"],
                                    "heard_text": "一文目。"})
        assert bot.bridge.events[1][0] == "heard"

    asyncio.run(scenario())


def test_post_transcript_ws_final_same_client_id():
    async def scenario():
        bot = make_bot(ws_enabled=True)
        bot.bridge = FakeBridge()
        bot._ws_client = FakeWsClient(connected=True)
        bot.engine = SimpleNamespace(
            name="sensevoice", transcribe=lambda pcm: "こんにちは")
        await bot.post_transcript_utterance(
            "alice", pcm(1.0), 1.0, time.monotonic(), user_id=10,
            utterance_client_id="u-fixed")
        assert len(bot._ws_client.sent) == 1
        frame = bot._ws_client.sent[0]
        assert frame["type"] == "transcript_final"
        assert frame["id"] == "u-fixed"
        assert frame["utterance_client_id"] == "u-fixed"
        assert frame["stt_engine"] == "sensevoice"
        assert bot.bridge.transcripts == []
        assert "u-fixed" in bot._session_utterance_ids

        # WS送信失敗時はHTTP transcriptへ
        bot._ws_client = FakeWsClient(connected=True, send_ok=False)
        await bot.post_transcript_utterance(
            "alice", pcm(1.0), 1.0, time.monotonic(), user_id=10,
            utterance_client_id="u-fixed-2")
        assert len(bot.bridge.transcripts) == 1
        assert bot.bridge.transcripts[0][3]["client_id"] == "u-fixed-2"

    asyncio.run(scenario())


def test_post_audio_ws_chunks_and_fallback():
    async def scenario():
        os.environ["UTTERANCE_FORMAT"] = "wav"
        try:
            bot = make_bot(ws_enabled=True)
            bot.bridge = FakeBridge()
            bot._ws_client = FakeWsClient(connected=True)
            await bot.post_audio(
                "alice", pcm(1.0), 1.0, user_id=10,
                utterance_client_id="u-audio")
            types = [f["type"] for f in bot._ws_client.sent]
            assert types[-1] == "utterance_audio_final"
            assert all(t == "utterance_audio_chunk" for t in types[:-1])
            final = bot._ws_client.sent[-1]
            assert final["id"] == "u-audio" and final["format"] == "wav"
            assert final["chunks"] == len(types) - 1
            audio = b"".join(
                base64.b64decode(f["data_b64"])
                for f in bot._ws_client.sent[:-1])
            assert audio.startswith(b"RIFF")
            assert bot.bridge.utterances == []

            bot._ws_client = FakeWsClient(connected=False)
            await bot.post_audio("alice", pcm(1.0), 1.0, user_id=10)
            assert len(bot.bridge.utterances) == 1
        finally:
            os.environ.pop("UTTERANCE_FORMAT", None)

    asyncio.run(scenario())


def test_ws_reply_enqueue_respects_discarded_processed():
    async def scenario():
        bot = make_bot(ws_enabled=True)
        bot._ws_client = FakeWsClient(connected=True)
        bot._hybrid_joined = True
        frame = {"v": 1, "type": "reply_sentence", "id": "r1",
                 "in_reply_to": "u1", "text": "返答", "delivery": "text"}
        await bot._on_ws_frame(frame)
        reply = bot.reply_queue.get_nowait()
        assert reply["id"] == "r1" and reply["delivery"] == "text"
        assert reply["_generation"] == bot._reply_generation
        # ackが返る
        assert bot._ws_client.sent[-1] == {
            "v": 1, "type": "ack", "ack_id": "r1"}
        # 同じidの再送はinflightで弾く
        await bot._on_ws_frame(frame)
        assert bot.reply_queue.empty()
        # 破棄済み発話への返答は再生しない
        bot._discarded_in_reply_to.add("u2")
        await bot._on_ws_frame({**frame, "id": "r2", "in_reply_to": "u2"})
        assert bot.reply_queue.empty()
        assert "r2" in bot.processed_reply_ids

    asyncio.run(scenario())


def test_ws_filler_synthesizes_when_no_cache():
    async def scenario():
        bot = make_bot(ws_enabled=True)
        played = []

        async def fake_play(path):
            played.append(Path(path))
            return True

        bot.play_path = fake_play
        bot.vc = SimpleNamespace(is_connected=lambda: True)
        bot.tts_engine = SimpleNamespace(
            name="chibi",
            synthesize=lambda text: "/tmp/ws-filler-test.wav")
        await bot._handle_ws_filler(
            {"v": 1, "type": "filler", "in_reply_to": "u1",
             "text": "うん、考え中です。"})
        assert played == [Path("/tmp/ws-filler-test.wav")]
        # 再生中は出さない
        bot.playing = True
        await bot._handle_ws_filler(
            {"v": 1, "type": "filler", "in_reply_to": "u1",
             "text": "うん"})
        assert len(played) == 1

    asyncio.run(scenario())


def test_partial_session_fifo():
    bot = make_bot(ws_enabled=True)
    first = bot._note_partial_session(10)
    assert bot._note_partial_session(10) == first  # 同セッションは安定
    bot._close_partial_session(10)
    second = bot._note_partial_session(10)
    assert second != first
    bot._close_partial_session(10)
    assert bot._pop_utterance_client_id(10) == first
    assert bot._pop_utterance_client_id(10) == second
    assert bot._pop_utterance_client_id(10) is None
    # 破棄された発話のIDはFIFOに残らない
    third = bot._note_partial_session(10)
    bot._discard_partial_session(10)
    assert bot._pop_utterance_client_id(10) is None
    assert third


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)} tests passed")
