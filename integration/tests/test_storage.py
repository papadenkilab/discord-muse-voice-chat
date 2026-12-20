"""Unit tests for the Voice Bridge storage layer (no HA required)."""

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).parent.parent.parent / "custom_components" / "voice_bridge"),
)

from storage import (  # noqa: E402
    StorageError,
    VoiceBridgeStore,
    collect_capped_chunks,
    detect_reply_format,
    validate_wav,
)


def make_wav(payload: bytes = b"\x00\x00" * 480) -> bytes:
    return (
        b"RIFF"
        + (36 + len(payload)).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + b"\x01\x00\x02\x00\x80\xbb\x00\x00\x00\xee\x02\x00\x04\x00\x10\x00"
        + b"data"
        + len(payload).to_bytes(4, "little")
        + payload
    )



def _crafted_wav(channels=2, rate=48000, bits=16, audio_format=1,
                 data_bytes=960, declared_data_bytes=None):
    payload = b"\x00" * data_bytes
    declared = data_bytes if declared_data_bytes is None \
        else declared_data_bytes
    fmt = (
        audio_format.to_bytes(2, "little")
        + channels.to_bytes(2, "little")
        + rate.to_bytes(4, "little")
        + (rate * channels * bits // 8).to_bytes(4, "little")
        + (channels * bits // 8).to_bytes(2, "little")
        + bits.to_bytes(2, "little")
    )
    return (
        b"RIFF" + (36 + len(payload)).to_bytes(4, "little") + b"WAVEfmt "
        + (16).to_bytes(4, "little") + fmt + b"data"
        + declared.to_bytes(4, "little") + payload
    )


def test_wav_header_validation():
    validate_wav(_crafted_wav())  # 正常系
    validate_wav(_crafted_wav(channels=1, rate=16000))  # 発話形式
    validate_wav(_crafted_wav(bits=32, audio_format=3))  # float32
    assert detect_reply_format(_crafted_wav())[0] == "wav"
    for bad in (
        _crafted_wav(channels=0),
        _crafted_wav(channels=64),
        _crafted_wav(rate=100),          # 低レート細工 (巨大化)
        _crafted_wav(rate=999999),
        _crafted_wav(bits=12),
        _crafted_wav(bits=16, audio_format=3),   # float は32bitのみ
        _crafted_wav(audio_format=6),            # a-law 等は対象外
        _crafted_wav(data_bytes=0),
        _crafted_wav(declared_data_bytes=10**9),  # 宣言が実データ超過
        # 8000Hz mono 16bit で301秒分 = 長すぎ
        _crafted_wav(channels=1, rate=8000, data_bytes=8000 * 2 * 301),
        b"RIFF" + b"\x00" * 40,  # fmt/data 無し
    ):
        with pytest.raises(StorageError):
            validate_wav(bad)
        with pytest.raises(StorageError):
            detect_reply_format(bad)

@pytest.fixture()
def store(tmp_path):
    return VoiceBridgeStore(tmp_path / "voice_bridge")


def test_add_and_list_utterances(store):
    a = store.add_utterance(make_wav(), "alice", 1.5)
    b = store.add_utterance(make_wav(), "bob", 2.0)
    assert int(b["id"]) > int(a["id"])
    items, latest = store.list_after("utterances", a["id"])
    assert [i["id"] for i in items] == [b["id"]]
    assert items[0]["name"] == "bob"
    assert items[0]["seconds"] == 2.0
    assert latest == b["id"]


def test_list_after_none_returns_empty_and_latest(store):
    store.add_utterance(make_wav(), "alice", 1.0)
    items, latest = store.list_after("utterances", None)
    assert items == []
    assert latest != "0"


def test_file_path_roundtrip(store):
    item = store.add_reply(make_wav(), "こんにちは", "1")
    path = store.file_path("replies", item["id"])
    assert path is not None and path.read_bytes() == make_wav()
    assert store.file_path("replies", "99999") is None
    assert store.file_path("replies", "../index") is None


def test_rejects_non_wav_and_oversize(store):
    with pytest.raises(StorageError):
        store.add_utterance(b"not a wav file at all........", "x", 1.0)
    small = VoiceBridgeStore(store.base / "small", max_file_bytes=100)
    with pytest.raises(StorageError):
        small.add_utterance(make_wav(b"\x00" * 500), "x", 1.0)


def test_events(store):
    e = store.add_event("joined")
    items, latest = store.list_after("events", "0")
    assert items[0]["type"] == "joined"
    assert latest == e["id"]


def test_prune_by_count(tmp_path):
    store = VoiceBridgeStore(tmp_path, max_items=3)
    ids = [
        store.add_utterance(make_wav(), "a", 1.0)["id"] for _ in range(5)
    ]
    items, _ = store.list_after("utterances", "0")
    assert [i["id"] for i in items] == ids[-3:]
    assert store.file_path("utterances", ids[0]) is None


def test_prune_by_age(tmp_path):
    store = VoiceBridgeStore(tmp_path, max_age_seconds=0.01)
    item = store.add_utterance(make_wav(), "a", 1.0)
    time.sleep(0.02)
    items, _ = store.list_after("utterances", "0")
    assert items == []
    assert store.file_path("utterances", item["id"]) is None


def test_persistence_across_reopen(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    item = store.add_utterance(make_wav(), "alice", 1.0)
    reopened = VoiceBridgeStore(tmp_path)
    items, latest = reopened.list_after("utterances", "0")
    assert items[0]["id"] == item["id"]
    assert latest == item["id"]
    newer = reopened.add_utterance(make_wav(), "bob", 1.0)
    assert int(newer["id"]) > int(item["id"])


def make_opus(payload: bytes = b"\x00" * 200) -> bytes:
    # Minimal Ogg page carrying an OpusHead identification header.
    return b"OggS" + b"\x00" * 23 + b"\x01\x13" + b"OpusHead" + payload


def test_reply_opus_roundtrip(store):
    item = store.add_reply(make_opus(), "こんにちは", "1", "reply.opus")
    assert item["filename"] == f"{item['id']}.opus"
    assert item["content_type"] == "audio/opus"
    items, _ = store.list_after("replies", "0")
    assert items[0]["filename"] == item["filename"]
    assert items[0]["content_type"] == "audio/opus"
    path, filename, content_type = store.file_info("replies", item["id"])
    assert filename == item["filename"]
    assert content_type == "audio/opus"
    assert path.read_bytes() == make_opus()


def test_reply_ogg_filename_preserved(store):
    item = store.add_reply(make_opus(), "x", None, "reply.ogg")
    assert item["filename"].endswith(".ogg")
    assert item["content_type"] == "audio/ogg"
    # No filename (or unknown extension) defaults to .opus.
    item2 = store.add_reply(make_opus(), "x", None)
    assert item2["filename"].endswith(".opus")


def test_reply_wav_still_accepted(store):
    item = store.add_reply(make_wav(), "x", None, "reply.wav")
    assert item["filename"].endswith(".wav")
    assert item["content_type"] == "audio/wav"


def test_reply_rejects_non_opus_ogg_and_garbage(store):
    with pytest.raises(StorageError):
        store.add_reply(b"OggS" + b"\x00" * 30 + b"\x01vorbis", "x", None)
    with pytest.raises(StorageError):
        store.add_reply(b"not audio at all........", "x", None)


def test_utterance_accepts_opus(store):
    # 発話のopus圧縮送信に対応したため受け付ける
    item = store.add_utterance(make_opus(), "alice", 1.0)
    assert item["content_type"] == "audio/opus"


def test_opus_prune_removes_file(tmp_path):
    store = VoiceBridgeStore(tmp_path, max_items=2)
    ids = [
        store.add_reply(make_opus(), "x", None)["id"] for _ in range(3)
    ]
    assert store.file_path("replies", ids[0]) is None
    assert not list((tmp_path / "replies").glob(f"{ids[0]}.*"))
    assert store.file_path("replies", ids[-1]) is not None


def test_opus_persistence_across_reopen(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    item = store.add_reply(make_opus(), "x", None, "r.ogg")
    reopened = VoiceBridgeStore(tmp_path)
    items, _ = reopened.list_after("replies", "0")
    assert items[0]["filename"] == item["filename"]
    assert items[0]["content_type"] == "audio/ogg"
    assert reopened.file_path("replies", item["id"]) is not None


# -- long polling ------------------------------------------------------

import asyncio  # noqa: E402
import threading  # noqa: E402


def test_wait_for_new_wakes_on_post(store):
    async def scenario():
        def post_later():
            time.sleep(0.2)
            store.add_utterance(make_wav(), "alice", 1.0)

        threading.Thread(target=post_later).start()
        start = time.monotonic()
        items, latest = await store.wait_for_new("utterances", "0", 10)
        elapsed = time.monotonic() - start
        assert [i["name"] for i in items] == ["alice"]
        assert latest == items[0]["id"]
        assert elapsed < 2  # woke on post, not at the 10s timeout

    asyncio.run(scenario())


def test_wait_for_new_timeout_returns_empty(store):
    async def scenario():
        start = time.monotonic()
        items, latest = await store.wait_for_new("replies", "0", 0.3)
        elapsed = time.monotonic() - start
        assert items == []
        assert latest == "0"
        assert 0.3 <= elapsed < 2

    asyncio.run(scenario())


def test_wait_for_new_existing_items_return_immediately(store):
    item = store.add_event("joined")

    async def scenario():
        start = time.monotonic()
        items, latest = await store.wait_for_new("events", "0", 10)
        assert [i["id"] for i in items] == [item["id"]]
        assert latest == item["id"]
        assert time.monotonic() - start < 1

    asyncio.run(scenario())


def test_wait_for_new_other_kind_does_not_wake(store):
    async def scenario():
        def post_other():
            time.sleep(0.1)
            store.add_event("joined")

        threading.Thread(target=post_other).start()
        start = time.monotonic()
        items, _ = await store.wait_for_new("utterances", "0", 0.4)
        assert items == []
        assert time.monotonic() - start >= 0.4

    asyncio.run(scenario())


def test_wait_for_new_no_wait_and_after_none_are_immediate(store):
    store.add_utterance(make_wav(), "alice", 1.0)

    async def scenario():
        start = time.monotonic()
        items, latest = await store.wait_for_new("utterances", "0", 0)
        assert len(items) == 1 and latest == items[0]["id"]
        # after=None keeps the startup semantics even with wait set.
        items, latest = await store.wait_for_new("utterances", None, 10)
        assert items == [] and latest != "0"
        assert time.monotonic() - start < 1

    asyncio.run(scenario())


# -- review fixes (2026-12-20) -----------------------------------------

import json  # noqa: E402
import math  # noqa: E402


def test_seconds_nan_inf_and_garbage_sanitized(store):
    for bad in (math.nan, math.inf, -math.inf, -5, "abc", None):
        item = store.add_utterance(make_wav(), "a", bad)
        assert math.isfinite(item["seconds"]) and item["seconds"] >= 0
    items, _ = store.list_after("utterances", "0")
    json.dumps(items, allow_nan=False)  # must be valid JSON


def test_event_payload_size_limit(store):
    with pytest.raises(StorageError):
        store.add_event("joined", {"names": ["x" * 20000]})
    ok = store.add_event("joined", {"names": ["alice"]})
    assert ok["type"] == "joined"


def test_client_id_dedupes_retried_posts(store):
    a = store.add_utterance(make_wav(), "alice", 1.0, client_id="u-1")
    b = store.add_utterance(make_wav(), "alice", 1.0, client_id="u-1")
    assert a["id"] == b["id"]
    e1 = store.add_event("joined", {"names": ["alice"]}, client_id="e-1")
    e2 = store.add_event("joined", {"names": ["alice"]}, client_id="e-1")
    assert e1["id"] == e2["id"]
    items, _ = store.list_after("events", "0")
    assert len(items) == 1
    # client_id is not exposed in the public view
    assert "client_id" not in items[0]


def test_list_after_does_not_rewrite_index(store, tmp_path):
    store.add_utterance(make_wav(), "alice", 1.0)
    index = store.base / "index.json"
    before = index.stat().st_mtime_ns
    for _ in range(5):
        store.list_after("utterances", "0")
        store.counts()
    assert index.stat().st_mtime_ns == before


def test_expired_file_info_returns_none(tmp_path):
    store = VoiceBridgeStore(tmp_path, max_age_seconds=0.01)
    item = store.add_utterance(make_wav(), "a", 1.0)
    assert store.file_info("utterances", item["id"]) is not None
    time.sleep(0.02)
    assert store.file_info("utterances", item["id"]) is None


def test_corrupt_index_recovers_without_id_reuse(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    item = store.add_utterance(make_wav(), "alice", 1.0)
    (tmp_path / "index.json").write_text("{not json", encoding="utf-8")
    reopened = VoiceBridgeStore(tmp_path)  # must not raise
    assert list(tmp_path.glob("index.json.corrupt-*"))
    newer = reopened.add_utterance(make_wav(), "bob", 1.0)
    assert int(newer["id"]) > int(item["id"])


def test_index_with_wrong_types_recovers(tmp_path):
    (tmp_path / "index.json").write_text(
        json.dumps({"seq": "x", "utterances": {"a": 1}}), encoding="utf-8"
    )
    store = VoiceBridgeStore(tmp_path)
    item = store.add_event("joined")
    assert item["id"] == "1"


def test_list_after_garbage_rejected(store):
    store.add_utterance(make_wav(), "alice", 1.0)
    for bad in ("garbage", "", "-1", "1.5", " 1", "9" * 20, True):
        with pytest.raises(StorageError):
            store.list_after("utterances", bad)
    # valid cursors still work
    items, _latest = store.list_after("utterances", "0")
    assert len(items) == 1
    items, _latest = store.list_after("utterances", None)
    assert items == []


def test_parse_wait_seconds():
    from storage import parse_wait_seconds

    assert parse_wait_seconds(None) == 0.0
    assert parse_wait_seconds("") == 0.0
    assert parse_wait_seconds("25") == 25.0
    assert parse_wait_seconds("999") == 30.0  # clamped
    for bad in ("garbage", "-1", "nan", "inf"):
        with pytest.raises(StorageError):
            parse_wait_seconds(bad)


def test_delete_store_dir_removes_data_and_guards_path(tmp_path):
    from storage import delete_store_dir

    store = VoiceBridgeStore(tmp_path / "voice_bridge")
    store.add_utterance(make_wav(), "alice", 1.0)
    store.close()
    assert delete_store_dir(tmp_path / "voice_bridge") is True
    assert not (tmp_path / "voice_bridge").exists()
    assert delete_store_dir(tmp_path / "voice_bridge") is False
    # unexpected directory names are never deleted
    other = tmp_path / "important"
    other.mkdir()
    with pytest.raises(StorageError):
        delete_store_dir(other)
    assert other.exists()


def test_closed_store_rejects_reads_and_writes(store):
    from storage import StoreClosedError

    store.add_utterance(make_wav(), "alice", 1.0)
    store.close()
    with pytest.raises(StoreClosedError):
        store.list_after("utterances", "0")
    with pytest.raises(StoreClosedError):
        store.add_event("joined")
    with pytest.raises(StoreClosedError):
        store.counts()


# -- independent review fixes (user_id / high water / orphans) ---------


def test_utterance_user_id_public_and_sanitized(store):
    item = store.add_utterance(
        make_wav(), "alice", 1.0, user_id="123456789012345678")
    assert item["user_id"] == "123456789012345678"
    items, _ = store.list_after("utterances", "0")
    assert items[0]["user_id"] == "123456789012345678"
    bad = store.add_utterance(make_wav(), "bob", 1.0, user_id="not-an-id")
    assert bad["user_id"] is None
    none_item = store.add_utterance(make_wav(), "carol", 1.0)
    assert none_item["user_id"] is None


def test_joined_event_user_ids_sanitized(store):
    item = store.add_event("joined", {
        "names": ["alice", "bob"],
        "user_ids": ["111", "garbage", "222", "111"],
    })
    assert item["payload"]["user_ids"] == ["111", "222"]
    items, _ = store.list_after("events", "0")
    assert items[0]["payload"]["names"] == ["alice", "bob"]


def test_latest_id_does_not_rewind_when_kind_emptied(tmp_path):
    store = VoiceBridgeStore(tmp_path, max_age_seconds=0.01)
    item = store.add_utterance(make_wav(), "alice", 1.0)
    time.sleep(0.02)
    items, latest = store.list_after("utterances", None)
    assert items == []
    assert latest == item["id"]  # not "0"
    # ... and it survives a reopen (persisted high water).
    reopened = VoiceBridgeStore(tmp_path, max_age_seconds=0.01)
    _items, latest = reopened.list_after("utterances", None)
    assert latest == item["id"]
    # A kind that never had items but where seq advanced (migration
    # floor) also does not report 0.
    _items, latest = reopened.list_after("replies", None)
    assert int(latest) >= int(item["id"])


def test_orphan_audio_files_cleaned_on_startup(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    kept = store.add_utterance(make_wav(), "alice", 1.0)
    orphan = tmp_path / "utterances" / "999.wav"
    orphan.write_bytes(make_wav())
    reply_orphan = tmp_path / "replies" / "998.opus"
    reply_orphan.write_bytes(make_opus())
    unrelated = tmp_path / "utterances" / "notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")
    # Arbitrary dotfiles are not ours to delete; only the generated
    # atomic-write temp name (".<id>.<ext>.tmp-<pid>-<tid>") is.
    dotfile = tmp_path / "utterances" / ".gitkeep"
    dotfile.write_text("keep me too", encoding="utf-8")
    stale_tmp = tmp_path / "utterances" / ".999.wav.tmp-123-456"
    stale_tmp.write_bytes(make_wav())
    reopened = VoiceBridgeStore(tmp_path)
    assert not orphan.exists()
    assert not reply_orphan.exists()
    assert unrelated.exists()  # only generated names are removed
    assert dotfile.exists()
    assert not stale_tmp.exists()
    assert reopened.file_path("utterances", kept["id"]) is not None


def test_deep_event_payload_rejected_not_recursion_error(store):
    deep = current = {}
    for _ in range(200):
        current["a"] = {}
        current = current["a"]
    with pytest.raises(StorageError):
        store.add_event("joined", deep)


def test_deep_corrupt_index_recovers(tmp_path):
    (tmp_path / "index.json").write_text(
        '{"seq": 5, "x": ' + '{"a": ' * 500 + "1" + "}" * 500 + "}",
        encoding="utf-8")
    store = VoiceBridgeStore(tmp_path)  # must not raise RecursionError
    item = store.add_event("joined")
    assert int(item["id"]) > 5


def test_index_item_missing_created_at_does_not_crash_listing(tmp_path):
    (tmp_path / "index.json").write_text(json.dumps({
        "seq": 3,
        "utterances": [{
            "id": "3", "ts": time.time(), "name": "alice",
            "seconds": 1.0, "filename": "3.wav",
            "content_type": "audio/wav",
            "user_id": "123456789012345678",
        }],
        "replies": [],
        "events": [{"id": "2", "ts": time.time(), "type": "joined"}],
    }), encoding="utf-8")
    (tmp_path / "utterances").mkdir(exist_ok=True)
    (tmp_path / "utterances" / "3.wav").write_bytes(make_wav())
    store = VoiceBridgeStore(tmp_path)
    items, latest = store.list_after("utterances", "0")
    assert items[0]["created_at"]  # repaired, not KeyError
    assert items[0]["user_id"] == "123456789012345678"
    assert latest == "3"
    events, _ = store.list_after("events", "0")
    assert events[0]["created_at"]


def test_corrupt_index_recovers_from_bak_without_latest_rewind(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    event = store.add_event("joined", {"names": ["alice"]})
    assert (tmp_path / "index.json.bak").is_file()
    (tmp_path / "index.json").write_text("{broken", encoding="utf-8")
    reopened = VoiceBridgeStore(tmp_path)
    items, latest = reopened.list_after("events", "0")
    # Event-only store: no audio files to recover seq from, so the
    # .bak is what keeps latest_id from rewinding to "0".
    assert latest == event["id"]
    assert [i["id"] for i in items] == [event["id"]]
    assert int(reopened.add_event("left")["id"]) > int(event["id"])


def test_index_artifacts_cleaned_on_startup(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    store.add_event("joined")
    (tmp_path / "index.tmp").write_text("stale", encoding="utf-8")
    (tmp_path / ".index.json.tmp-1-2").write_text("stale", encoding="utf-8")
    for name in ("index.json.corrupt-100", "index.json.corrupt-200",
                 "index.json.corrupt-300"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    VoiceBridgeStore(tmp_path)
    assert not (tmp_path / "index.tmp").exists()
    assert not (tmp_path / ".index.json.tmp-1-2").exists()
    corrupt = sorted(p.name for p in tmp_path.glob("index.json.corrupt-*"))
    assert corrupt == ["index.json.corrupt-300"]  # newest kept only


def test_broken_index_values_do_not_block_startup(tmp_path):
    now = time.time()
    (tmp_path / "index.json").write_text(json.dumps({
        "seq": 10**30,  # huge seq: dropped, derived from items
        "high_water": {"events": 10**30},
        "utterances": [
            {"id": "9" * 5000, "ts": now},          # huge id
            {"id": "5", "ts": 1e308},               # ts overflow
            {"id": "6", "ts": -1e308},
            {"id": "7", "ts": now, "name": "ok",
             "filename": "7.wav", "content_type": "audio/wav"},
        ],
        "replies": [],
        "events": [{"id": "8", "ts": now, "type": "joined"}],
    }), encoding="utf-8")
    (tmp_path / "utterances").mkdir(exist_ok=True)
    (tmp_path / "utterances" / "7.wav").write_bytes(make_wav())
    store = VoiceBridgeStore(tmp_path)  # must not raise
    items, latest = store.list_after("utterances", "0")
    assert [i["id"] for i in items] == ["7"]
    assert latest == "7"
    _events, events_latest = store.list_after("events", None)
    assert events_latest == "8"
    assert int(store.add_event("left")["id"]) == 9


def test_oversized_index_treated_as_corrupt(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    event = store.add_event("joined")
    (tmp_path / "index.json").write_bytes(b" " * (17 * 1024 * 1024))
    reopened = VoiceBridgeStore(tmp_path)  # size cap -> .bak recovery
    _items, latest = reopened.list_after("events", None)
    assert latest == event["id"]


def test_total_size_limit_evicts_oldest(tmp_path):
    wav = make_wav()
    store = VoiceBridgeStore(tmp_path, max_total_bytes=len(wav) * 2)
    a = store.add_utterance(wav, "a", 1.0)
    b = store.add_reply(wav, "b", None, "reply.wav")
    c = store.add_utterance(wav, "c", 1.0)
    utterances, _ = store.list_after("utterances", "0")
    replies, _ = store.list_after("replies", "0")
    assert [i["id"] for i in utterances] == [c["id"]]  # a evicted
    assert [i["id"] for i in replies] == [b["id"]]
    assert store.file_path("utterances", a["id"]) is None
    with pytest.raises(StorageError):
        VoiceBridgeStore(tmp_path / "small",
                         max_total_bytes=10).add_utterance(wav, "x", 1.0)


def test_disk_write_failure_is_typed_and_rolled_back(store, tmp_path):
    from unittest import mock

    from storage import StorageWriteError

    with mock.patch.object(store, "_save",
                           side_effect=OSError("disk full")):
        with pytest.raises(StorageWriteError):
            store.add_utterance(make_wav(), "alice", 1.0)
        with pytest.raises(StorageWriteError):
            store.add_event("joined")
    items, _latest = store.list_after("utterances", "0")
    assert items == []
    assert list((tmp_path / "voice_bridge" / "utterances").iterdir()) == []


def test_read_prune_save_failure_does_not_break_listing(tmp_path):
    from unittest import mock

    store = VoiceBridgeStore(tmp_path, max_age_seconds=0.01)
    item = store.add_utterance(make_wav(), "alice", 1.0)
    time.sleep(0.02)
    with mock.patch.object(store, "_save",
                           side_effect=OSError("disk full")):
        items, latest = store.list_after("utterances", None)
        assert items == [] and latest == item["id"]
        assert store.counts()["utterances"] == 0


def test_collect_capped_chunks_reads_all_partial_chunks():
    # aiohttp StreamReader.read(n) may return only the buffered part;
    # the event body must be assembled from every chunk.
    async def chunks():
        yield b'{"type": "joined",'
        yield b' "names": ["alice"]}'
        yield b""

    raw = asyncio.run(collect_capped_chunks(chunks(), 1024))
    assert raw == b'{"type": "joined", "names": ["alice"]}'


def test_collect_capped_chunks_rejects_over_limit():
    async def chunks():
        yield b"x" * 10
        yield b"y" * 10

    assert asyncio.run(collect_capped_chunks(chunks(), 15)) is None
    assert asyncio.run(collect_capped_chunks(chunks(), 20)) == \
        b"x" * 10 + b"y" * 10


# -- idempotency keys (v0.1) ------------------------------------------

WORKER_KEY = "hybrid-" + "0123456789abcdef" * 2  # vm-worker format


def test_reply_idempotency_key_dedupes_resend(store):
    a = store.add_reply(make_wav(), "こんにちは", "7", "reply.wav",
                        idempotency_key=WORKER_KEY)
    # Resend with different audio/text: stored record wins, no new item
    b = store.add_reply(make_wav(b"\x01\x00" * 480), "別の文", "7",
                        "reply.wav", idempotency_key=WORKER_KEY)
    assert a["id"] == b["id"] and b["text"] == "こんにちは"
    items, latest = store.list_after("replies", "0")
    assert [i["id"] for i in items] == [a["id"]] and latest == a["id"]
    assert "idempotency_key" not in items[0]
    assert "client_id" not in items[0]


def test_idempotency_key_and_client_id_are_same_key_space(store):
    a = store.add_reply(make_wav(), "x", "1", "reply.wav",
                        client_id=WORKER_KEY)
    b = store.add_reply(make_wav(), "x", "1", "reply.wav",
                        idempotency_key=WORKER_KEY)
    assert a["id"] == b["id"]
    # Both spellings with the same value are fine; differing is a 400
    c = store.add_reply(make_wav(), "x", "1", "reply.wav",
                        client_id=WORKER_KEY,
                        idempotency_key=WORKER_KEY)
    assert c["id"] == a["id"]
    with pytest.raises(StorageError):
        store.add_reply(make_wav(), "x", "1", "reply.wav",
                        client_id="key-a", idempotency_key="key-b")


def test_utterance_and_event_idempotency_key(store):
    a = store.add_utterance(make_wav(), "alice", 1.0,
                            idempotency_key="utt-1")
    b = store.add_utterance(make_wav(), "alice", 1.0, client_id="utt-1")
    assert a["id"] == b["id"]
    e1 = store.add_event("joined", {"names": ["alice"]},
                         idempotency_key="evt-1")
    e2 = store.add_event("joined", {"names": ["alice"]},
                         client_id="evt-1")
    assert e1["id"] == e2["id"]
    # Keys are scoped per kind: same key elsewhere is independent
    r = store.add_reply(make_wav(), "x", a["id"], "reply.wav",
                        idempotency_key="utt-1")
    assert r["id"] != a["id"]


def test_expired_item_not_returned_for_same_key(tmp_path):
    store = VoiceBridgeStore(tmp_path / "voice_bridge",
                             max_age_seconds=0.05)
    a = store.add_reply(make_wav(), "old", "1", "reply.wav",
                        idempotency_key=WORKER_KEY)
    e1 = store.add_event("joined", idempotency_key="evt-old")
    time.sleep(0.07)
    # Prune runs before matching: expired records are not resurrected
    b = store.add_reply(make_wav(), "new", "1", "reply.wav",
                        idempotency_key=WORKER_KEY)
    assert b["id"] != a["id"] and b["text"] == "new"
    items, _ = store.list_after("replies", "0")
    assert [i["id"] for i in items] == [b["id"]]
    e2 = store.add_event("joined", idempotency_key="evt-old")
    assert e2["id"] != e1["id"]


def test_idempotency_key_validation(store):
    from storage import validate_idempotency_key

    assert validate_idempotency_key(None) is None
    assert validate_idempotency_key("") is None
    assert validate_idempotency_key(WORKER_KEY) == WORKER_KEY
    assert validate_idempotency_key("a" * 128) == "a" * 128
    for bad in ("a" * 129, "has space", "slash/key", "key\n",
                "日本語", "-leading ok but not this one!", True,
                ["k"], {"k": 1}):
        with pytest.raises(StorageError):
            validate_idempotency_key(bad)
    # Malformed keys are rejected on every add path, not truncated
    with pytest.raises(StorageError):
        store.add_reply(make_wav(), "x", "1", "reply.wav",
                        idempotency_key="a" * 129)
    with pytest.raises(StorageError):
        store.add_utterance(make_wav(), "a", 1.0, client_id="bad key")
    with pytest.raises(StorageError):
        store.add_event("joined", idempotency_key={"k": 1})


def test_in_reply_to_contract_validation(store):
    # Utterance id and joined-event id are both valid grouping ids;
    # existence is not checked (referenced item may be pruned)
    event = store.add_event("joined", {"names": ["alice"]})
    greeting = store.add_reply(make_wav(), "こんにちは", event["id"],
                               "reply.wav")
    assert greeting["in_reply_to"] == event["id"]
    ungrouped = store.add_reply(make_wav(), "x", None, "reply.wav")
    assert ungrouped["in_reply_to"] is None
    assert store.add_reply(make_wav(), "x", "", "reply.wav")[
        "in_reply_to"] is None
    for bad in ("x" * 101, "has space", "a\nb", ["1"], {"id": 1}, True):
        with pytest.raises(StorageError):
            store.add_reply(make_wav(), "x", bad, "reply.wav")


def test_manifest_no_placeholder_documentation():
    import json as _json

    manifest = _json.loads((
        Path(__file__).parent.parent.parent / "custom_components"
        / "voice_bridge" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["documentation"] == \
        "https://github.com/papadenkilab/discord-muse-voice-chat"
    assert manifest["iot_class"] == "local_push"
    assert manifest["version"] == "0.1.3"


def test_opus_utterance_round_trip(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    opus = (b"OggS" + b"\x00" * 23 + b"OpusHead" + b"\x01\x01"
            + b"\x00" * 20)
    item = store.add_utterance(opus, "alice", 1.0,
                               filename="utterance.opus")
    assert item["filename"] == f"{item['id']}.opus"
    assert item["content_type"] == "audio/opus"
    items, _ = store.list_after("utterances", "0")
    assert items[0]["filename"] == f"{item['id']}.opus"
    assert items[0]["content_type"] == "audio/opus"
    # wavも従来どおり、不正形式は拒否
    wav_item = store.add_utterance(make_wav(), "bob", 1.0)
    assert wav_item["content_type"] == "audio/wav"
    try:
        store.add_utterance(b"not audio", "alice", 1.0)
        raise AssertionError("不正形式が通った")
    except StorageError:
        pass


def test_reply_text_roundtrip(store):
    item = store.add_reply_text("こんにちは。", "1",
                                idempotency_key="hybrid-text1")
    assert item["delivery"] == "text"
    assert item["filename"] is None
    assert item["content_type"] == "text/plain"
    assert item["text"] == "こんにちは。"
    assert store.file_path("replies", item["id"]) is None
    items, _ = store.list_after("replies", "0")
    assert items[-1]["delivery"] == "text"
    # 冪等キー再送は重複を作らない
    again = store.add_reply_text("こんにちは。", "1",
                                 idempotency_key="hybrid-text1")
    assert again["id"] == item["id"]
    with pytest.raises(StorageError):
        store.add_reply_text("  ", None)


def test_reply_text_persistence_across_reopen(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    item = store.add_reply_text("テストです。", None)
    reopened = VoiceBridgeStore(tmp_path)
    items, _ = reopened.list_after("replies", "0")
    assert items[0]["id"] == item["id"]
    assert items[0]["delivery"] == "text"
    assert items[0]["filename"] is None


def test_utterance_text_roundtrip(store):
    item = store.add_utterance_text(
        "明日の天気は？", "alice", 1.5, user_id="123",
        idempotency_key="addon-text1", stt_engine="haas-q8_0-intended")
    assert item["delivery"] == "text"
    assert item["filename"] is None
    assert item["content_type"] == "text/plain"
    assert item["text"] == "明日の天気は？"
    assert item["stt_engine"] == "haas-q8_0-intended"
    assert item["user_id"] == "123"
    assert store.file_path("utterances", item["id"]) is None
    items, _ = store.list_after("utterances", "0")
    assert items[-1]["delivery"] == "text"
    assert items[-1]["text"] == "明日の天気は？"
    again = store.add_utterance_text(
        "明日の天気は？", "alice", 1.5,
        idempotency_key="addon-text1")
    assert again["id"] == item["id"]
    with pytest.raises(StorageError):
        store.add_utterance_text("  ", "alice", 1.0)


def test_utterance_text_persistence_across_reopen(tmp_path):
    store = VoiceBridgeStore(tmp_path)
    item = store.add_utterance_text("テストです。", "bob", 2.0,
                                    stt_engine="sensevoice")
    reopened = VoiceBridgeStore(tmp_path)
    items, _ = reopened.list_after("utterances", "0")
    assert items[0]["id"] == item["id"]
    assert items[0]["delivery"] == "text"
    assert items[0]["filename"] is None
    assert items[0]["stt_engine"] == "sensevoice"
