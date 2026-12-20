"""duplex試作 (反射判定・音量・聞かれた分) の単体テスト。"""

import array
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).parent.parent / "discord_voice_spike")
)

import duplex  # noqa: E402
from vad import BYTES_PER_SECOND  # noqa: E402


def pcm(seconds: float, amplitude: int = 2000) -> bytes:
    frames = int(seconds * BYTES_PER_SECOND)
    frames -= frames % 4
    sample = array.array("h", [amplitude, amplitude])
    return sample.tobytes() * (frames // 4)


def feed_seconds(judge, seconds, start, amplitude=2000, playback_start=0.0):
    actions = []
    now = start
    remaining = seconds
    while remaining > 0:
        step = min(0.05, remaining)
        action = judge.feed(pcm(step, amplitude), now, playback_start)
        if action:
            actions.append(action)
        now += step
        remaining -= step
    return actions, now


def test_backchannel_duck_then_restore():
    judge = duplex.ReflexJudge()
    actions, now = feed_seconds(judge, 0.3, start=1.0)
    assert actions == ["duck"]
    assert judge.ducked
    # 無声が restore_silence 続いたら相槌として戻す
    action = judge.feed(pcm(0.05, 0), now + 0.4, 0.0)
    assert action == "restore"
    assert not judge.ducked


def test_long_speech_cancels():
    judge = duplex.ReflexJudge(cancel_seconds=0.8)
    actions, _ = feed_seconds(judge, 1.0, start=1.0)
    assert actions == ["duck", "cancel"]


def test_loud_speech_cancels_early():
    judge = duplex.ReflexJudge(cancel_seconds=0.8)
    actions, _ = feed_seconds(judge, 0.3, start=1.0, amplitude=6000)
    assert "cancel" in actions


def test_echo_grace_and_threshold():
    judge = duplex.ReflexJudge(echo_guard_factor=1.25, grace=0.3)
    # 再生開始直後はエコー疑いとして無視
    assert judge.feed(pcm(0.05, 3000), 0.1, 0.0) == "echo"
    # 閾値 800*1.25=1000 未満は有声とみなさない
    actions, _ = feed_seconds(judge, 0.5, start=1.0, amplitude=900)
    assert actions == []


def test_poll_restore_when_packets_stop():
    judge = duplex.ReflexJudge()
    _, now = feed_seconds(judge, 0.3, start=1.0)
    assert judge.poll(now + 0.4) == "restore"


def test_scale_pcm_volume():
    data = pcm(0.05, 10000)
    scaled = duplex.scale_pcm_volume(data, 0.3)
    samples = array.array("h")
    samples.frombytes(scaled)
    assert set(samples) == {3000}
    assert duplex.scale_pcm_volume(data, 1.0) is data


def test_heard_tracker():
    tracker = duplex.HeardTracker()
    tracker.note_played({"id": 1, "in_reply_to": 10, "text": "一文目。"})
    tracker.note_played({"id": 2, "in_reply_to": 10, "text": "二文目。"})
    snap = tracker.snapshot(10)
    assert snap["heard_reply_ids"] == [1, 2]
    assert snap["heard_text"] == "一文目。二文目。"
    assert tracker.snapshot(99) is None


def test_heard_tracker_partial_current_sentence():
    # 1文目の途中で割り込まれても聞かれた分が0文字にならない
    tracker = duplex.HeardTracker()
    current = {"id": 1, "in_reply_to": 10, "text": "一文目です。"}
    snap = tracker.snapshot(10, current_reply=current,
                            current_played_seconds=1.2)
    assert snap["heard_reply_ids"] == [1]
    assert snap["heard_text"] == "一文目です。"
    assert snap["partial_reply_id"] == 1
    # 再生開始直後 (誤検知) では含めない
    assert tracker.snapshot(
        10, current_reply=current, current_played_seconds=0.1) is None


def test_heard_tracker_completed_plus_partial():
    tracker = duplex.HeardTracker()
    tracker.note_played({"id": 1, "in_reply_to": 10, "text": "一文目。"})
    tracker.note_played({"id": 1, "in_reply_to": 10, "text": "一文目。"})
    current = {"id": 2, "in_reply_to": 10, "text": "二文目。"}
    snap = tracker.snapshot(10, current_reply=current,
                            current_played_seconds=0.8)
    assert snap["heard_reply_ids"] == [1, 2]  # 二重記録なし
    assert snap["heard_text"] == "一文目。二文目。"
    # 別グループの再生中文は混ぜない
    other = {"id": 3, "in_reply_to": 99, "text": "別。"}
    snap2 = tracker.snapshot(10, current_reply=other,
                             current_played_seconds=2.0)
    assert snap2["heard_reply_ids"] == [1]
