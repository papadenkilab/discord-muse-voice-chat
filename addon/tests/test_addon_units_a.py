"""Unit tests for the add-on review fixes (no Discord/HA required)."""

import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(
    0, str(Path(__file__).parent.parent / "discord_voice_spike")
)

os.environ.setdefault("VAD_ENGINE", "energy")

import run_addon  # noqa: E402
import stt  # noqa: E402
import tts  # noqa: E402
import vad  # noqa: E402
import voice_bot  # noqa: E402


def make_bot(allowed=""):
    os.environ["ALLOWED_USER_IDS"] = allowed
    os.environ["VAD_ENGINE"] = "energy"
    cfg = voice_bot.Config()
    return voice_bot.VoiceBot(cfg)


def member(uid, bot=False, name="user"):
    return SimpleNamespace(id=uid, bot=bot, display_name=name)


def test_parse_and_allowlist():
    assert voice_bot.parse_allowed_user_ids("1, 2 3") == {1, 2, 3}
    assert voice_bot.parse_allowed_user_ids("") == set()
    assert voice_bot.parse_allowed_user_ids("x,4") == {4}
    # 他Botは許可リスト内でも除外、空リストは人間全員許可
    assert not voice_bot.is_allowed_speaker(member(1, bot=True), {1})
    assert not voice_bot.is_allowed_speaker(member(1, bot=True), set())
    assert voice_bot.is_allowed_speaker(member(1), set())
    assert not voice_bot.is_allowed_speaker(member(2), {1})


def test_count_humans_allowlist_and_bots():
    members = [member(1), member(2), member(3, bot=True), member(99)]
    assert voice_bot.VoiceBot.count_humans(members, bot_id=99) == 2
    assert voice_bot.VoiceBot.count_humans(members, 99, {1}) == 1
    assert voice_bot.VoiceBot.human_names(
        [member(1, name="a"), member(2, name="b")], 99, {2}
    ) == ["b"]


def test_on_pcm_ignores_bots_and_disallowed():
    bot = make_bot(allowed="10")
    pcm = b"\x00\x10" * 1920
    bot.on_pcm(member(11), pcm)  # 許可外
    bot.on_pcm(member(10, bot=True), pcm)  # 他Bot
    assert bot.segmenters == {}
    bot.on_pcm(member(10), pcm)
    assert 10 in bot.segmenters


def test_bounded_set():
    s = voice_bot.BoundedSet(max_size=3)
    for i in range(5):
        s.add(str(i))
    assert len(s) == 3 and "4" in s and "0" not in s


def test_retry_and_client_id_stable(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    bot = make_bot()
    calls = []

    seen = []

    class FakeBridge:
        async def post_utterance(self, name, seconds, wav, client_id=None,
                                 user_id=None, filename="utterance.wav"):
            calls.append(client_id)
            seen.append((name, user_id))
            if len(calls) < 3:
                raise RuntimeError("boom")
            return "42"

    bot.bridge = FakeBridge()
    pcm = b"\x00\x00" * 48000
    asyncio.run(bot.post_audio("alice", pcm, 1.0, user_id=12345))
    assert len(calls) == 3
    assert len(set(calls)) == 1 and calls[0]  # 再送でも同じ client_id
    # 名前とユーザーIDの両方を送る (ワーカー許可リストID方式用)
    assert seen == [("alice", 12345)] * 3


def test_reply_processed_only_after_download(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    async def scenario():
        bot = make_bot()
        attempts = {"n": 0}

        class FakeBridge:
            async def download_reply(self, rid):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise RuntimeError("flaky")
                return b"RIFF" + b"\x00" * 40

        bot.bridge = FakeBridge()
        task = asyncio.create_task(bot.reply_download_loop())
        try:
            bot._inflight_reply_ids.add("7")
            bot.reply_queue.put_nowait({"id": "7", "text": "x"})
            reply, path = await asyncio.wait_for(
                bot.prepared_reply_queue.get(), timeout=5
            )
            assert reply["id"] == "7"
            assert "7" in bot.processed_reply_ids
            assert "7" not in bot._inflight_reply_ids
            Path(path).unlink(missing_ok=True)
            assert attempts["n"] == 3  # ダウンロード再試行
        finally:
            task.cancel()

    asyncio.run(scenario())


def test_tts_minimal_env_excludes_secrets(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "secret1")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "secret2")
    env = tts.minimal_env("/data/irodori")
    assert "DISCORD_BOT_TOKEN" not in env
    assert "SUPERVISOR_TOKEN" not in env
    assert env["HOME"] == "/data/irodori"


def test_tts_worker_timeout_and_validation():
    # 無言worker・部分行workerは期限で落ち、プロセスも終了する
    import subprocess

    for script in (
        "import time; time.sleep(30)",
        "import sys,time; sys.stdout.write('{\"type\":');"
        "sys.stdout.flush(); time.sleep(30)",
    ):
        engine = object.__new__(tts.IrodoriTts)
        engine._buf = bytearray()
        engine._proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        start = time.monotonic()
        try:
            engine._wait_ready(0.3)
            raise AssertionError("無言workerでタイムアウトしなかった")
        except TimeoutError:
            assert time.monotonic() - start < 5
        finally:
            engine._kill()
        assert engine._proc is None
    # sample_rate 検証
    assert tts._valid_sample_rate(48000, 48000) == 48000
    assert tts._valid_sample_rate("bad", 48000) == 48000
    assert tts._valid_sample_rate(999999, 48000) == 48000
    assert tts._valid_sample_rate(None, 24000) == 24000


def test_edge_tts_timeout_and_empty_cleanup(monkeypatch):
    import types

    # 空結果は例外 + 一時ファイル削除
    class EmptyCommunicate:
        def __init__(self, text, voice):
            pass

        async def stream(self):
            if False:
                yield None

    fake = types.ModuleType("edge_tts")
    fake.Communicate = EmptyCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake)
    engine = tts.EdgeTts("ja-JP-NanamiNeural")
    try:
        engine.synthesize("テスト")
        raise AssertionError("空結果が通った")
    except RuntimeError:
        pass

    # 固まる合成は期限で打ち切り
    class HangCommunicate:
        def __init__(self, text, voice):
            pass

        async def stream(self):
            await asyncio.sleep(30)
            yield {"type": "audio", "data": b"x"}

    fake.Communicate = HangCommunicate
    engine.synth_timeout = 0.2
    start = time.monotonic()
    try:
        engine.synthesize("テスト")
        raise AssertionError("期限が効いていない")
    except (asyncio.TimeoutError, TimeoutError):
        assert time.monotonic() - start < 5

    # 出力上限は書き込み中に効く (上限超えチャンクで打ち切り)
    class BigCommunicate:
        def __init__(self, text, voice):
            pass

        async def stream(self):
            yield {"type": "audio",
                   "data": b"x" * (tts.MAX_EDGE_AUDIO_BYTES + 1)}

    fake.Communicate = BigCommunicate
    engine.synth_timeout = 5
    try:
        engine.synthesize("テスト")
        raise AssertionError("edge-tts 上限が効いていない")
    except RuntimeError:
        pass

    # 正常系: audio チャンクだけ書かれる
    class OkCommunicate:
        def __init__(self, text, voice):
            pass

        async def stream(self):
            yield {"type": "WordBoundary", "offset": 0}
            yield {"type": "audio", "data": b"mp3data"}

    fake.Communicate = OkCommunicate
    out = engine.synthesize("テスト")
    assert out.read_bytes() == b"mp3data"
    out.unlink(missing_ok=True)


