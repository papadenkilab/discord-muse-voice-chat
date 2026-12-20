"""反射層 (reflex) と部分文字起こし配線の単体テスト。

WSは統合側サーバー/ワーカー側クライアントへ向きを直したため、
アドオンは transcript_partial イベント投稿だけを担う。pytest でも直接実行 (python test_reflex_ws.py) でも動く。
"""

import array
import asyncio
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
from vad import BYTES_PER_SECOND  # noqa: E402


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



# -- voice_bot 配線 ----------------------------------------------------------

def make_bot(partial_enabled=False):
    os.environ["ALLOWED_USER_IDS"] = ""
    os.environ["VAD_ENGINE"] = "energy"
    os.environ["MODE"] = "hybrid"
    os.environ["STT_LOCATION"] = "ha"
    os.environ["PARTIAL_ENABLED"] = "1" if partial_enabled else "0"
    cfg = voice_bot.Config()
    return voice_bot.VoiceBot(cfg)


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


def test_config_partial_defaults_off():
    bot = make_bot(partial_enabled=False)
    assert bot.cfg.partial_enabled is False
    bot = make_bot(partial_enabled=True)
    assert bot.cfg.partial_enabled is True
    env = run_addon.options_to_env({})
    assert env["PARTIAL_ENABLED"] == "0"
    env = run_addon.options_to_env({"partial_enabled": True})
    assert env["PARTIAL_ENABLED"] == "1"


def test_send_partial_posts_event():
    async def scenario():
        bot = make_bot(partial_enabled=True)
        bot.bridge = FakeBridge()
        bot.engine = SimpleNamespace(
            name="sensevoice", transcribe=lambda pcm: "途中まで")
        await bot._send_partial(10, "u-1", pcm(3.5), 3.5, "alice")
        assert bot.bridge.events == [(
            "transcript_partial",
            {"utterance_client_id": "u-1", "text": "途中まで",
             "seconds": 3.5, "name": "alice", "user_id": "10"})]

    asyncio.run(scenario())


def test_post_bridge_event_http():
    async def scenario():
        bot = make_bot()
        bot.bridge = FakeBridge()
        assert await bot.post_joined_event(["alice"], ["10"])
        assert bot.bridge.events[0][0] == "joined"
        assert bot.bridge.events[0][1]["names"] == ["alice"]
        assert bot.bridge.events[0][1]["user_ids"] == ["10"]

    asyncio.run(scenario())


def test_partial_session_fifo():
    bot = make_bot(partial_enabled=True)
    first = bot._note_partial_session(10)
    assert bot._note_partial_session(10) == first
    bot._close_partial_session(10)
    second = bot._note_partial_session(10)
    assert second != first
    bot._close_partial_session(10)
    assert bot._pop_utterance_client_id(10) == first
    assert bot._pop_utterance_client_id(10) == second
    assert bot._pop_utterance_client_id(10) is None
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
