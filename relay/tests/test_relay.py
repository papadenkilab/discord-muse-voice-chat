"""オフライン単体テスト (unittest、外部接続なし)。

実行: python -m unittest discover -s tests -v

同梱構成 (このリポジトリ単体) で全件動く。VMワーカー
(../../vm-worker/hybrid_worker.py) が読める環境では追加で
ワーカー側クライアントとの往復互換も確認する (無ければその1件だけskip)。
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from relay.app import check_environment  # noqa: E402
from relay.audio_decode import (  # noqa: E402
    AudioDecodeError,
    ogg_opus_packets,
    opus_to_pcm48_stereo,
    wav_to_pcm48_stereo,
)
from relay.bridge_server import (  # noqa: E402
    RelayBridgeServer,
    _AuthFailureLimiter,
    _request_log_line,
    parse_multipart,
)
from relay.config import (  # noqa: E402
    ConfigError,
    RelayConfig,
    load_config,
    looks_like_placeholder,
)
from relay.local_bridge import LocalBridge  # noqa: E402
from relay.self_test import TOKEN, _multipart, make_ogg_opus, make_wav  # noqa: E402
from relay.storage import (
    StorageError,
    StorageWriteError,
    VoiceBridgeStore,
)  # noqa: E402
from relay import voice_bot as voice_bot_module  # noqa: E402
from relay.voice_bot import (  # noqa: E402
    MAX_TRACKED_USERS,
    VoiceBot,
    _ffmpeg_env,
    _remember,
    display_name_of,
    encode_utterance_opus,
)

WORKER_DIR = ROOT.parent / "vm-worker"


def raw_request(port: int, request: bytes, host: str = "127.0.0.1") -> bytes:
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(request)
        sock.settimeout(5)
        chunks = []
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\r\n\r\n" in b"".join(chunks):
                    # ヘッダー + Content-Length 分が揃ったら終わり
                    data = b"".join(chunks)
                    head, _, body = data.partition(b"\r\n\r\n")
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            if len(body) >= int(line.split(b":")[1]):
                                return data
        except (TimeoutError, ConnectionResetError):
            pass
        return b"".join(chunks)


class ConfigTest(unittest.TestCase):
    def test_default_bind_is_loopback(self):
        self.assertEqual(RelayConfig().bind_host, "127.0.0.1")
        self.assertEqual(RelayConfig().bind_warnings()[0].find("平文"), -1)

    def test_placeholder_and_non_ascii_token_rejected(self):
        for token in (
                "ここに16文字以上のランダム文字列 (ワーカーと共有する合言葉)",
                "あいうえおかきくけこさしすせそたちつてと",
                "aaaaaaaaaaaaaaaaaaaaaaaa",
                "has space token 123456"):
            with self.assertRaises(ConfigError, msg=token):
                RelayConfig(discord_bot_token="x", voice_channel_id="123",
                            bridge_token=token).validate()

    def test_permission_warnings_for_config_and_tls_key(self):
        if os.name != "posix":
            self.skipTest("POSIX only")
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text("{}", encoding="utf-8")
            key_path = Path(td) / "key.pem"
            key_path.write_text("dummy", encoding="utf-8")
            os.chmod(cfg_path, 0o644)
            os.chmod(key_path, 0o640)
            cfg = RelayConfig(
                base_dir=Path(td), config_path=cfg_path,
                tls_cert_file="cert.pem", tls_key_file="key.pem")
            warnings = cfg.permission_warnings()
            self.assertEqual(len(warnings), 2, warnings)
            self.assertTrue(any("chmod 600" in w for w in warnings))
            os.chmod(cfg_path, 0o600)
            os.chmod(key_path, 0o600)
            self.assertEqual(cfg.permission_warnings(), [])
            # load_config 経由でも config_path が付く
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.config_path, cfg_path)

    def test_example_config_is_rejected(self):
        cfg = load_config(ROOT / "config.example.json")
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_placeholder_exact_and_prefix_rejected(self):
        for token in ("your-token-here", "change-me-please-1234",
                      "<your token>", "xxxxxxxxxxxxxxxxxxxx", "todo",
                      "example", "placeholder-token-1234"):
            self.assertTrue(looks_like_placeholder(token), token)

    def test_legit_token_containing_marker_substrings_accepted(self):
        # 部分一致で弾くと正規のランダムトークンまで拒否してしまう
        for token in ("aB3todoXyZ9exampleQwErTy12",
                      "XxxxxY8kQ2mZpL4vN7sR1tW",
                      "abc<def>ghi1234567890XYZ"):
            self.assertFalse(looks_like_placeholder(token), token)
            RelayConfig(discord_bot_token="real-looking-token",
                        voice_channel_id="123",
                        bridge_token=token).validate()

    def test_allowed_user_ids_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text(json.dumps({
                "discord_bot_token": "real-looking-token",
                "voice_channel_id": "123",
                "bridge_token": TOKEN,
                "allowed_user_ids": [111, "222", 111],
            }), encoding="utf-8")
            cfg = load_config(path)
            cfg.validate()
            self.assertEqual(cfg.allowed_user_id_set, {111, 222})
            path.write_text(json.dumps({
                "discord_bot_token": "real-looking-token",
                "voice_channel_id": "123",
                "bridge_token": TOKEN,
                "allowed_user_ids": ["not-a-number"],
            }), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path).validate()

    def test_check_returns_nonzero_on_bad_config(self):
        self.assertEqual(check_environment(RelayConfig()), 1)


class AudioDecodeTest(unittest.TestCase):
    def test_low_rate_wav_rejected_before_oom(self):
        with self.assertRaises(AudioDecodeError):
            wav_to_pcm48_stereo(make_wav(0.5, rate=100))

    def test_many_channels_rejected(self):
        with self.assertRaises(AudioDecodeError):
            wav_to_pcm48_stereo(make_wav(0.1, rate=16000, channels=2)
                                .replace(b"\x02\x00", b"\x40\x00", 1))

    def test_opus_decoded_size_capped(self):
        ogg = make_ogg_opus([b"\xfc" + b"\x00" * 40] * 3)

        class HugeDecoder:
            def decode(self, packet, fec=False):
                return b"\x00" * 100000

        with self.assertRaises(AudioDecodeError):
            opus_to_pcm48_stereo(ogg, decoder=HugeDecoder())


class MultipartTest(unittest.TestCase):
    def test_trailing_dashes_not_truncated(self):
        payload, ctype = _multipart({"text": "hi"}, "reply.opus", b"abc--")
        fields, data, _ = parse_multipart(payload, ctype)
        self.assertEqual(data, b"abc--")
        self.assertEqual(fields["text"], "hi")


class StorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name) / "data"

    def tearDown(self):
        self._tmp.cleanup()

    def test_store_permissions_are_private(self):
        if os.name != "posix":
            self.skipTest("POSIX only")
        # 旧版が緩い権限で作った既存ディレクトリ/ファイルも絞られる
        (self.base / "utterances").mkdir(parents=True)
        os.chmod(self.base, 0o755)
        os.chmod(self.base / "utterances", 0o755)
        old = self.base / "utterances" / "999.wav"
        old.write_bytes(make_wav(0.1))
        os.chmod(old, 0o644)
        store = VoiceBridgeStore(self.base)
        item = store.add_utterance(make_wav(0.1), "tester", 0.1)
        for path, mode in (
                (self.base, 0o700),
                (self.base / "utterances", 0o700),
                (self.base / "replies", 0o700),
                (self.base / "index.json", 0o600),
                (self.base / "utterances" / f"{item['id']}.wav", 0o600)):
            self.assertEqual(path.stat().st_mode & 0o777, mode, str(path))

    def test_opus_utterance_round_trip(self):
        store = VoiceBridgeStore(self.base)
        opus = make_ogg_opus([b"\xfc\x00\x00"])
        item = store.add_utterance(opus, "tester", 0.1,
                                   filename="utterance.opus")
        self.assertEqual(item["filename"], f"{item['id']}.opus")
        self.assertEqual(item["content_type"], "audio/opus")
        items, _ = store.list_after("utterances", "0")
        self.assertEqual(items[0]["filename"], f"{item['id']}.opus")
        self.assertEqual(items[0]["content_type"], "audio/opus")
        data, filename, content_type = store.read_file_bytes(
            "utterances", item["id"])
        self.assertEqual(data, opus)
        self.assertEqual(filename, f"{item['id']}.opus")
        self.assertEqual(content_type, "audio/opus")
        # wav発話も従来どおり
        wav_item = store.add_utterance(make_wav(0.1), "tester", 0.1)
        self.assertEqual(wav_item["content_type"], "audio/wav")
        # 不正形式は拒否
        with self.assertRaises(StorageError):
            store.add_utterance(b"not audio", "tester", 0.1)

    def test_encode_utterance_opus_fallback(self):
        wav = make_wav(1.0)
        # ffmpegが無ければNone (wavフォールバック)
        self.assertIsNone(encode_utterance_opus(wav, ffmpeg_bin="/nonexistent"))
        self.assertIsNone(encode_utterance_opus(b"not wav"))
        import shutil
        if shutil.which("ffmpeg"):
            opus = encode_utterance_opus(wav)
            self.assertIsNotNone(opus)
            self.assertEqual(opus[:4], b"OggS")
            self.assertIn(b"OpusHead", opus[:128])
            self.assertLess(len(opus), len(wav) // 4)

    def test_read_does_not_rewrite_index(self):
        store = VoiceBridgeStore(self.base)
        store.add_event("joined")
        index = self.base / "index.json"
        before = index.stat().st_mtime_ns
        store.list_after("events", "0")
        store.counts()
        store.wait_for_new_thread("events", "0", 0.1)
        self.assertEqual(index.stat().st_mtime_ns, before)

    def test_corrupt_index_recovers_without_id_reuse(self):
        store = VoiceBridgeStore(self.base)
        first = store.add_utterance(make_wav(0.1), "tester", 0.1)
        (self.base / "index.json").write_text("{broken", encoding="utf-8")
        recovered = VoiceBridgeStore(self.base)
        second = recovered.add_event("left")
        self.assertGreater(int(second["id"]), int(first["id"]))
        self.assertTrue(list(self.base.glob("index.json.corrupt-*")))
        # バックアップから復旧するので発話も残る
        self.assertIsNotNone(
            recovered.file_info("utterances", first["id"]))
        # indexに無い孤児ファイルは起動時に掃除され、seqも巻き戻らない
        orphan = self.base / "utterances" / "999.wav"
        orphan.write_bytes(make_wav(0.1))
        reopened = VoiceBridgeStore(self.base)
        self.assertFalse(orphan.exists())
        self.assertGreater(int(reopened.add_event("joined")["id"]), 999)

    def test_orphan_cleanup_keeps_arbitrary_dotfiles(self):
        store = VoiceBridgeStore(self.base)
        store.add_utterance(make_wav(0.1), "tester", 0.1)
        dotfile = self.base / "utterances" / ".gitkeep"
        dotfile.write_text("keep", encoding="utf-8")
        stale_tmp = self.base / "utterances" / ".999.wav.tmp-123-456"
        stale_tmp.write_bytes(make_wav(0.1))
        VoiceBridgeStore(self.base)
        # 任意のドットファイルは消さない。自前生成のtmp名だけ消す
        self.assertTrue(dotfile.exists())
        self.assertFalse(stale_tmp.exists())

    def test_expired_file_not_returned(self):
        store = VoiceBridgeStore(self.base, max_age_seconds=0.05)
        item = store.add_utterance(make_wav(0.1), "tester", 0.1)
        self.assertIsNotNone(store.file_info("utterances", item["id"]))
        time.sleep(0.08)
        self.assertIsNone(store.file_info("utterances", item["id"]))
        self.assertIsNone(store.read_file_bytes("utterances", item["id"]))
        self.assertEqual(store.counts()["utterances"], 0)

    def test_event_limits(self):
        store = VoiceBridgeStore(self.base)
        with self.assertRaises(StorageError):
            store.add_event("joined", {"blob": "x" * 20000})
        deep = current = {}
        for _ in range(30):
            current["a"] = {}
            current = current["a"]
        with self.assertRaises(StorageError):
            store.add_event("joined", deep)
        with self.assertRaises(StorageError):
            store.add_event("joined", {"seconds": float("nan")})

    def test_seconds_sanitized(self):
        store = VoiceBridgeStore(self.base)
        item = store.add_utterance(make_wav(0.1), "t", float("nan"))
        items, _ = store.list_after("utterances", "0")
        self.assertEqual(items[0]["seconds"], 0.0)
        self.assertEqual(item["seconds"], 0.0)

    def test_utterance_user_id_and_joined_user_ids(self):
        store = VoiceBridgeStore(self.base)
        item = store.add_utterance(
            make_wav(0.1), "tester", 0.1,
            user_id="123456789012345678")
        self.assertEqual(item["user_id"], "123456789012345678")
        items, _ = store.list_after("utterances", "0")
        self.assertEqual(items[0]["user_id"], "123456789012345678")
        bad = store.add_utterance(make_wav(0.1), "t", 0.1,
                                  user_id="not-an-id")
        self.assertIsNone(bad["user_id"])
        event = store.add_event("joined", {
            "names": ["a", "b"],
            "user_ids": ["111", "garbage", "222", "111"]})
        self.assertEqual(event["payload"]["user_ids"], ["111", "222"])

    def test_latest_id_does_not_rewind_when_kind_emptied(self):
        store = VoiceBridgeStore(self.base, max_age_seconds=0.05)
        item = store.add_utterance(make_wav(0.1), "tester", 0.1)
        time.sleep(0.08)
        items, latest = store.list_after("utterances", None)
        self.assertEqual(items, [])
        self.assertEqual(latest, item["id"])  # 0 へ巻き戻らない
        reopened = VoiceBridgeStore(self.base, max_age_seconds=0.05)
        _items, latest = reopened.list_after("utterances", None)
        self.assertEqual(latest, item["id"])

    def test_index_item_missing_created_at_repaired(self):
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "index.json").write_text(json.dumps({
            "seq": 3,
            "utterances": [{
                "id": "3", "ts": time.time(), "name": "t",
                "seconds": 0.1, "filename": "3.wav",
                "content_type": "audio/wav", "user_id": "111"}],
            "replies": [], "events": [],
        }), encoding="utf-8")
        (self.base / "utterances").mkdir(exist_ok=True)
        (self.base / "utterances" / "3.wav").write_bytes(make_wav(0.1))
        store = VoiceBridgeStore(self.base)
        items, latest = store.list_after("utterances", "0")
        self.assertTrue(items[0]["created_at"])
        self.assertEqual(items[0]["user_id"], "111")
        self.assertEqual(latest, "3")


class VoiceBotUnitTest(unittest.TestCase):
    def make_bot(self, allowed=None):
        cfg = RelayConfig(discord_bot_token="x", voice_channel_id="123",
                          bridge_token=TOKEN, vad_engine="energy",
                          allowed_user_ids=allowed or [])
        return VoiceBot(cfg, bridge=None)

    def test_allowlist_and_bot_exclusion(self):
        human = SimpleNamespace(id=1, bot=False, display_name="a")
        other = SimpleNamespace(id=2, bot=False, display_name="b")
        bot = SimpleNamespace(id=3, bot=True, display_name="bot")
        self.assertTrue(VoiceBot.is_allowed_speaker(human, {1}))
        self.assertFalse(VoiceBot.is_allowed_speaker(other, {1}))
        self.assertFalse(VoiceBot.is_allowed_speaker(bot, set()))
        self.assertEqual(
            VoiceBot.count_humans([human, other, bot], None, {1}), 1)
        self.assertEqual(
            VoiceBot.human_names([human, other, bot], None, {1}), ["a"])

    def test_on_pcm_ignores_bots_and_unlisted(self):
        bot = self.make_bot(allowed=["1"])
        bot.on_pcm(SimpleNamespace(id=2, bot=False), b"\x00" * 3840)
        bot.on_pcm(SimpleNamespace(id=1, bot=True), b"\x00" * 3840)
        self.assertEqual(bot.segmenters, {})
        self.assertEqual(bot.names, {})

    def test_queue_cap_drops_oldest(self):
        async def run():
            bot = self.make_bot()
            for i in range(30):
                bot._enqueue_nowait(1, bytes([i]) * 4)
            self.assertEqual(bot.queue.qsize(), 20)
            _uid, pcm, _at, _name = bot.queue.get_nowait()
            self.assertEqual(pcm, bytes([10]) * 4)  # 古い10件が破棄済み

        asyncio.run(run())

    def test_ffmpeg_fallback_uses_protocol_whitelist(self):
        import types
        captured = {}

        class FakeFFmpegPCMAudio:
            def __init__(self, name, executable=None, env=None,
                         before_options=None):
                captured.update(name=name, executable=executable,
                                env=env, before_options=before_options)

        fake_discord = types.ModuleType("discord")
        fake_discord.PCMAudio = object
        fake_discord.FFmpegPCMAudio = FakeFFmpegPCMAudio
        saved = sys.modules.get("discord")
        sys.modules["discord"] = fake_discord
        orig_which = voice_bot_module.shutil.which
        voice_bot_module.shutil.which = lambda _name: "/usr/bin/ffmpeg"
        try:
            bot = self.make_bot()
            # 自前デコード不可 (mp3想定) で ffmpeg フォールバックへ
            _source, tmp_path = bot._make_audio_source(
                {"filename": "reply.mp3"}, b"not-a-wav")
            try:
                self.assertEqual(captured["before_options"],
                                 "-protocol_whitelist file,pipe")
                self.assertIsNotNone(captured["env"])
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        finally:
            voice_bot_module.shutil.which = orig_which
            if saved is None:
                sys.modules.pop("discord", None)
            else:
                sys.modules["discord"] = saved

    def test_remember_cap(self):
        tracked: dict = {}
        for i in range(1500):
            _remember(tracked, str(i))
        self.assertEqual(len(tracked), 1000)
        self.assertNotIn("0", tracked)

    def test_retry_recovers(self):
        async def run():
            attempts = 0

            async def flaky():
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise OSError("transient")
                return "ok"

            result = await VoiceBot._with_retry("test", flaky)
            self.assertEqual(result, "ok")
            self.assertEqual(attempts, 3)

        asyncio.run(run())

    def test_display_name_source_unified(self):
        # joined の names と発話の name は同じ出所 (display_name優先)
        user = SimpleNamespace(id=1, bot=False, display_name="nick",
                               global_name="global", name="username")
        self.assertEqual(display_name_of(user), "nick")
        self.assertEqual(VoiceBot.human_members([user]), [("nick", "1")])
        bot = self.make_bot()
        bot.on_pcm(user, b"\x00" * 3840)
        self.assertEqual(bot.names[1], "nick")
        # display_name が無ければ global_name → name の順
        self.assertEqual(
            display_name_of(SimpleNamespace(global_name="g", name="u")),
            "g")
        self.assertEqual(
            display_name_of(SimpleNamespace(name="u")), "u")

    def test_cancel_reply_tasks_wait_is_capped(self):
        async def run():
            bot = self.make_bot()
            stop = asyncio.Event()

            async def stubborn():
                # cancel を無視し続けるタスク
                while not stop.is_set():
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        continue

            task = asyncio.create_task(stubborn())
            await asyncio.sleep(0.05)  # 開始前にcancelすると即死する
            bot._reply_poll_task = task
            old = voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS
            voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS = 0.05
            try:
                # 上限で戻る (無期限に待たない)
                await asyncio.wait_for(bot._cancel_reply_tasks(), 2)
            finally:
                voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS = old
            self.assertIn(task, bot._stale_reply_tasks)
            stop.set()
            await asyncio.wait_for(task, 2)
            self.assertNotIn(task, bot._stale_reply_tasks)

        asyncio.run(run())

    def test_human_members_names_and_ids_aligned(self):
        # 同名の別人がいても落とさず、names/user_ids が対応する
        a = SimpleNamespace(id=1, bot=False, display_name="same")
        b = SimpleNamespace(id=2, bot=False, display_name="same")
        dup = SimpleNamespace(id=1, bot=False, display_name="same")
        bot = SimpleNamespace(id=3, bot=True, display_name="bot")
        self.assertEqual(
            VoiceBot.human_members([a, b, dup, bot]),
            [("same", "1"), ("same", "2")])

    def test_speaker_cap_evicts_oldest_instead_of_ignoring_new(self):
        bot = self.make_bot()
        pcm = b"\x00" * 3840
        for uid in range(1, MAX_TRACKED_USERS + 1):
            bot.on_pcm(SimpleNamespace(id=uid, bot=False), pcm)
        self.assertEqual(len(bot.names), MAX_TRACKED_USERS)
        # 上限到達後の新規話者も受け付ける (最古が追い出される)
        new_uid = MAX_TRACKED_USERS + 100
        bot.on_pcm(SimpleNamespace(id=new_uid, bot=False), pcm)
        self.assertIn(new_uid, bot.names)
        self.assertIn(new_uid, bot.segmenters)
        self.assertEqual(len(bot.names), MAX_TRACKED_USERS)
        self.assertNotIn(1, bot.names)
        self.assertNotIn(1, bot.segmenters)
        # 直近に話した話者は LRU で残る
        bot.on_pcm(SimpleNamespace(id=2, bot=False), pcm)
        bot.on_pcm(SimpleNamespace(id=new_uid + 1, bot=False), pcm)
        self.assertIn(2, bot.names)

    def test_idle_speakers_cleaned_up(self):
        bot = self.make_bot()
        bot.on_pcm(SimpleNamespace(id=1, bot=False), b"\x00" * 3840)
        with bot._audio_lock:
            bot._cleanup_idle_speakers_locked(
                bot._last_seen[1] + 10000)
        self.assertEqual(bot.names, {})
        self.assertEqual(bot.segmenters, {})

    def test_reply_id_rewind_clears_processed_and_discarded(self):
        bot = self.make_bot()
        bot.last_reply_id = "100"
        bot.processed_reply_ids["5"] = None
        bot._discarded_reply_ids["6"] = None
        bot._discarded_in_reply_to["7"] = None
        self.assertTrue(bot._handle_reply_id_rewind("10"))
        self.assertEqual(bot.last_reply_id, "10")
        self.assertEqual(bot.processed_reply_ids, {})
        self.assertEqual(bot._discarded_reply_ids, {})
        self.assertEqual(bot._discarded_in_reply_to, {})
        self.assertFalse(bot._handle_reply_id_rewind("10"))
        self.assertFalse(bot._handle_reply_id_rewind("garbage"))

    def test_ffmpeg_env_excludes_secrets(self):
        env = _ffmpeg_env({
            "PATH": "/usr/bin",
            "DISCORD_BOT_TOKEN": "secret",
            "RELAY_BRIDGE_TOKEN": "secret",
            "HOME": "/home/someone",
        })
        self.assertEqual(env, {"PATH": "/usr/bin"})


class RelayApiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = VoiceBridgeStore(Path(self._tmp.name) / "data")
        self.server = RelayBridgeServer(
            self.store, TOKEN, host="127.0.0.1", port=0)
        self.server.start()
        self.port = self.server.port

    def tearDown(self):
        self.server.shutdown()
        self._tmp.cleanup()

    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def test_health_and_keepalive(self):
        conn = self.conn()
        for _ in range(2):  # 同一接続で2回 (keep-alive)
            conn.request("GET", "/api/voice_bridge/health",
                         headers={"Authorization": f"Bearer {TOKEN}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read())["status"], "ok")
        conn.close()

    def test_auth_before_body_and_connection_close(self):
        # 本文を送らなくても 401 が返り、接続は閉じられる
        response = raw_request(
            self.port,
            b"POST /api/voice_bridge/event HTTP/1.1\r\n"
            b"Host: x\r\nContent-Length: 1000000\r\n\r\n")
        self.assertIn(b"401", response.split(b"\r\n")[0])
        self.assertIn(b"connection: close", response.lower())

    def test_non_ascii_auth_header_is_401_not_crash(self):
        response = raw_request(
            self.port,
            "GET /api/voice_bridge/health HTTP/1.1\r\nHost: x\r\n"
            "Authorization: Bearer あいうえおかきくけこ\r\n\r\n"
            .encode("utf-8"))
        self.assertIn(b"401", response.split(b"\r\n")[0])

    def test_oversized_body_413_and_close(self):
        response = raw_request(
            self.port,
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Content-Length: 1000000\r\n\r\n")
        self.assertIn(b"413", response.split(b"\r\n")[0])
        self.assertIn(b"connection: close", response.lower())

    def test_chunked_event_upload(self):
        body = json.dumps({"type": "joined", "names": ["t"]}).encode()
        request = (
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
        response = raw_request(self.port, request)
        self.assertIn(b"200", response.split(b"\r\n")[0])

    def test_chunked_long_size_line_rejected(self):
        request = (
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + b"f" * 20000 + b"\r\n")
        response = raw_request(self.port, request)
        self.assertIn(b"400", response.split(b"\r\n")[0])

    def test_expect_100_not_sent_before_auth(self):
        response = raw_request(
            self.port,
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: 10\r\nExpect: 100-continue\r\n\r\n")
        self.assertIn(b"401", response.split(b"\r\n")[0])
        self.assertNotIn(b"100 Continue", response)

    def test_chunked_trailer_within_limit_ok(self):
        body = json.dumps({"type": "joined", "names": ["t"]}).encode()
        request = (
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n"
            + b"X-Trailer: 1\r\n\r\n")
        response = raw_request(self.port, request)
        self.assertIn(b"200", response.split(b"\r\n")[0])

    def test_chunked_trailer_over_limit_rejected_and_closed(self):
        # トレーラー行数が上限を超えたら成功扱いにしない。未読行が
        # 次リクエストとして解釈される keep-alive 汚染防止のため
        # 400 + Connection: close で切断する。
        body = json.dumps({"type": "joined", "names": ["t"]}).encode()
        trailers = b"".join(b"X-Trailer-%d: 1\r\n" % i for i in range(40))
        request = (
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n"
            + trailers + b"\r\n")
        response = raw_request(self.port, request)
        self.assertIn(b"400", response.split(b"\r\n")[0])
        self.assertIn(b"connection: close", response.lower())

    def test_chunked_oversized_rejected(self):
        request = (
            b"POST /api/voice_bridge/event HTTP/1.1\r\nHost: x\r\n"
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + b"186a0\r\n")  # 100000バイト宣言 (event上限超)
        response = raw_request(self.port, request)
        self.assertIn(b"413", response.split(b"\r\n")[0])

    def test_event_deep_and_nan_rejected(self):
        conn = self.conn()
        headers = {"Authorization": f"Bearer {TOKEN}",
                   "Content-Type": "application/json"}
        deep = b'{"type":"joined","x":' + b'{"a":' * 200 + b'1' \
            + b'}' * 200 + b'}'
        conn.request("POST", "/api/voice_bridge/event", deep, headers)
        self.assertIn(conn.getresponse().status, (400, 413))
        conn = self.conn()
        conn.request("POST", "/api/voice_bridge/event",
                     b'{"type":"joined","seconds":NaN}', headers)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()
        conn.close()

    def test_auth_failure_rate_limit(self):
        conn = self.conn()
        statuses = []
        for _ in range(12):
            conn = self.conn()
            conn.request("GET", "/api/voice_bridge/health",
                         headers={"Authorization": "Bearer wrong-wrong"})
            resp = conn.getresponse()
            statuses.append(resp.status)
            resp.read()
            conn.close()
        self.assertIn(429, statuses)
        # 制限中は正しいトークンでも 429
        conn = self.conn()
        conn.request("GET", "/api/voice_bridge/health",
                     headers={"Authorization": f"Bearer {TOKEN}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 429)
        resp.read()
        conn.close()

    def test_auth_success_does_not_reset_failure_limit(self):
        limiter = _AuthFailureLimiter(limit=3, window=60.0)
        for _ in range(2):
            limiter.record_failure("192.0.2.1")
        limiter.record_success("192.0.2.1")
        # 成功で履歴が消えないので、もう1回失敗で制限に達する
        limiter.record_failure("192.0.2.1")
        self.assertTrue(limiter.is_limited("192.0.2.1"))

    def test_expect_while_limited_is_429_and_does_not_extend(self):
        for _ in range(12):
            conn = self.conn()
            conn.request("GET", "/api/voice_bridge/health",
                         headers={"Authorization": "Bearer wrong-wrong"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
        # 制限中の Expect は 401 でなく 429 で、失敗も積み増さない
        response = raw_request(
            self.port,
            b"POST /api/voice_bridge/event HTTP/1.1\r\n"
            b"Host: x\r\nContent-Length: 10\r\n"
            b"Expect: 100-continue\r\n\r\n")
        self.assertIn(b"429", response.split(b"\r\n")[0])
        self.assertNotIn(b"100 Continue", response)

    def test_connection_limit(self):
        with tempfile.TemporaryDirectory() as td:
            store = VoiceBridgeStore(Path(td) / "data")
            server = RelayBridgeServer(
                store, TOKEN, host="127.0.0.1", port=0, max_connections=2)
            server.start()
            held = []
            try:
                for _ in range(2):
                    sock = socket.create_connection(
                        ("127.0.0.1", server.port), timeout=5)
                    # ヘッダー途中まで送って接続を保持する (slowloris型)
                    sock.sendall(b"GET /api/voice_bridge/health HTTP/1.1\r\n")
                    held.append(sock)
                time.sleep(0.3)
                response = raw_request(
                    server.port,
                    b"GET /api/voice_bridge/health HTTP/1.1\r\n"
                    b"Host: x\r\n"
                    + f"Authorization: Bearer {TOKEN}\r\n\r\n".encode())
                self.assertIn(b"503", response.split(b"\r\n")[0])
            finally:
                for sock in held:
                    sock.close()
                server.shutdown()

    def test_ipv6_bind(self):
        with tempfile.TemporaryDirectory() as td:
            store = VoiceBridgeStore(Path(td) / "data")
            try:
                server = RelayBridgeServer(
                    store, TOKEN, host="::1", port=0)
            except OSError as e:
                self.skipTest(f"IPv6が使えない環境: {e}")
            server.start()
            try:
                self.assertTrue(server.base_url.startswith("http://[::1]:"))
                parsed = urllib.parse.urlparse(server.base_url)
                conn = http.client.HTTPConnection(
                    "::1", parsed.port, timeout=5)
                conn.request("GET", "/api/voice_bridge/health",
                             headers={"Authorization": f"Bearer {TOKEN}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                resp.read()
                conn.close()
            finally:
                server.shutdown()

    def test_garbage_after_and_wait_rejected_400(self):
        conn = self.conn()
        headers = {"Authorization": f"Bearer {TOKEN}"}
        for path in ("/api/voice_bridge/utterances?after=garbage",
                     "/api/voice_bridge/replies?after=-1",
                     "/api/voice_bridge/events?after=",
                     "/api/voice_bridge/events?after=0&wait=garbage",
                     "/api/voice_bridge/events?after=0&wait=-5"):
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 400, path)
            resp.read()
        conn.request("GET", "/api/voice_bridge/events?after=0",
                     headers=headers)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        resp.read()
        conn.close()
        with self.assertRaises(StorageError):
            self.store.list_after("events", "garbage")

    def test_no_server_version_header(self):
        response = raw_request(
            self.port,
            b"GET /api/voice_bridge/health HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b"401", response.split(b"\r\n")[0])
        self.assertNotIn(b"server:", response.lower())
        conn = self.conn()
        conn.request("GET", "/api/voice_bridge/health",
                     headers={"Authorization": f"Bearer {TOKEN}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.getheader("Server"))
        resp.read()
        conn.close()

    def test_client_id_dedupes_retried_posts(self):
        conn = self.conn()
        headers = {"Authorization": f"Bearer {TOKEN}",
                   "Content-Type": "application/json"}
        body = json.dumps({"type": "joined", "names": ["t"],
                           "client_id": "evt-1"}).encode()
        ids = []
        for _ in range(2):
            conn.request("POST", "/api/voice_bridge/event", body, headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            ids.append(json.loads(resp.read())["id"])
        self.assertEqual(ids[0], ids[1])
        events, _latest = self.store.list_after("events", "0")
        self.assertEqual(len(events), 1)
        self.assertNotIn("client_id", events[0])
        self.assertNotIn("client_id", events[0].get("payload") or {})
        conn.close()
        # ストア直結 (発話・返答) でも同じ
        a = self.store.add_utterance(make_wav(0.1), "t", 0.1,
                                     client_id="u-1")
        b = self.store.add_utterance(make_wav(0.1), "t", 0.1,
                                     client_id="u-1")
        self.assertEqual(a["id"], b["id"])

    def test_idempotency_key_dedupes_retried_posts(self):
        # ワーカー形式: idempotency_key フィールド + Idempotency-Key
        # ヘッダー (hybrid-<32桁hex>)。同じキーの再送は重複保存しない
        key = "hybrid-" + "a" * 32
        conn = self.conn()
        payload, ctype = _multipart(
            {"text": "こんにちは", "in_reply_to": "1",
             "idempotency_key": key},
            "reply.wav", make_wav(0.1))
        ids = []
        for _ in range(2):
            conn.request("POST", "/api/voice_bridge/reply", payload,
                         {"Authorization": f"Bearer {TOKEN}",
                          "Content-Type": ctype,
                          "Idempotency-Key": key})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            ids.append(json.loads(resp.read())["id"])
        self.assertEqual(ids[0], ids[1])
        replies, _latest = self.store.list_after("replies", "0")
        self.assertEqual(len(replies), 1)
        # ヘッダーだけでも同じキーとして重複判定する
        payload, ctype = _multipart(
            {"text": "こんにちは", "in_reply_to": "1"},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype, "Idempotency-Key": key})
        resp = conn.getresponse()
        self.assertEqual(json.loads(resp.read())["id"], ids[0])
        # 違うキーは別項目
        payload, ctype = _multipart(
            {"text": "こんにちは", "in_reply_to": "1",
             "idempotency_key": "hybrid-" + "b" * 32},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype})
        resp = conn.getresponse()
        self.assertNotEqual(json.loads(resp.read())["id"], ids[0])
        replies, _latest = self.store.list_after("replies", "0")
        self.assertEqual(len(replies), 2)
        # utterance / event も同じ扱い (event はペイロードへ残さない)
        payload, ctype = _multipart(
            {"name": "t", "seconds": "0.1", "idempotency_key": "u-key"},
            "utterance.wav", make_wav(0.1))
        utterance_ids = []
        for _ in range(2):
            conn.request("POST", "/api/voice_bridge/utterance", payload,
                         {"Authorization": f"Bearer {TOKEN}",
                          "Content-Type": ctype})
            resp = conn.getresponse()
            utterance_ids.append(json.loads(resp.read())["id"])
        self.assertEqual(utterance_ids[0], utterance_ids[1])
        self.assertEqual(
            len(self.store.list_after("utterances", "0")[0]), 1)
        event_ids = []
        for _ in range(2):
            conn.request(
                "POST", "/api/voice_bridge/event",
                json.dumps({"type": "joined", "names": ["t"],
                            "idempotency_key": "e-key"}).encode(),
                {"Authorization": f"Bearer {TOKEN}",
                 "Content-Type": "application/json"})
            resp = conn.getresponse()
            event_ids.append(json.loads(resp.read())["id"])
        self.assertEqual(event_ids[0], event_ids[1])
        events, _latest = self.store.list_after("events", "0")
        self.assertEqual(len(events), 1)
        self.assertNotIn("idempotency_key", events[0].get("payload") or {})
        # フィールドとヘッダーが食い違う/形式不正は400 (黙って選ばない)
        payload, ctype = _multipart(
            {"text": "x", "idempotency_key": "key-a"},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype, "Idempotency-Key": "key-b"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()
        payload, ctype = _multipart(
            {"text": "x", "idempotency_key": "bad key with spaces"},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()
        # 末尾改行キーも400 ("$" 正規表現だとすり抜けていた)
        payload, ctype = _multipart(
            {"text": "x", "idempotency_key": "key-a\n"},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()
        # client_id と idempotency_key の食い違いも400 (同一キー空間)
        payload, ctype = _multipart(
            {"text": "x", "client_id": "key-a",
             "idempotency_key": "key-b"},
            "reply.wav", make_wav(0.1))
        conn.request("POST", "/api/voice_bridge/reply", payload,
                     {"Authorization": f"Bearer {TOKEN}",
                      "Content-Type": ctype})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        resp.read()
        conn.close()

    def test_store_idempotency_key_validation(self):
        # ストア直結でも切り詰めず拒否する (HA統合・Android版と同一)。
        # 旧実装は128文字で切り詰め、別キーが衝突しえた
        with self.assertRaises(StorageError):
            self.store.add_reply(make_wav(0.1), "x", None, "reply.wav",
                                 client_id="k" * 129)
        with self.assertRaises(StorageError):
            self.store.add_event("joined", client_id="bad key")
        # 再送本文が壊れていても既存項目を返す (本文検証より先に判定)
        first = self.store.add_reply(make_wav(0.1), "x", None,
                                     "reply.wav", client_id="retry-1")
        again = self.store.add_reply(b"not audio", "y", None,
                                     "reply.mp3", client_id="retry-1")
        self.assertEqual(again["id"], first["id"])

    def test_expired_dedup_item_is_not_returned(self):
        # 期限切れ項目は重複として返さず、再送を新規保存する
        with tempfile.TemporaryDirectory() as td:
            store = VoiceBridgeStore(Path(td) / "data",
                                     max_age_seconds=60)
            first = store.add_reply(make_wav(0.1), "x", None,
                                    "reply.wav", client_id="k1")
            event = store.add_event("joined", client_id="k2")
            for kind in ("replies", "events"):
                for item in store._index[kind]:
                    item["ts"] -= 3600  # 期限切れにする
            second = store.add_reply(make_wav(0.1), "x", None,
                                     "reply.wav", client_id="k1")
            self.assertNotEqual(first["id"], second["id"])
            replies, _latest = store.list_after("replies", "0")
            self.assertEqual([r["id"] for r in replies], [second["id"]])
            event2 = store.add_event("joined", client_id="k2")
            self.assertNotEqual(event["id"], event2["id"])
            events, _latest = store.list_after("events", "0")
            self.assertEqual([e["id"] for e in events], [event2["id"]])

    def test_short_bridge_token_rejected_standalone(self):
        # config を通さない単体組み立てでも16文字未満は起動しない
        with self.assertRaises(ValueError):
            RelayBridgeServer(self.store, "x" * 15,
                              host="127.0.0.1", port=0)
        with self.assertRaises(ValueError):
            RelayBridgeServer(self.store, "", host="127.0.0.1", port=0)
        server = RelayBridgeServer(self.store, "x" * 16,
                                   host="127.0.0.1", port=0)
        server.start()
        server.shutdown()

    def test_request_log_suppression(self):
        self.assertIsNone(_request_log_line("GET", "/x", 200, now=1000.0))
        line = _request_log_line("GET", "/log-test-path", 401,
                                 now=1000.0)
        self.assertIn("401", line)
        self.assertIsNone(_request_log_line(
            "GET", "/log-test-path", 401, now=1001.0))
        line = _request_log_line("GET", "/log-test-path", 401,
                                 now=1061.0)
        self.assertIn("抑制", line)

    def test_worker_client_roundtrip(self):
        if not (WORKER_DIR / "hybrid_worker.py").is_file():
            self.skipTest("hybrid_worker.py が無い環境 (任意の互換確認)")
        sys.path.insert(0, str(WORKER_DIR))
        try:
            import hybrid_worker
        except Exception as e:  # noqa: BLE001
            self.skipTest(f"hybrid_worker を import できない: {e!r}")

        client = hybrid_worker.RelayVoiceBridge(self.server.base_url, TOKEN)
        self.assertTrue(client.health_ok())
        wrong = hybrid_worker.RelayVoiceBridge(
            self.server.base_url, "wrong-token-wrong-token")
        self.assertFalse(wrong.health_ok())

        local = LocalBridge(self.store)

        async def bot_side():
            await local.post_event("joined", {"names": ["tester"]})
            return await local.post_utterance(
                "tester", 0.5, make_wav(0.5))

        utterance_id = asyncio.run(bot_side())
        events, _latest = client.fetch_events(after=0)
        self.assertEqual(events[0]["type"], "joined")
        self.assertEqual(events[0]["payload"]["names"], ["tester"])
        utterances, _latest = client.fetch_utterances(after=0)
        self.assertEqual(str(utterances[0]["id"]), str(utterance_id))
        wav = client.download_utterance(utterance_id)
        self.assertEqual(wav, make_wav(0.5))

        with tempfile.TemporaryDirectory() as td:
            reply_path = Path(td) / "reply.opus"
            reply_path.write_bytes(make_ogg_opus([b"\xfc" + b"\x00" * 40]))
            self.assertTrue(
                client.post_reply(reply_path, "こんにちは", utterance_id))

        async def bot_receive():
            replies, latest = await local.fetch_replies(after=None)
            self.assertEqual(replies, [])
            replies, _ = await local.fetch_replies(after=0)
            data = await local.download_reply(replies[0]["id"])
            return replies, data

        replies, data = asyncio.run(bot_receive())
        self.assertEqual(replies[0]["text"], "こんにちは")
        self.assertTrue(data.startswith(b"OggS"))

    def test_real_opus_file_packets(self):
        fillers = sorted((WORKER_DIR / "fillers").glob("*.opus"))
        if not fillers:
            self.skipTest("実opusサンプルが無い環境 (任意の互換確認)")
        packets = ogg_opus_packets(fillers[0].read_bytes())
        self.assertGreater(len(packets), 5)
        self.assertTrue(all(packets))


class HardeningTest(unittest.TestCase):
    """再々レビュー残件: 破損index・総容量・満杯・ログ・期限・設定上限。"""

    def make_bot(self, bridge=None):
        cfg = RelayConfig(discord_bot_token="x", voice_channel_id="123",
                          bridge_token=TOKEN)
        return VoiceBot(cfg, bridge=bridge)

    def test_config_input_limits(self):
        base = dict(discord_bot_token="x", voice_channel_id="123",
                    bridge_token=TOKEN)
        with self.assertRaises(ConfigError):
            RelayConfig(**base, data_dir="").validate()
        with self.assertRaises(ConfigError):
            RelayConfig(**base, data_dir="   ").validate()
        with self.assertRaises(ConfigError):
            RelayConfig(**base, allowed_user_ids=[
                str(i + 1) for i in range(101)]).validate()
        with self.assertRaises(ConfigError):
            RelayConfig(**base,
                        allowed_user_ids=["1" * 21]).validate()
        with self.assertRaises(ConfigError):
            RelayConfig(**base, allowed_user_ids=["0"]).validate()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text(json.dumps({
                **base,
                "allowed_user_ids": [str(i + 1) for i in range(101)],
            }), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)
            path.write_bytes(b" " * (1024 * 1024 + 1))
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_allowed_user_id_set_cached(self):
        cfg = RelayConfig(allowed_user_ids=["111", "222"])
        first = cfg.allowed_user_id_set
        self.assertIs(first, cfg.allowed_user_id_set)  # 再構築しない
        cfg.allowed_user_ids = ["333"]
        self.assertEqual(cfg.allowed_user_id_set, {333})
        human = SimpleNamespace(id=333, bot=False)
        self.assertTrue(VoiceBot.is_allowed_speaker(
            human, cfg.allowed_user_id_set))

    def test_broken_index_values_do_not_block_startup(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "data"
            base.mkdir(parents=True)
            now = time.time()
            (base / "index.json").write_text(json.dumps({
                "seq": 10**30,
                "high_water": {"events": 10**30},
                "utterances": [
                    {"id": "9" * 5000, "ts": now},
                    {"id": "5", "ts": 1e308},
                    {"id": "7", "ts": now, "name": "ok",
                     "filename": "7.wav",
                     "content_type": "audio/wav"},
                ],
                "replies": [],
                "events": [{"id": "8", "ts": now, "type": "joined"}],
            }), encoding="utf-8")
            (base / "utterances").mkdir()
            (base / "utterances" / "7.wav").write_bytes(make_wav(0.1))
            store = VoiceBridgeStore(base)  # 起動不能にならない
            items, latest = store.list_after("utterances", "0")
            self.assertEqual([i["id"] for i in items], ["7"])
            self.assertEqual(latest, "7")
            self.assertEqual(
                store.list_after("events", None)[1], "8")
            self.assertEqual(int(store.add_event("left")["id"]), 9)
            # サイズ上限超の index は破損扱いで .bak から復旧
            (base / "index.json").write_bytes(b" " * (17 * 1024 * 1024))
            reopened = VoiceBridgeStore(base)
            self.assertEqual(
                reopened.list_after("events", None)[1], "9")

    def test_index_unknown_key_nan_infinity_removed(self):
        # 未知キーの NaN/Infinity で保存時に落ちない (除去して保存)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "data"
            (base / "utterances").mkdir(parents=True)
            (base / "utterances" / "7.wav").write_bytes(make_wav(0.1))
            now = time.time()
            (base / "index.json").write_text(
                '{"seq": 8, "utterances": [{"id": "7", "ts": %r,'
                ' "name": "ok", "filename": "7.wav",'
                ' "content_type": "audio/wav",'
                ' "unknown_nan": NaN, "unknown_inf": Infinity,'
                ' "unknown_nested": {"a": [NaN, -Infinity]}}],'
                ' "replies": [],'
                ' "events": [{"id": "8", "ts": %r, "type": "joined",'
                ' "payload": {"names": ["t"]}, "extra": NaN}]}'
                % (now, now), encoding="utf-8")
            store = VoiceBridgeStore(base)  # 起動・保存で落ちない
            items, _latest = store.list_after("utterances", "0")
            self.assertEqual([i["id"] for i in items], ["7"])
            added = store.add_event("left")  # 保存経路も落ちない
            self.assertEqual(int(added["id"]), 9)
            saved = json.loads(
                (base / "index.json").read_text(encoding="utf-8"))
            for kind in ("utterances", "events"):
                for item in saved[kind]:
                    self.assertNotIn("unknown_nan", item)
                    self.assertNotIn("unknown_inf", item)
                    self.assertNotIn("unknown_nested", item)
                    self.assertNotIn("extra", item)
            # 再読込しても同じ
            reopened = VoiceBridgeStore(base)
            self.assertEqual(
                reopened.list_after("events", None)[1], "9")

    def test_index_artifacts_cleaned_on_startup(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "data"
            store = VoiceBridgeStore(base)
            store.add_event("joined")
            (base / "index.tmp").write_text("stale", encoding="utf-8")
            (base / ".index.json.tmp-1-2").write_text(
                "stale", encoding="utf-8")
            for name in ("index.json.corrupt-100",
                         "index.json.corrupt-200",
                         "index.json.corrupt-300"):
                (base / name).write_text("x", encoding="utf-8")
            VoiceBridgeStore(base)
            self.assertFalse((base / "index.tmp").exists())
            self.assertFalse((base / ".index.json.tmp-1-2").exists())
            self.assertEqual(
                sorted(p.name for p in base.glob("index.json.corrupt-*")),
                ["index.json.corrupt-300"])

    def test_total_size_limit_evicts_oldest(self):
        with tempfile.TemporaryDirectory() as td:
            wav = make_wav(0.1)
            store = VoiceBridgeStore(
                Path(td) / "data", max_total_bytes=len(wav) * 2)
            a = store.add_utterance(wav, "a", 0.1)
            b = store.add_reply(wav, "b", None, "reply.wav")
            c = store.add_utterance(wav, "c", 0.1)
            self.assertEqual(
                [i["id"] for i in store.list_after("utterances", "0")[0]],
                [c["id"]])
            self.assertEqual(
                [i["id"] for i in store.list_after("replies", "0")[0]],
                [b["id"]])
            self.assertIsNone(store.file_path("utterances", a["id"]))

    def test_disk_write_failure_typed_and_rolled_back(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "data"
            store = VoiceBridgeStore(base, max_age_seconds=0.01)
            with mock.patch.object(store, "_save",
                                   side_effect=OSError("disk full")):
                with self.assertRaises(StorageWriteError):
                    store.add_utterance(make_wav(0.1), "t", 0.1)
                with self.assertRaises(StorageWriteError):
                    store.add_event("joined")
            self.assertEqual(store.list_after("utterances", "0")[0], [])
            self.assertEqual(list((base / "utterances").iterdir()), [])
            # 読み取り時の掃除保存が失敗しても一覧/healthは落ちない
            item = store.add_utterance(make_wav(0.1), "t", 0.1)
            time.sleep(0.02)
            with mock.patch.object(store, "_save",
                                   side_effect=OSError("disk full")):
                items, latest = store.list_after("utterances", None)
                self.assertEqual((items, latest), ([], item["id"]))
                self.assertEqual(store.counts()["utterances"], 0)

    def test_auth_limiter_full_still_records_new_ip(self):
        limiter = _AuthFailureLimiter(limit=2, window=60.0, max_ips=3)
        for ip in ("192.0.2.1", "192.0.2.2", "192.0.2.3"):
            limiter.record_failure(ip)
            limiter.record_failure(ip)
        # 満杯でも新規IPの失敗が記録され、制限が効く
        limiter.record_failure("192.0.2.9")
        limiter.record_failure("192.0.2.9")
        self.assertTrue(limiter.is_limited("192.0.2.9"))
        self.assertLessEqual(len(limiter._failures), 3)

    def test_request_log_path_variation_suppressed(self):
        line = _request_log_line("GET", "/attack/1", 451, now=5000.0)
        self.assertIn("/other", line)
        for i in range(2, 20):
            self.assertIsNone(_request_log_line(
                "GET", f"/attack/{i}", 451, now=5000.0 + i))
        # ID部分を変えても同じバケットで抑制される
        line = _request_log_line(
            "GET", "/api/voice_bridge/reply/123", 452, now=5000.0)
        self.assertIn("/voice_bridge/reply/<id>", line)
        self.assertIsNone(_request_log_line(
            "GET", "/api/voice_bridge/reply/456", 452, now=5001.0))

    def test_header_deadline_and_storage_507(self):
        from unittest import mock

        import relay.bridge_server as bridge_server

        with tempfile.TemporaryDirectory() as td:
            store = VoiceBridgeStore(Path(td) / "data")
            server = RelayBridgeServer(
                store, TOKEN, host="127.0.0.1", port=0)
            server.start()
            try:
                with mock.patch.object(
                        bridge_server, "HEADER_READ_DEADLINE_SECONDS",
                        0.5):
                    sock = socket.create_connection(
                        ("127.0.0.1", server.port), timeout=5)
                    try:
                        sock.sendall(
                            b"GET /api/voice_bridge/health HTTP/1.1\r\n"
                            b"Host: x\r\n")
                        sock.settimeout(5)
                        started = time.monotonic()
                        # ヘッダーを完成させないまま滴下しても
                        # 全体期限で接続が切れる
                        while time.monotonic() - started < 3:
                            try:
                                sock.sendall(b"X-Drip: y\r\n")
                            except OSError:
                                break
                            time.sleep(0.2)
                            sock.settimeout(0.1)
                            try:
                                if sock.recv(4096) == b"":
                                    break
                            except (TimeoutError, ConnectionResetError):
                                pass
                        self.assertLess(time.monotonic() - started, 3)
                    finally:
                        sock.close()
                # 保存失敗は 500/切断でなく 507
                with mock.patch.object(
                        store, "add_event",
                        side_effect=OSError("disk full")):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", server.port, timeout=5)
                    conn.request(
                        "POST", "/api/voice_bridge/event",
                        b'{"type":"joined"}',
                        {"Authorization": f"Bearer {TOKEN}",
                         "Content-Type": "application/json"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 507)
                    resp.read()
                    conn.close()
            finally:
                server.shutdown()

    def test_tls_handshake_overall_deadline(self):
        # 滴下 (無通信タイムアウト未満の間隔で1バイトずつ) でも
        # ハンドシェイク全体期限で接続が切れること。通常のTLS接続は
        # そのまま通ること。
        import shutil
        import ssl
        import subprocess
        from unittest import mock

        import relay.bridge_server as bridge_server

        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl が無い環境")
        with tempfile.TemporaryDirectory() as td:
            cert = str(Path(td) / "cert.pem")
            key = str(Path(td) / "key.pem")
            proc = subprocess.run(
                [openssl, "req", "-x509", "-newkey", "rsa:2048",
                 "-keyout", key, "-out", cert, "-days", "1", "-nodes",
                 "-subj", "/CN=localhost"],
                capture_output=True, timeout=30)
            if proc.returncode != 0:
                self.skipTest("自己署名証明書を生成できない環境")
            store = VoiceBridgeStore(Path(td) / "data")
            server = RelayBridgeServer(
                store, TOKEN, host="127.0.0.1", port=0,
                tls_cert_file=cert, tls_key_file=key)
            server.start()
            try:
                with mock.patch.object(
                        bridge_server, "TLS_HANDSHAKE_DEADLINE_SECONDS",
                        0.5):
                    sock = socket.create_connection(
                        ("127.0.0.1", server.port), timeout=5)
                    try:
                        started = time.monotonic()
                        closed = False
                        while time.monotonic() - started < 3:
                            try:
                                # ClientHello の途中までを滴下し続ける
                                sock.sendall(b"\x16")
                            except OSError:
                                closed = True
                                break
                            time.sleep(0.1)
                            sock.settimeout(0.05)
                            try:
                                if sock.recv(4096) == b"":
                                    closed = True
                                    break
                            except ConnectionResetError:
                                closed = True
                                break
                            except (TimeoutError, socket.timeout):
                                pass
                        self.assertTrue(closed, "滴下接続が切断されない")
                        self.assertLess(time.monotonic() - started, 3)
                    finally:
                        sock.close()
                # 通常のTLSハンドシェイク + health は通る
                ctx = ssl._create_unverified_context()
                conn = http.client.HTTPSConnection(
                    "127.0.0.1", server.port, timeout=5, context=ctx)
                conn.request("GET", "/api/voice_bridge/health",
                             headers={"Authorization": f"Bearer {TOKEN}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                resp.read()
                conn.close()
            finally:
                server.shutdown()

    def test_reply_processed_only_after_download(self):
        import relay.voice_bot as voice_bot_module

        class FakeBridge:
            def __init__(self):
                self.download_calls = 0

            async def fetch_replies(self, after=None, wait=None):
                if after is None or int(after) >= 1:
                    return [], "1"
                return [{"id": "1", "text": "hi"}], "1"

            async def download_reply(self, reply_id):
                self.download_calls += 1
                if self.download_calls == 1:
                    raise OSError("transient disk error")
                return make_wav(0.1)

        async def run():
            bridge = FakeBridge()
            bot = self.make_bot(bridge)
            bot.last_reply_id = "0"
            with mock_patch_retry():
                await bot.start_reply_tasks(reset_cursor=False)
                try:
                    for _ in range(100):
                        if "1" in bot.processed_reply_ids:
                            break
                        await asyncio.sleep(0.05)
                finally:
                    await bot.stop_reply_tasks()
            # 1回目の取得失敗で消えず、再取得されて処理済みになる
            self.assertGreaterEqual(bridge.download_calls, 2)
            self.assertIn("1", bot.processed_reply_ids)

        def mock_patch_retry():
            from unittest import mock

            return mock.patch.object(
                voice_bot_module, "RETRY_ATTEMPTS", 1)

        asyncio.run(run())

    def test_reply_task_restart_waits_for_cancel(self):
        class FakeBridge:
            async def fetch_replies(self, after=None, wait=None):
                if after is None or int(after) >= 3:
                    return [], "3"
                return [{"id": "3", "text": "hi"}], "3"

            async def download_reply(self, reply_id):
                return make_wav(0.1)

        async def run():
            bot = self.make_bot(FakeBridge())
            bot.last_reply_id = "5"
            bot._queued_reply_ids["3"] = None
            flags = []

            def stubborn(name):
                async def task():
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        await asyncio.sleep(0.05)
                        flags.append(name)
                        raise
                return asyncio.create_task(task())

            bot._reply_poll_task = stubborn("poll")
            bot._reply_download_task = stubborn("download")
            # play だけ死んでいる状態で再作成する
            bot._reply_play_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.05)
            await bot.start_reply_tasks(reset_cursor=False)
            try:
                # cancel 完了を待ってから作り直している
                self.assertEqual(sorted(flags), ["download", "poll"])
                self.assertTrue(bot._reply_tasks_alive())
                # 未処理だった返答3はカーソル巻き戻しで再取得される
                for _ in range(100):
                    if "3" in bot.processed_reply_ids:
                        break
                    await asyncio.sleep(0.05)
                self.assertIn("3", bot.processed_reply_ids)
            finally:
                await bot.stop_reply_tasks()

        asyncio.run(run())


class KeepaliveAndUtteranceFallbackTest(unittest.TestCase):
    def test_udp_keepalive_patch_sets_delay_5_seconds(self):
        # voice-recv 0.5.2a179 は delay=5000 を time.sleep するため
        # keepalive が1回しか送られない。5秒へ直ることを確認する
        import types

        from relay import dave_patch

        discord_mod = types.ModuleType("discord")
        ext_mod = types.ModuleType("discord.ext")
        vr_mod = types.ModuleType("discord.ext.voice_recv")
        reader_mod = types.ModuleType("discord.ext.voice_recv.reader")
        opus_mod = types.ModuleType("discord.ext.voice_recv.opus")
        rtp_mod = types.ModuleType("discord.ext.voice_recv.rtp")

        class UDPKeepAlive:
            delay = 5000

        reader_mod.UDPKeepAlive = UDPKeepAlive

        class PacketDecoder:
            def _decode_packet(self, packet):
                return packet

        opus_mod.PacketDecoder = PacketDecoder
        rtp_mod.OPUS_SILENCE = b"\xf8\xff\xfe"
        vr_mod.reader = reader_mod
        vr_mod.opus = opus_mod
        vr_mod.rtp = rtp_mod
        ext_mod.voice_recv = vr_mod
        discord_mod.ext = ext_mod
        davey_mod = types.ModuleType("davey")
        davey_mod.MediaType = SimpleNamespace(audio=object())
        fakes = {
            "discord": discord_mod,
            "discord.ext": ext_mod,
            "discord.ext.voice_recv": vr_mod,
            "discord.ext.voice_recv.reader": reader_mod,
            "discord.ext.voice_recv.opus": opus_mod,
            "discord.ext.voice_recv.rtp": rtp_mod,
            "davey": davey_mod,
        }
        saved = {name: sys.modules.get(name) for name in fakes}
        sys.modules.update(fakes)
        try:
            self.assertEqual(dave_patch.check_patch_prerequisites(), [])
            self.assertEqual(dave_patch.apply_udp_keepalive_patch(), 5)
            self.assertEqual(UDPKeepAlive.delay, 5)
            self.assertNotEqual(UDPKeepAlive.delay, 5000)
            self.assertEqual(dave_patch.apply_udp_keepalive_patch(), 5)
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

    def test_register_utterance_opus_rejected_falls_back_to_wav(self):
        async def run():
            cfg = RelayConfig(discord_bot_token="x", voice_channel_id="123",
                              bridge_token="t" * 16, allowed_user_ids=[])
            calls = []

            class FakeBridge:
                async def post_utterance(self, name, seconds, audio,
                                         client_id=None, user_id=None,
                                         filename=None):
                    calls.append((filename, client_id))
                    if filename.endswith(".opus"):
                        raise StorageError("not a wav or ogg opus file")
                    return "7"

            bot = VoiceBot(cfg, bridge=FakeBridge())
            orig = voice_bot_module.encode_utterance_opus
            voice_bot_module.encode_utterance_opus = (
                lambda wav: b"OggS" + b"x" * 32)
            try:
                pcm = b"\x00\x00" * 48000
                await bot.register_utterance("alice", 1.0, pcm, 12345)
                self.assertEqual([c[0] for c in calls],
                                 ["utterance.opus", "utterance.wav"])
                self.assertNotEqual(calls[0][1], calls[1][1])
                self.assertTrue(bot._opus_utterance_rejected)
                calls.clear()
                await bot.register_utterance("alice", 1.0, pcm, 12345)
                self.assertEqual([c[0] for c in calls], ["utterance.wav"])
            finally:
                voice_bot_module.encode_utterance_opus = orig

        asyncio.run(run())


class ReplySessionTest(unittest.TestCase):
    """退出→再入室で前の回答を再生しない (世代ガード)。"""

    def make_bot(self, bridge=None):
        cfg = RelayConfig(discord_bot_token="x", voice_channel_id="123",
                          bridge_token=TOKEN)
        return VoiceBot(cfg, bridge=bridge)

    def _store_bot(self):
        store = _FakeReplyStore()
        bot = self.make_bot(store)
        bot.vc = SimpleNamespace(is_connected=lambda: True)
        played = []

        async def fake_play(reply, data):
            played.append(str(reply["id"]))

        bot.play_reply = fake_play
        return store, bot, played

    def test_leave_rejoin_plays_only_greeting(self):
        async def run():
            store, bot, played = self._store_bot()
            store.add(10, in_reply_to="u0")
            await bot.start_reply_tasks(reset_cursor=True)
            try:
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 10)
                store.add(11)  # 挨拶
                await _wait_until(lambda: played == ["11"])
                bot._note_utterance_posted("u1")
                store.add(12, in_reply_to="u1")
                await _wait_until(lambda: played == ["11", "12"])
                await bot.stop_reply_tasks()
                self.assertIsNone(bot.last_reply_id)
                store.add(13, in_reply_to="u1")  # 不在中の旧回答
                await bot.start_reply_tasks(reset_cursor=True)
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 13)
                store.add(14)  # 挨拶
                await _wait_until(lambda: played == ["11", "12", "14"])
                store.add(15, in_reply_to="u1")  # 遅れて届く旧回答
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) >= 15)
                await asyncio.sleep(0.2)
                self.assertEqual(played, ["11", "12", "14"])
            finally:
                await bot.stop_reply_tasks()

        asyncio.run(run())

    def test_unplayed_discarded_on_leave(self):
        async def run():
            store, bot, played = self._store_bot()
            bot.vc = SimpleNamespace(is_connected=lambda: False)
            await bot.start_reply_tasks(reset_cursor=True)
            try:
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 0)
                for rid in (11, 12, 13):
                    store.add(rid, in_reply_to="u1")
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) >= 13)
                await asyncio.sleep(0.2)
                self.assertEqual(played, [])
                await bot.stop_reply_tasks()
                self.assertTrue(bot.reply_queue.empty())
                self.assertTrue(bot.prepared_reply_queue.empty())
                self.assertIsNone(bot.last_reply_id)
                bot.vc = SimpleNamespace(is_connected=lambda: True)
                await bot.start_reply_tasks(reset_cursor=True)
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 13)
                store.add(14)
                await _wait_until(lambda: played == ["14"])
            finally:
                await bot.stop_reply_tasks()

        asyncio.run(run())

    def test_transient_reconnect_keeps_queue_and_cursor(self):
        async def run():
            store, bot, played = self._store_bot()
            bot.vc = SimpleNamespace(is_connected=lambda: False)
            await bot.start_reply_tasks(reset_cursor=True)
            try:
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 0)
                store.add(11, in_reply_to="u1")
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) >= 11)
                tasks = (bot._reply_poll_task, bot._reply_download_task,
                         bot._reply_play_task)
                # 人が残る切断からの再参加: 破棄せず作り直さない
                await bot.start_reply_tasks(reset_cursor=False)
                self.assertEqual(
                    (bot._reply_poll_task, bot._reply_download_task,
                     bot._reply_play_task), tasks)
                self.assertEqual(int(bot.last_reply_id), 11)
                bot.vc = SimpleNamespace(is_connected=lambda: True)
                await _wait_until(lambda: played == ["11"])
            finally:
                await bot.stop_reply_tasks()

        asyncio.run(run())

    def test_stale_poll_result_after_rejoin_is_discarded(self):
        async def run():
            store, bot, played = self._store_bot()
            store.add(10)
            release = asyncio.Event()
            blocked = asyncio.Event()
            real_fetch = store.fetch_replies

            async def stubborn_fetch(after=None, wait=None):
                if after is not None and int(after) == 10 \
                        and not release.is_set():
                    blocked.set()
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            continue
                    return [{"id": "11", "text": "old",
                             "in_reply_to": "u1"}], "11"
                return await real_fetch(after=after, wait=wait)

            store.fetch_replies = stubborn_fetch
            orig_timeout = voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS
            voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS = 0.2
            try:
                await bot.start_reply_tasks(reset_cursor=True)
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 10)
                await asyncio.wait_for(blocked.wait(), timeout=5)
                stale_poll = bot._reply_poll_task
                await bot.stop_reply_tasks()
                self.assertFalse(stale_poll.done())
                store.add(11, in_reply_to="u1")
                await bot.start_reply_tasks(reset_cursor=True)
                await _wait_until(lambda: bot.last_reply_id is not None and int(bot.last_reply_id) == 11)
                store.add(12)  # 挨拶
                await _wait_until(lambda: played == ["12"])
                release.set()
                await asyncio.wait_for(stale_poll, timeout=5)
                await asyncio.sleep(0.2)
                self.assertEqual(played, ["12"])
                self.assertTrue(bot.reply_queue.empty())
                self.assertGreaterEqual(int(bot.last_reply_id), 12)
            finally:
                release.set()
                voice_bot_module.CANCEL_WAIT_TIMEOUT_SECONDS = orig_timeout
                await bot.stop_reply_tasks()

        asyncio.run(run())

    def test_barge_in_discarded_replies_do_not_replay(self):
        store, bot, _played = self._store_bot()
        bot.last_reply_id = "13"
        bot._current_reply = {"id": "11", "in_reply_to": "u1"}
        bot._queued_reply_ids["13"] = None  # ダウンロード中
        bot._note_utterance_posted("u1")
        bot.prepared_reply_queue.put_nowait(
            ({"id": "12", "in_reply_to": "u1"}, b"data"))
        bot.discard_pending_replies()
        self.assertTrue(bot._is_discarded_reply({"id": "13"}))
        self.assertTrue(bot._is_discarded_reply({"id": "12"}))
        self.assertTrue(bot._is_discarded_reply({"id": "10"}))
        self.assertTrue(bot._is_discarded_reply(
            {"id": "14", "in_reply_to": "u1"}))
        self.assertFalse(bot._is_discarded_reply(
            {"id": "15", "in_reply_to": "u2"}))

    def test_note_voice_state_members_saw_empty(self):
        bot = self.make_bot()
        bot._joined = True
        bot.note_voice_state_members(
            [SimpleNamespace(id=1, bot=False)], bot_id=99)
        self.assertFalse(bot._saw_empty)
        bot.note_voice_state_members(
            [SimpleNamespace(id=99, bot=True)], bot_id=99)
        self.assertTrue(bot._saw_empty)


class _FakeReplyStore:
    """返答ストアの最小フェイク。"""

    def __init__(self):
        self.replies = []

    @property
    def latest(self):
        return str(max((int(r["id"]) for r in self.replies), default=0))

    def add(self, rid, in_reply_to=None):
        reply = {"id": str(rid), "text": "x"}
        if in_reply_to is not None:
            reply["in_reply_to"] = in_reply_to
        self.replies.append(reply)
        return reply

    async def fetch_replies(self, after=None, wait=None):
        if after is None:
            return [], self.latest
        return ([r for r in self.replies if int(r["id"]) > int(after)],
                self.latest)

    async def download_reply(self, reply_id):
        return make_wav(0.1)


async def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("条件が満たされませんでした")


if __name__ == "__main__":
    unittest.main()