def test_vad_voiced_fn_exception_falls_back():
    def boom(pcm):
        raise RuntimeError("vad broken")

    seg = vad.UtteranceSegmenter(voiced_fn=boom)
    loud = (10000).to_bytes(2, "little", signed=True) * 1920
    seg.feed(loud, 0.0)  # 例外が漏れずエネルギー判定へ
    assert seg.voiced_fn is None
    det = vad.BargeInDetector(voiced_fn=boom)
    det.feed(loud, 10.0, 0.0)
    assert det.voiced_fn is None


def test_run_addon_env_defaults():
    env = run_addon.options_to_env({})
    assert env["MODE"] == "hybrid"
    env = run_addon.options_to_env({"allowed_user_ids": "1,2"})
    assert env["ALLOWED_USER_IDS"] == "1,2"


def test_sensevoice_hash_validation(tmp_path):
    assert not stt.sensevoice_files_valid(tmp_path)
    (tmp_path / "model.int8.onnx").write_bytes(b"corrupt")
    (tmp_path / "tokens.txt").write_bytes(b"corrupt")
    assert not stt.sensevoice_files_valid(tmp_path)
    assert len(stt.SENSEVOICE_ARCHIVE_SHA256) == 64


def test_spike_sink_caps_speakers_and_bad_id():
    import spike

    sink = spike.CollectSink()
    data = SimpleNamespace(pcm=b"\x00\x00" * 100)
    sink.write(SimpleNamespace(id="not-a-number", bot=False), data)
    sink.write(SimpleNamespace(id=1, bot=True), data)
    assert sink.pcm == {}
    for uid in range(spike.MAX_SPIKE_SPEAKERS + 5):
        sink.write(member(uid), data)
    assert len(sink.pcm) == spike.MAX_SPIKE_SPEAKERS


def test_human_ids_and_joined_payload():
    members = [member(1, name="a"), member(2, name="b"),
               member(3, bot=True), member(99)]
    assert voice_bot.VoiceBot.human_ids(members, bot_id=99) == ["1", "2"]
    assert voice_bot.VoiceBot.human_ids(members, 99, {2}) == ["2"]

    bot = make_bot()
    events = []

    class FakeBridge:
        async def post_event(self, event_type, payload=None, client_id=None):
            events.append((event_type, payload))

    bot.bridge = FakeBridge()
    asyncio.run(bot.post_joined_event(["a", "b"], ["1", "2"]))
    # 名前 (挨拶用) とID (許可リストID方式用) の両方を送る
    assert events == [("joined", {"names": ["a", "b"],
                                   "user_ids": ["1", "2"]})]


def test_reply_id_rollback_clears_processed():
    async def scenario():
        bot = make_bot()
        bot.last_reply_id = 100
        bot.processed_reply_ids.add("5")
        bot._inflight_reply_ids.add("6")
        bot._discarded_reply_ids.add("7")
        calls = {"n": 0}

        class FakeBridge:
            async def fetch_replies(self, after=None, wait=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    return [], 3  # ID巻き戻り
                raise asyncio.CancelledError

        bot.bridge = FakeBridge()
        try:
            await bot.reply_poll_loop()
        except asyncio.CancelledError:
            pass
        assert bot.last_reply_id == 3
        assert len(bot.processed_reply_ids) == 0
        assert len(bot._inflight_reply_ids) == 0
        assert len(bot._discarded_reply_ids) == 0

    asyncio.run(scenario())


def test_reply_tasks_partial_death_recovery():
    async def scenario():
        bot = make_bot()
        bot._hybrid_joined = True
        bot.last_reply_id = 50
        await bot.start_reply_tasks(reset_cursor=False)
        first = (bot._reply_poll_task, bot._reply_download_task,
                 bot._reply_play_task)
        assert bot._reply_tasks_alive()
        # ダウンロードタスクだけ殺す
        bot._reply_download_task.cancel()
        await asyncio.sleep(0.1)
        assert not bot._reply_tasks_alive()
        await bot.ensure_reply_tasks()
        await asyncio.sleep(0.1)
        assert bot._reply_tasks_alive()
        # カーソルは保持され、タスクは作り直されている
        assert bot.last_reply_id == 50
        assert bot._reply_poll_task is not first[0]
        await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_poll_loop_absorbs_exception():
    async def scenario():
        bot = make_bot()
        calls = {"n": 0}

        class BadSeg:
            in_speech = True

            def poll(self, now):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("boom")
                return b"\x00\x00" * 100

        bot.segmenters[1] = BadSeg()
        task = asyncio.create_task(bot.poll_loop())
        try:
            uid, _pcm, _at = await asyncio.wait_for(bot.queue.get(), 5)
            assert uid == 1
            assert calls["n"] >= 2  # 例外後もループが続いている
        finally:
            task.cancel()

    asyncio.run(scenario())


def test_stt_download_deadline_and_cap(tmp_path, monkeypatch):
    import urllib.request as urlreq

    class Resp:
        headers = {}

        def __init__(self, chunks, delay=0.0):
            self._chunks = list(chunks)
            self._delay = delay

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _n):
            if self._delay:
                time.sleep(self._delay)
            return self._chunks.pop(0) if self._chunks else b""

    dest = tmp_path / "dl.bin"
    monkeypatch.setattr(
        urlreq, "urlopen",
        lambda req, timeout=None: Resp([b"x" * 100, b"y" * 100]))
    assert stt.download_with_deadline(
        "https://example.invalid/m", dest,
        max_bytes=1000, deadline_seconds=5) == 200
    try:
        stt.download_with_deadline(
            "https://example.invalid/m", dest,
            max_bytes=150, deadline_seconds=5)
        raise AssertionError("サイズ上限が効いていない")
    except RuntimeError:
        pass
    monkeypatch.setattr(
        urlreq, "urlopen",
        lambda req, timeout=None: Resp([b"x"] * 100, delay=0.05))
    try:
        stt.download_with_deadline(
            "https://example.invalid/m", dest,
            max_bytes=100000, deadline_seconds=0.12)
        raise AssertionError("全体期限が効いていない")
    except RuntimeError:
        pass
    assert stt.load_with_deadline(lambda: 42, 5, "test") == 42
    try:
        stt.load_with_deadline(lambda: time.sleep(2), 0.1, "test")
        raise AssertionError("load期限が効いていない")
    except RuntimeError:
        pass


def test_allowlist_fail_closed_and_display_name():
    # 全項目不正は全員許可に倒れず fail-close
    assert voice_bot.parse_allowed_user_ids("abc,def") == {-1}
    assert not voice_bot.is_allowed_speaker(member(1), {-1})
    assert voice_bot.VoiceBot.count_humans([member(1)], 99, {-1}) == 0
    # 表示名の出所統一: display_name 優先
    user = SimpleNamespace(id=1, bot=False, display_name="表示名",
                           global_name="g", name="username")
    assert voice_bot.display_name_of(user) == "表示名"
    assert voice_bot.VoiceBot.human_names([user], 99) == ["表示名"]


def test_spike_fail_closed_and_record_seconds():
    import spike

    assert spike.parse_allowed_user_ids("abc") == (set(), True)
    assert spike.parse_allowed_user_ids("1,abc") == ({1}, True)
    assert spike.parse_record_seconds("15") == 15.0
    for bad in ("inf", "-inf", "nan", "0", "-1", "99999", "abc"):
        assert spike.parse_record_seconds(bad) is None, bad
    # 例外メッセージの個人情報を出さない (既定)
    assert spike.safe_error(RuntimeError("secret-name")) == "RuntimeError"
    import logging
    assert logging.getLogger("discord.ext.voice_recv").level \
        == logging.INFO


def test_speaker_cap_all_in_speech():
    bot = make_bot()
    pcm = b"\x00\x10" * 1920
    # 全員発話中の状態を作る
    for uid in range(voice_bot.MAX_SPEAKERS):
        seg = bot._segmenter(uid)
        assert seg is not None
        seg._started_at = 0.0  # in_speech
    # 65人目は追加されない (無制限追加の防止)
    assert bot._segmenter(9999) is None
    assert len(bot.segmenters) == voice_bot.MAX_SPEAKERS
    bot.on_pcm(member(9999), pcm)
    assert 9999 not in bot.segmenters
    assert 9999 not in bot.names
    # 割り込み検知器も上限で止まる
    for uid in range(voice_bot.MAX_SPEAKERS):
        assert bot._barge_detector(uid) is not None
    assert bot._barge_detector(9999) is None


def test_ffmpeg_env_restricted(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "secret")
    monkeypatch.setenv("SOME_PROXY", "http://proxy.invalid")
    seen = {}

    def factory(path, env=None):
        # 生成中も親の os.environ は差し替わっていない
        assert os.environ["DISCORD_BOT_TOKEN"] == "secret"
        seen.update(env or {})
        seen["path"] = path
        return object()

    voice_bot.make_ffmpeg_pcm_audio("/tmp/x.opus", factory=factory)
    assert "DISCORD_BOT_TOKEN" not in seen
    assert "SOME_PROXY" not in seen
    assert seen["path"] == "/tmp/x.opus"
    assert os.environ["DISCORD_BOT_TOKEN"] == "secret"


def test_ffmpeg_reader_minimal_env_and_frames(monkeypatch, tmp_path):
    import io
    import subprocess
    import wave as wave_mod

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "secret")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "secret2")
    captured = {}

    class FakeStdout(io.BytesIO):
        def read1(self, n=-1):
            # 部分読み (最大100バイト) でもフレームが揃うこと
            return super().read(min(n, 100) if n > 0 else 100)

    class FakeProc:
        def __init__(self, cmd, stdout=None, stderr=None, env=None):
            captured["cmd"] = cmd
            captured["env"] = env
            self.stdout = FakeStdout(
                b"\x01\x00" * (voice_bot.PCM_FRAME_BYTES // 2 + 10))
            self._poll = None

        def poll(self):
            return self._poll

        def terminate(self):
            self._poll = -15

        def wait(self, timeout=None):
            return self._poll

    reader = voice_bot.FfmpegPcmReader(
        "/tmp/x.opus", popen=FakeProc, ffmpeg_bin="/usr/bin/ffmpeg")
    assert "DISCORD_BOT_TOKEN" not in captured["env"]
    assert "SUPERVISOR_TOKEN" not in captured["env"]
    assert os.environ["DISCORD_BOT_TOKEN"] == "secret"
    frame = reader.read()
    assert len(frame) == voice_bot.PCM_FRAME_BYTES
    frame2 = reader.read()
    assert len(frame2) == voice_bot.PCM_FRAME_BYTES  # 不足分は無音埋め
    assert reader.read() == b""
    reader.cleanup()
    reader.cleanup()  # 二重 cleanup でも落ちない
    assert reader.read() == b""

    # 実 ffmpeg でも読める (ある環境だけ)
    import shutil
    if shutil.which("ffmpeg"):
        wav_path = tmp_path / "tone.wav"
        with wave_mod.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x00\x10" * 48000)
        real = voice_bot.FfmpegPcmReader(wav_path)
        try:
            assert len(real.read()) == voice_bot.PCM_FRAME_BYTES
        finally:
            real.cleanup()
        assert isinstance(subprocess.Popen, type)


def test_stt_transcribe_timeout_and_hash_cap(tmp_path):
    # 期限計算
    assert stt.transcribe_timeout_for(0) == 30.0
    assert stt.transcribe_timeout_for(192000 * 10) == 50.0
    assert stt.transcribe_timeout_for(192000 * 10000) == 600.0

    class Slow(stt._TranscribeDeadline):
        def __init__(self):
            self._init_transcribe_lock()

    slow = Slow()
    start = time.monotonic()
    try:
        # 期限を短くするため音声長0 (30秒) では待てないので直接検証:
        # _run_transcribe の期限超過経路を短い期限で確認する
        orig = stt.transcribe_timeout_for
        stt.transcribe_timeout_for = lambda n, b=192000: 0.2
        try:
            slow._run_transcribe(lambda: time.sleep(5), 0)
            raise AssertionError("期限が効いていない")
        except TimeoutError:
            assert time.monotonic() - start < 3
        finally:
            stt.transcribe_timeout_for = orig
    finally:
        pass
    # hash前サイズ上限
    big = tmp_path / "model.int8.onnx"
    big.write_bytes(b"x" * 100)
    try:
        stt.sha256_file(big, max_bytes=10)
        raise AssertionError("サイズ上限が効いていない")
    except ValueError:
        pass
    (tmp_path / "tokens.txt").write_bytes(b"x" * 100)
    assert not stt.sensevoice_files_valid(tmp_path)


def test_irodori_download_growth_cap(tmp_path):
    cache = tmp_path / "models"
    cache.mkdir()
    (cache / "a.gguf").write_bytes(b"x" * 100)
    assert tts.dir_size_capped(cache, 1000) == 100
    assert tts.dir_size_capped(cache, 50) > 50
    assert tts.IRODORI_MAX_DOWNLOAD_GROWTH_BYTES >= 2 * 1024**3


def test_voice_bridge_partial_read_and_latest_validation():
    import voice_bridge

    class FakeContent:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        async def read(self, n):
            # aiohttp の部分読みを再現: 要求より少なく返し、
            # 残りは次回に回す
            if not self._chunks:
                return b""
            chunk = self._chunks.pop(0)
            if len(chunk) > n:
                self._chunks.insert(0, chunk[n:])
                chunk = chunk[:n]
            return chunk

    class FakeResp:
        def __init__(self, status, chunks):
            self.status = status
            self.content = FakeContent(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        def __init__(self, resp):
            self._resp = resp

        def get(self, url, headers=None):
            return self._resp

        def request(self, method, url, headers=None, **kwargs):
            return self._resp

    async def scenario():
        # 返答音声: 部分読みでも全量読める
        client = voice_bridge.VoiceBridgeClient(
            base_url="http://example.invalid/api", token="t",
            session=FakeSession(FakeResp(
                200, [b"OggS", b"part1-", b"part2-", b"end"])))
        assert await client.download_reply(7) == b"OggSpart1-part2-end"
        # 上限超過は例外
        client = voice_bridge.VoiceBridgeClient(
            base_url="http://example.invalid/api", token="t",
            session=FakeSession(FakeResp(
                200, [b"x" * (voice_bridge.MAX_REPLY_BYTES + 1)])))
        try:
            await client.download_reply(7)
            raise AssertionError("返答音声の上限が効いていない")
        except voice_bridge.VoiceBridgeError:
            pass
        # JSON も部分読みで全量読める
        body = b'{"replies": [], "latest_id": 42}'
        client = voice_bridge.VoiceBridgeClient(
            base_url="http://example.invalid/api", token="t",
            session=FakeSession(FakeResp(
                200, [body[:5], body[5:20], body[20:]])))
        assert await client.fetch_replies(after=0) == ([], 42)
        # 壊れた latest_id は採用しない (巨大値・型違い)
        for bad in (10**30, -1, True, {"id": 1}, [1], "abc"):
            payload = (
                '{"replies": [], "latest_id": '
                + __import__("json").dumps(bad) + "}").encode()
            client = voice_bridge.VoiceBridgeClient(
                base_url="http://example.invalid/api", token="t",
                session=FakeSession(FakeResp(200, [payload])))
            assert await client.fetch_replies(after=0) == ([], None), bad
        # 壊れた返答IDは捨て、先行ゼロは正規化
        payload = (b'{"replies": [{"id": "0009"}, {"id": -1},'
                   b' {"id": 5}], "latest_id": 3}')
        client = voice_bridge.VoiceBridgeClient(
            base_url="http://example.invalid/api", token="t",
            session=FakeSession(FakeResp(200, [payload])))
        replies, latest = await client.fetch_replies(after=0)
        assert [r["id"] for r in replies] == [5, 9]
        assert latest == 9

    asyncio.run(scenario())
    assert voice_bridge.valid_reply_id("00042") == 42
    assert voice_bridge.valid_reply_id(2**63) is None


def test_run_addon_options_cap_and_non_dict(tmp_path):
    ok = tmp_path / "options.json"
    ok.write_text('{"mode": "spike"}', encoding="utf-8")
    assert run_addon.load_options(ok) == {"mode": "spike"}
    for content in ('[1, 2]', '"text"', '123'):
        ok.write_text(content, encoding="utf-8")
        try:
            run_addon.load_options(ok)
            raise AssertionError("非dict options が通った")
        except ValueError:
            pass
    ok.write_bytes(b"x" * (run_addon.MAX_OPTIONS_BYTES + 1))
    try:
        run_addon.load_options(ok)
        raise AssertionError("options 上限が効いていない")
    except ValueError:
        pass


def test_wait_forever_sigterm_exits():
    # spike 終了後の待機でも SIGTERM で終了すること
    import signal
    import subprocess

    addon_dir = str(Path(__file__).parent.parent / "discord_voice_spike")
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import run_addon; run_addon.wait_forever('waiting')"],
        cwd=addon_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        assert proc.stdout.readline().strip() == "waiting"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 128 + signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# -- SIGTERM kill escalation / idempotency key sending (v0.1) ---------

def test_wait_for_child_kills_after_grace():
    class FakeProc:
        def __init__(self):
            self.killed = False

        def poll(self):
            return -9 if self.killed else None

        def kill(self):
            self.killed = True

    clock = {"t": 0.0}
    proc = FakeProc()
    rc = run_addon.wait_for_child(
        proc, [15], grace_seconds=5.0, poll_interval=1.0,
        _clock=lambda: clock["t"],
        _sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    assert rc == -9 and proc.killed and clock["t"] >= 5.0


def test_wait_for_child_second_signal_kills_immediately():
    class FakeProc:
        def __init__(self):
            self.killed = False

        def poll(self):
            return -9 if self.killed else None

        def kill(self):
            self.killed = True

    proc = FakeProc()
    rc = run_addon.wait_for_child(
        proc, [15, 15], grace_seconds=3600.0,
        _clock=lambda: 0.0, _sleep=lambda s: None)
    assert rc == -9 and proc.killed


def test_wait_for_child_normal_exit_no_kill():
    class FakeProc:
        def poll(self):
            return 3

        def kill(self):
            raise AssertionError("通常終了で kill された")

    assert run_addon.wait_for_child(FakeProc(), []) == 3
    # 停止要求後でも猶予内に終われば kill しない
    class SlowProc:
        def __init__(self):
            self.n = 0

        def poll(self):
            self.n += 1
            return 0 if self.n > 2 else None

        def kill(self):
            raise AssertionError("猶予内に kill された")

    assert run_addon.wait_for_child(
        SlowProc(), [15], grace_seconds=5.0,
        _clock=lambda: 0.0, _sleep=lambda s: None) == 0


def test_voice_bridge_sends_idempotency_key():
    import types

    import voice_bridge

    sent = []

    class FakeContent:
        async def read(self, _n):
            return b""

    class FakeResp:
        status = 200
        content = FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        def request(self, method, url, headers=None, **kwargs):
            sent.append((method, url, headers, kwargs))
            return FakeResp()

    client = voice_bridge.VoiceBridgeClient(
        base_url="http://example.invalid/api", token="t",
        session=FakeSession())
    asyncio.run(client.post_event(
        "joined", {"names": ["a"], "idempotency_key": "spoof"},
        client_id="evt-key-1"))
    _m, _u, headers, kwargs = sent[-1]
    assert headers["Idempotency-Key"] == "evt-key-1"
    assert kwargs["json"]["client_id"] == "evt-key-1"
    assert kwargs["json"]["idempotency_key"] == "evt-key-1"  # 上書き不可

    # utterance: aiohttp FormData を差し替えてフィールドを確認
    fields = {}

    class FakeFormData:
        def add_field(self, name, value, **_kw):
            fields[name] = value

    fake_aiohttp = types.SimpleNamespace(FormData=FakeFormData)
    old = sys.modules.get("aiohttp")
    sys.modules["aiohttp"] = fake_aiohttp
    try:
        asyncio.run(client.post_utterance(
            "alice", 1.0, b"wav", client_id="utt-key-1", user_id=42))
    finally:
        if old is None:
            sys.modules.pop("aiohttp", None)
        else:
            sys.modules["aiohttp"] = old
    assert fields["client_id"] == "utt-key-1"
    assert fields["idempotency_key"] == "utt-key-1"
    assert sent[-1][2]["Idempotency-Key"] == "utt-key-1"


def test_post_transcript_sends_multipart():
    # ファイルpartなしFormDataはurlencodedになり統合に400で弾かれる
    # 回帰テスト: transcript送信はmultipart/form-dataでなければならない
    import voice_bridge
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        return
    sent = []
    class FakeContent:
        def __init__(self):
            self._sent = False
        async def read(self, _n):
            if self._sent:
                return b""
            self._sent = True
            return b'{"id": "7"}'
    class FakeResp:
        status = 200
        content = FakeContent()
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
    class FakeSession:
        def request(self, method, url, headers=None, **kwargs):
            sent.append((method, url, headers, kwargs))
            return FakeResp()
    client = voice_bridge.VoiceBridgeClient(
        base_url="http://example.invalid/api", token="t",
        session=FakeSession())
    uid = asyncio.run(client.post_transcript(
        "alice", 1.5, "こんにちは", client_id="tr-key-1",
        user_id=42, stt_engine="haas-int8-intended"))
    assert uid == "7"
    data = sent[-1][3]["data"]
    ctype = data.headers.get("Content-Type", "")
    assert ctype.startswith("multipart/form-data"), ctype


def test_encode_utterance_opus_fallback():
    import io
    import shutil
    import wave as wave_module
    buf = io.BytesIO()
    with wave_module.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x10" * 16000)
    wav = buf.getvalue()
    assert voice_bot.encode_utterance_opus(wav, ffmpeg_bin="/nonexistent") is None
    assert voice_bot.encode_utterance_opus(b"not wav") is None
    if shutil.which("ffmpeg"):
        opus = voice_bot.encode_utterance_opus(wav)
        assert opus is not None and opus[:4] == b"OggS"
        assert len(opus) < len(wav) // 4
    # options -> env
    env = run_addon.options_to_env({"utterance_format": "wav"})
    assert env["UTTERANCE_FORMAT"] == "wav"
    env = run_addon.options_to_env({})
    assert env["UTTERANCE_FORMAT"] == "auto"


def test_ffmpeg_pcm_audio_mro_read_is_opus_cleanup():
    """discord.AudioSource の NotImplementedError に隠れないこと。

    実機で返答再生が毎回 NotImplementedError になった回帰テスト。
    factory 経路ではなく本番のクラス生成経路を通す。
    """
    import io
    import types

    class FakeAudioSource:
        def read(self):
            raise NotImplementedError

        def is_opus(self):
            raise NotImplementedError

        def cleanup(self):
            raise NotImplementedError

    class FakeProc:
        def __init__(self, cmd, stdout=None, stderr=None, env=None):
            self.stdout = io.BytesIO(
                b"\x01\x00" * (voice_bot.PCM_FRAME_BYTES // 2))
            self._poll = None

        def poll(self):
            return self._poll

        def terminate(self):
            self._poll = -15

        def wait(self, timeout=None):
            return self._poll

    fake_discord = types.SimpleNamespace(AudioSource=FakeAudioSource)
    saved_module = sys.modules.get("discord")
    saved_class = voice_bot._ffmpeg_source_class
    sys.modules["discord"] = fake_discord
    voice_bot._ffmpeg_source_class = None
    try:
        # ffmpeg_bin は which 解決を避けるため popen 経由で差し替える
        orig_which = voice_bot.shutil.which
        voice_bot.shutil.which = lambda *a, **k: "/usr/bin/ffmpeg"
        try:
            source = voice_bot.make_ffmpeg_pcm_audio(
                "/tmp/x.opus", popen=FakeProc)
        finally:
            voice_bot.shutil.which = orig_which
        assert isinstance(source, FakeAudioSource)
        assert source.is_opus() is False
        assert len(source.read()) == voice_bot.PCM_FRAME_BYTES
        source.cleanup()
        source.cleanup()
    finally:
        voice_bot._ffmpeg_source_class = saved_class
        if saved_module is None:
            sys.modules.pop("discord", None)
        else:
            sys.modules["discord"] = saved_module


def test_voice_connect_reconnect_single_owner():
    """再接続は supervisor が一元管理する (ライブラリ自動再接続と競合させない)。"""
    import inspect

    src = inspect.getsource(voice_bot)
    assert src.count("reconnect=False") == 2  # supervise / supervise_hybrid


def _fake_voice_recv_modules(delay=5000):
    """discord-ext-voice-recv の最小フェイク (実物は未インストール)。"""
    import types

    discord_mod = types.ModuleType("discord")
    ext_mod = types.ModuleType("discord.ext")
    vr_mod = types.ModuleType("discord.ext.voice_recv")
    reader_mod = types.ModuleType("discord.ext.voice_recv.reader")
    opus_mod = types.ModuleType("discord.ext.voice_recv.opus")
    rtp_mod = types.ModuleType("discord.ext.voice_recv.rtp")

    class UDPKeepAlive:
        pass

    UDPKeepAlive.delay = delay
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
    return {
        "discord": discord_mod,
        "discord.ext": ext_mod,
        "discord.ext.voice_recv": vr_mod,
        "discord.ext.voice_recv.reader": reader_mod,
        "discord.ext.voice_recv.opus": opus_mod,
        "discord.ext.voice_recv.rtp": rtp_mod,
        "davey": davey_mod,
    }, UDPKeepAlive


def test_udp_keepalive_patch_sets_delay_5_seconds():
    # voice-recv 0.5.2a179 は delay=5000 を time.sleep するため
    # keepalive が1回しか送られない。5秒へ直ることを確認する
    fakes, keepalive = _fake_voice_recv_modules(delay=5000)
    saved = {name: sys.modules.get(name) for name in fakes}
    sys.modules.update(fakes)
    try:
        dave_patch = voice_bot.dave_patch
        assert dave_patch.check_patch_prerequisites() == []
        assert dave_patch.apply_udp_keepalive_patch() == 5
        assert keepalive.delay == 5
        assert keepalive.delay != 5000
        # 冪等 (再適用でも5のまま)
        assert dave_patch.apply_udp_keepalive_patch() == 5
        assert keepalive.delay == 5
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def test_reconnect_guard_short_connection_backoff():
    guard = voice_bot.ReconnectGuard()
    delays = []
    now = 1000.0
    for _ in range(6):
        guard.note_connected(now)
        now += 9.0  # 約9秒で切断
        delays.append(guard.note_disconnect(now))
        now += delays[-1]
    assert delays == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0]
    # 60秒以上安定したらリセットされ、次回切断の待ちは5秒に戻る
    guard.note_connected(now)
    assert guard.note_stable(now + 61.0)
    assert guard.note_disconnect(now + 61.0) == 5.0
    # 30〜60秒の接続はストリークを伸ばさない
    guard.note_connected(now + 100.0)
    assert guard.note_disconnect(now + 140.0) == 5.0
    assert guard.short_streak == 0


def test_reconnect_guard_joined_suppression():
    guard = voice_bot.ReconnectGuard()
    assert guard.should_post_joined(0.0)
    guard.note_joined_posted(0.0)
    # セッション継続中 (left未送信) は何秒経っても joined を送り直さない
    assert not guard.should_post_joined(10.0)
    assert not guard.should_post_joined(3600.0)
    assert guard.joined_suppression_reason(3600.0)
    guard.note_left_posted()
    # left後60秒以内の再参加も抑制、60秒を過ぎたら送る
    assert not guard.should_post_joined(30.0)
    guard.note_joined_suppressed(30.0)
    assert guard.session_open
    guard.note_left_posted()
    assert not guard.should_post_joined(89.0)
    assert guard.should_post_joined(90.0)


def test_reconnect_guard_join_failure_and_give_up():
    guard = voice_bot.ReconnectGuard()
    guard.note_joined_posted(0.0)
    guard.note_connected(0.0)
    assert guard.note_disconnect(9.0) == 5.0
    assert not guard.transient_expired(100.0)
    assert guard.note_join_failure(14.0) == 10.0
    assert guard.note_join_failure(24.0) == 20.0
    # 切断から180秒で諦める判定になる
    assert guard.transient_expired(189.0)
    guard.note_left_posted()
    assert not guard.session_open
    assert not guard.transient_expired(1000.0)


def test_post_audio_opus_400_falls_back_to_wav(monkeypatch):
    monkeypatch.setenv("UTTERANCE_FORMAT", "auto")
    monkeypatch.setattr(
        voice_bot, "encode_utterance_opus", lambda wav: b"OggS" + b"x" * 32)
    bot = make_bot()
    calls = []

    class FakeBridge:
        async def post_utterance(self, name, seconds, audio, client_id=None,
                                 user_id=None, filename="utterance.wav"):
            calls.append((filename, client_id))
            if filename.endswith(".opus"):
                raise voice_bot.voice_bridge.VoiceBridgeError(
                    "POST /voice_bridge/utterance が HTTP 400", status=400)
            return "99"

    bot.bridge = FakeBridge()
    pcm = b"\x00\x00" * 48000
    asyncio.run(bot.post_audio("alice", pcm, 1.0, user_id=12345))
    # opusは再送せず即wavへ。client_id は新規
    assert [c[0] for c in calls] == ["utterance.opus", "utterance.wav"]
    assert calls[0][1] != calls[1][1]
    assert bot._opus_utterance_rejected
    # 以後は最初からwav (毎回400を踏まない)
    calls.clear()
    asyncio.run(bot.post_audio("alice", pcm, 1.0, user_id=12345))
    assert [c[0] for c in calls] == ["utterance.wav"]


def test_is_http_status_and_voice_diagnostics():
    err = voice_bot.voice_bridge.VoiceBridgeError("x が HTTP 400", status=400)
    assert voice_bot.is_http_status(err, 400)
    assert not voice_bot.is_http_status(err, 502)
    assert voice_bot.is_http_status(RuntimeError("HTTP 400"), 400)
    vc = SimpleNamespace(_connection=SimpleNamespace(
        ws=SimpleNamespace(close_code=1006),
        dave_session=SimpleNamespace(ready=True),
        dave_protocol_version=1,
    ))
    text = voice_bot.voice_diagnostics(vc)
    assert "close_code=1006" in text
    assert "dave_ready=True" in text
    assert "dave_protocol=1" in text
    # 内部APIが無くても落ちない
    assert "close_code=None" in voice_bot.voice_diagnostics(None)


def test_chibi_voice_normalize_and_load_selection(monkeypatch):
    assert tts.normalize_chibi_voice("yamato") == "yamato"
    assert tts.normalize_chibi_voice("bogus") == "mio"
    seen = {}

    class FakeChibi:
        def __init__(self, voice="mio"):
            seen["voice"] = voice

    monkeypatch.setattr(tts, "ChibiTts", FakeChibi)
    engine = tts.load_tts("chibi", "v", "m", "", 0, "f32", "yamato")
    assert isinstance(engine, FakeChibi)
    assert seen["voice"] == "yamato"


def test_options_to_env_chibi():
    env = run_addon.options_to_env(
        {"tts_engine": "chibi", "chibi_voice": "yamato"})
    assert env["TTS_ENGINE"] == "chibi"
    assert env["CHIBI_VOICE"] == "yamato"


def test_text_reply_synthesized_locally(tmp_path):
    bot = make_bot()
    wav = tmp_path / "synth.wav"
    wav.write_bytes(b"RIFFfake")

    class FakeTts:
        name = "chibi"

        def synthesize(self, text):
            assert text == "こんにちは。"
            return wav

    bot.tts_engine = FakeTts()
    reply = {"id": "5", "delivery": "text", "text": "こんにちは。",
             "in_reply_to": "1"}

    async def run():
        await bot.reply_queue.put(reply)
        task = asyncio.create_task(bot.reply_download_loop())
        try:
            got_reply, path = await asyncio.wait_for(
                bot.prepared_reply_queue.get(), timeout=5)
            assert got_reply["id"] == "5"
            assert Path(path) == wav
        finally:
            task.cancel()

    asyncio.run(run())
    assert "5" in bot.processed_reply_ids


def test_text_reply_without_tts_is_dropped_not_crash():
    bot = make_bot()
    bot.tts_engine = None
    reply = {"id": "6", "delivery": "text", "text": "こんにちは。"}

    async def run():
        await bot.reply_queue.put(reply)
        task = asyncio.create_task(bot.reply_download_loop())
        try:
            for _ in range(50):
                if "6" in bot.processed_reply_ids:
                    break
                await asyncio.sleep(0.05)
            assert "6" in bot.processed_reply_ids
            assert bot.prepared_reply_queue.empty()
        finally:
            task.cancel()

    asyncio.run(run())


# -- 退出→再入室で前の回答を再生しない (世代ガード) --

class _FakeReplyStore:
    """返答ストアの最小フェイク。latest は最大ID。"""

    def __init__(self):
        self.replies = []

    @property
    def latest(self):
        return max((int(r["id"]) for r in self.replies), default=0)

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

    async def download_reply(self, rid):
        return b"RIFF" + b"\x00" * 40


def _make_reply_bot(store):
    bot = make_bot()
    bot.bridge = store
    bot.vc = SimpleNamespace(is_connected=lambda: True)
    played = []

    async def fake_play(path):
        played.append(str(bot._current_reply["id"]))
        Path(path).unlink(missing_ok=True)

    bot.play_path = fake_play
    return bot, played


async def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("条件が満たされませんでした")


def test_leave_rejoin_plays_only_greeting():
    async def scenario():
        store = _FakeReplyStore()
        store.add(10, in_reply_to="u0")  # 参加前の古い回答
        bot, played = _make_reply_bot(store)
        await bot.start_reply_tasks(reset_cursor=True)
        try:
            await _wait_until(lambda: bot.last_reply_id == 10)
            store.add(11)  # 挨拶
            await _wait_until(lambda: played == ["11"])
            bot._note_utterance_posted("u1")
            store.add(12, in_reply_to="u1")  # 回答
            await _wait_until(lambda: played == ["11", "12"])
            # 全員退出: 未再生破棄+カーソルリセット
            await bot.stop_reply_tasks()
            assert bot.last_reply_id is None
            store.add(13, in_reply_to="u1")  # 不在中に届いた旧回答の続き
            # 再入室: 初回取得で13まで読み飛ばし、挨拶だけ再生する
            await bot.start_reply_tasks(reset_cursor=True)
            await _wait_until(lambda: bot.last_reply_id == 13)
            store.add(14)  # 挨拶
            await _wait_until(lambda: played == ["11", "12", "14"])
            # 挨拶の後に遅れて届く旧発話への回答も再生しない
            store.add(15, in_reply_to="u1")
            await _wait_until(lambda: int(bot.last_reply_id) >= 15)
            await asyncio.sleep(0.2)
            assert played == ["11", "12", "14"]
        finally:
            await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_unplayed_replies_discarded_on_leave():
    async def scenario():
        store = _FakeReplyStore()
        bot, played = _make_reply_bot(store)
        bot.vc = SimpleNamespace(is_connected=lambda: False)
        await bot.start_reply_tasks(reset_cursor=True)
        try:
            await _wait_until(lambda: bot.last_reply_id == 0)
            for rid in (11, 12, 13):
                store.add(rid, in_reply_to="u1")
            # 未接続のため再生されずキュー/preparedに残る
            await _wait_until(lambda: int(bot.last_reply_id) >= 13)
            await asyncio.sleep(0.2)
            assert played == []
            await bot.stop_reply_tasks()
            assert bot.reply_queue.empty()
            assert bot.prepared_reply_queue.empty()
            assert bot.last_reply_id is None
            # 再入室後は挨拶だけ
            bot.vc = SimpleNamespace(is_connected=lambda: True)
            await bot.start_reply_tasks(reset_cursor=True)
            await _wait_until(lambda: bot.last_reply_id == 13)
            store.add(14)
            await _wait_until(lambda: played == ["14"])
        finally:
            await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_transient_reconnect_keeps_queue_and_cursor():
    async def scenario():
        store = _FakeReplyStore()
        bot, played = _make_reply_bot(store)
        bot.vc = SimpleNamespace(is_connected=lambda: False)
        await bot.start_reply_tasks(reset_cursor=True)
        try:
            await _wait_until(lambda: bot.last_reply_id == 0)
            store.add(11, in_reply_to="u1")
            await _wait_until(lambda: int(bot.last_reply_id) >= 11)
            tasks = (bot._reply_poll_task, bot._reply_download_task,
                     bot._reply_play_task)
            # 人が残る切断からの再参加: 破棄せずタスクも作り直さない
            await bot.start_reply_tasks(reset_cursor=False)
            assert (bot._reply_poll_task, bot._reply_download_task,
                    bot._reply_play_task) == tasks
            assert int(bot.last_reply_id) == 11
            bot.vc = SimpleNamespace(is_connected=lambda: True)
            await _wait_until(lambda: played == ["11"])
        finally:
            await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_start_reset_while_tasks_alive_discards_unplayed():
    async def scenario():
        store = _FakeReplyStore()
        bot, played = _make_reply_bot(store)
        bot.vc = SimpleNamespace(is_connected=lambda: False)
        await bot.start_reply_tasks(reset_cursor=True)
        try:
            await _wait_until(lambda: bot.last_reply_id == 0)
            store.add(11, in_reply_to="u1")
            await _wait_until(lambda: int(bot.last_reply_id) >= 11)
            await asyncio.sleep(0.2)
            # 退出検知が遅れて旧タスクが生きているまま新規参加しても
            # リセットが適用され、未再生の11は再生されない
            bot.vc = SimpleNamespace(is_connected=lambda: True)
            await bot.start_reply_tasks(reset_cursor=True)
            await _wait_until(lambda: bot.last_reply_id == 11)
            store.add(12)  # 挨拶
            await _wait_until(lambda: played == ["12"])
        finally:
            await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_stale_poll_result_after_rejoin_is_discarded():
    async def scenario():
        store = _FakeReplyStore()
        store.add(10)
        bot, played = _make_reply_bot(store)
        release = asyncio.Event()
        blocked = asyncio.Event()
        real_fetch = store.fetch_replies

        async def stubborn_fetch(after=None, wait=None):
            if after is not None and int(after) == 10 \
                    and not release.is_set():
                blocked.set()
                # キャンセルを無視して生き残るロングポーリングの模擬
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        continue
                return [{"id": "11", "text": "old",
                         "in_reply_to": "u1"}], 11
            return await real_fetch(after=after, wait=wait)

        store.fetch_replies = stubborn_fetch
        orig_cancel = bot._cancel_and_wait

        async def short_cancel(tasks, timeout=10.0):
            await orig_cancel(tasks, timeout=0.2)

        bot._cancel_and_wait = short_cancel
        await bot.start_reply_tasks(reset_cursor=True)
        try:
            await _wait_until(lambda: bot.last_reply_id == 10)
            await asyncio.wait_for(blocked.wait(), timeout=5)
            stale_poll = bot._reply_poll_task
            # 退出: キャンセル待ち上限を超えて旧ポーリングが生き残る
            await bot.stop_reply_tasks()
            assert not stale_poll.done()
            store.add(11, in_reply_to="u1")  # 不在中に届いた旧回答
            await bot.start_reply_tasks(reset_cursor=True)
            await _wait_until(lambda: bot.last_reply_id == 11)
            store.add(12)  # 挨拶
            await _wait_until(lambda: played == ["12"])
            # 旧ポーリングが旧結果を持って戻っても投入・再生しない
            release.set()
            await asyncio.wait_for(stale_poll, timeout=5)
            await asyncio.sleep(0.2)
            assert played == ["12"]
            assert bot.reply_queue.empty()
            assert int(bot.last_reply_id) >= 12
        finally:
            release.set()
            await bot.stop_reply_tasks()

    asyncio.run(scenario())


def test_barge_in_discarded_replies_do_not_replay():
    async def scenario():
        store = _FakeReplyStore()
        bot, _played = _make_reply_bot(store)
        bot.last_reply_id = 13
        bot._current_reply = {"id": "11", "in_reply_to": "u1"}
        bot._inflight_reply_ids.add("13")  # 合成中
        bot._note_utterance_posted("u1")
        bot.prepared_reply_queue.put_nowait(
            ({"id": "12", "in_reply_to": "u1"}, Path("/nonexistent.wav")))
        bot.discard_pending_replies()
        # 合成中・prepared・未取得 (watermark以下)・旧発話への
        # 続きはすべて破棄対象
        assert bot._is_discarded_reply({"id": "13"})
        assert bot._is_discarded_reply({"id": "12"})
        assert bot._is_discarded_reply({"id": "10"})
        assert bot._is_discarded_reply(
            {"id": "14", "in_reply_to": "u1"})
        # 割り込み発話への新しい回答は再生できる
        assert not bot._is_discarded_reply(
            {"id": "15", "in_reply_to": "u2"})

    asyncio.run(scenario())


def test_note_voice_state_members_saw_empty():
    bot = make_bot()
    bot._hybrid_joined = True
    bot.note_voice_state_members([member(1)], bot_id=99)
    assert not bot._saw_empty
    bot.note_voice_state_members([member(99, bot=True)], bot_id=99)
    assert bot._saw_empty


# -- HA側文字起こし (stt_location=ha / Haas) --

def test_options_to_env_ha_stt():
    env = run_addon.options_to_env(
        {"stt_location": "ha", "stt_engine": "haas",
         "haas_quant": "q4_k", "haas_mode": "verbatim"})
    assert env["STT_LOCATION"] == "ha"
    assert env["STT_ENGINE"] == "haas"
    assert env["HAAS_QUANT"] == "q4_k"
    assert env["HAAS_MODE"] == "verbatim"
    assert env["HAAS_THREADS"] == "0"
    env = run_addon.options_to_env({})
    assert env["STT_LOCATION"] == "worker"
    assert env["HAAS_QUANT"] == ""
    assert env["HAAS_MODE"] == "intended"


def test_haas_engine_onnx_protocol(tmp_path, monkeypatch):
    monkeypatch.setattr(stt, "ensure_haas_model", lambda d: tmp_path)
    calls = {}

    def fake_load(path, variant=None, threads=None):
        calls["load"] = (str(path), variant, threads)
        return object(), object()

    class Result:
        text = "明日の天気は晴れです。"

    def fake_transcribe(backend, tokenizer, audio, mode=None):
        calls.setdefault("modes", []).append(mode)
        calls["audio_len"] = len(audio)
        return Result()

    engine = stt.HaasEngine(str(tmp_path), "intended", 0,
                            load_fn=fake_load,
                            transcribe_fn=fake_transcribe)
    assert engine.name == "haas-int8-intended"
    assert calls["load"][1] == "int8"
    assert 1 <= calls["load"][2] <= 4  # threads=0 は自動で最大4
    assert calls["modes"] == ["intended"]  # ウォームアップ1回
    pcm = b"\x00\x10" * 48000  # 48kHz stereo 0.5秒分相当
    assert engine.transcribe(pcm) == "明日の天気は晴れです。"
    assert calls["modes"] == ["intended", "intended"]
    assert calls["audio_len"] == 8000  # 16kHz mono 0.5秒


def test_haas_threads_resolve():
    assert stt.haas_threads_resolve(0) == max(1, min(4, __import__("os").cpu_count() or 2))
    assert stt.haas_threads_resolve(2) == 2
    assert stt.haas_threads_resolve(99) == 8


def test_ensure_haas_model_downloads_missing(tmp_path, monkeypatch):
    import hashlib as _hashlib

    payload = b"model-bytes"
    monkeypatch.setattr(stt, "HAAS_ONNX_FILES", {
        "config.json": (len(payload),
                        _hashlib.sha256(payload).hexdigest()),
    })

    def fake_download(url, dest, **kw):
        assert stt.HAAS_REVISION in url
        Path(dest).write_bytes(payload)
        return len(payload)

    monkeypatch.setattr(stt, "download_with_deadline", fake_download)
    assert stt.ensure_haas_model(tmp_path) == tmp_path
    assert (tmp_path / "config.json").read_bytes() == payload
    # 2回目は検証のみでダウンロードしない
    monkeypatch.setattr(
        stt, "download_with_deadline",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("DL不要")))
    assert stt.ensure_haas_model(tmp_path) == tmp_path


def test_transcript_post_and_fallback_on_400():
    bot = make_bot()
    bot.cfg.mode = "hybrid"
    bot.cfg.stt_location = "ha"

    class FakeEngine:
        name = "haas-int8-intended"

        def transcribe(self, pcm):
            return "明日の天気は？"

    bot.engine = FakeEngine()
    posted = []

    class FakeBridge:
        async def post_transcript(self, name, seconds, text, **kw):
            raise voice_bot.voice_bridge.VoiceBridgeError(
                "HTTP 400", status=400)

    bot.bridge = FakeBridge()

    async def fake_post_audio(name, pcm, seconds, user_id=None):
        posted.append((name, seconds, user_id))

    bot.post_audio = fake_post_audio
    pcm = b"\x00\x10" * 1920
    asyncio.run(bot.handle_utterance(None, 10, pcm, time.monotonic()))
    # 400拒否→音声フォールバックし、以後はtranscriptを試みない
    assert posted and bot._transcript_rejected is True


def test_transcript_post_success():
    bot = make_bot()
    bot.cfg.mode = "hybrid"
    bot.cfg.stt_location = "ha"

    class FakeEngine:
        name = "sensevoice"

        def transcribe(self, pcm):
            return "こんにちは。"

    bot.engine = FakeEngine()
    got = {}

    class FakeBridge:
        async def post_transcript(self, name, seconds, text, **kw):
            got.update(name=name, text=text, **kw)
            return 42

    bot.bridge = FakeBridge()
    pcm = b"\x00\x10" * 1920
    asyncio.run(bot.handle_utterance(None, 10, pcm, time.monotonic()))
    assert got["text"] == "こんにちは。"
    assert got["stt_engine"] == "sensevoice"
    assert "42" in bot._session_utterance_ids


def test_log_level_parsing_and_filtering(capsys):
    import logging

    import loglevel

    assert loglevel.parse_log_level("quiet") == "quiet"
    assert loglevel.parse_log_level(" VERBOSE ") == "verbose"
    assert loglevel.parse_log_level("bogus") == "normal"
    assert loglevel.parse_log_level("") == "normal"
    assert loglevel.parse_log_level(None) == "normal"
    try:
        loglevel.set_log_level("quiet")
        loglevel.emit("quiet", "warn-line")
        loglevel.emit("normal", "normal-line")
        loglevel.emit("verbose", "verbose-line")
        out = capsys.readouterr().out
        assert "warn-line" in out
        assert "normal-line" not in out
        assert "verbose-line" not in out
        assert loglevel.library_log_level() == logging.WARNING

        loglevel.set_log_level("normal")
        loglevel.emit("normal", "normal-line")
        loglevel.emit("verbose", "verbose-line")
        out = capsys.readouterr().out
        assert "normal-line" in out
        assert "verbose-line" not in out
        # normalではライブラリINFOを抑制する
        assert loglevel.library_log_level() == logging.WARNING

        loglevel.set_log_level("verbose")
        loglevel.emit("verbose", "verbose-line")
        assert "verbose-line" in capsys.readouterr().out
        assert loglevel.library_log_level() == logging.INFO
    finally:
        loglevel.set_log_level("normal")


def test_run_addon_log_level_env():
    assert run_addon.options_to_env({})["LOG_LEVEL"] == "normal"
    env = run_addon.options_to_env({"log_level": "quiet"})
    assert env["LOG_LEVEL"] == "quiet"
    env = run_addon.options_to_env({"log_level": "verbose"})
    assert env["LOG_LEVEL"] == "verbose"


def test_dockerfile_copies_all_local_imports():
    """Dockerfile COPY漏れで起動時ModuleNotFoundErrorにならないこと。

    アドオン内の全.pyがimportするローカルモジュールが、Dockerfileの
    COPY一覧に含まれているか検証する (0.1.11 loglevel.py漏れの再発防止)。
    """
    import ast
    import re

    addon_dir = Path(__file__).parent.parent / "discord_voice_spike"
    dockerfile = (addon_dir / "Dockerfile").read_text(encoding="utf-8")
    copied = set()
    for line in dockerfile.splitlines():
        line = line.strip()
        if line.startswith("COPY ") and "--from" not in line:
            parts = line.split()[1:]
            copied.update(parts[:-1])  # 最後は宛先
    local_modules = {p.stem for p in addon_dir.glob("*.py")}
    missing = []
    for py in sorted(addon_dir.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in local_modules and f"{name}.py" not in copied:
                    missing.append(f"{py.name}: import {name}")
    assert not missing, f"Dockerfile COPY漏れ: {missing}"
    # エントリポイント自体もCOPYされていること
    for entry in ("voice_bot.py", "run_addon.py", "run.sh"):
        assert entry in copied, f"{entry} がDockerfile COPYに無い"
