"""オフライン self-test (実Discord・外部ネットワークへ接続しない)。

APIサーバーを 127.0.0.1 の空きポートで起動し、ワーカー側クライアントと
同じ経路・形式 (Bearer認証、multipart、ロングポーリング) で
往復確認する。音声デコード・VAD・設定検証も含む。
"""

from __future__ import annotations

import io
import json
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path

from .audio_decode import (
    AudioDecodeError,
    decode_reply_to_pcm,
    ogg_opus_packets,
    opus_to_pcm48_stereo,
    wav_to_pcm48_stereo,
)
from .bridge_server import RelayBridgeServer, parse_multipart
from .config import ConfigError, RelayConfig
from .storage import StorageError, VoiceBridgeStore
from .vad import UtteranceSegmenter
from .voice_bot import VoiceBot

TOKEN = "self-test-bridge-token-0123456789"


def make_wav(seconds: float = 0.5, rate: int = 16000,
             channels: int = 1, amplitude: int = 8000) -> bytes:
    frames = b"".join(
        struct.pack("<h", amplitude) * channels
        for _ in range(int(rate * seconds))
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(frames)
    return buf.getvalue()


def make_ogg_opus(packets: list[bytes]) -> bytes:
    """テスト用に最小の Ogg Opus (CRCは0) を組み立てる。"""
    def page(body_packets: list[bytes], seq: int) -> bytes:
        segments: list[int] = []
        body = b""
        for packet in body_packets:
            body += packet
            remaining = len(packet)
            while remaining >= 255:
                segments.append(255)
                remaining -= 255
            segments.append(remaining)
        header = (
            b"OggS" + bytes([0, 0])
            + struct.pack("<q", 0)          # granule
            + struct.pack("<I", 1)          # serial
            + struct.pack("<I", seq)
            + struct.pack("<I", 0)          # CRC (パーサーは検証しない)
            + bytes([len(segments)])
            + bytes(segments)
        )
        return header + body

    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", 0, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<I", 0) + struct.pack("<I", 0)
    return page([head], 0) + page([tags], 1) + page(packets, 2)


def _request(base: str, method: str, path: str, token: str | None = TOKEN,
             data: bytes | None = None,
             content_type: str | None = None):
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def _multipart(fields: dict, filename: str, file_bytes: bytes,
               file_type: str = "audio/wav"):
    boundary = f"----relaytest{uuid.uuid4().hex}"
    chunks = []
    for name, value in fields.items():
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode() + b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        (f'Content-Disposition: form-data; name="file"; '
         f'filename="{filename}"\r\n').encode())
    chunks.append(f"Content-Type: {file_type}\r\n\r\n".encode())
    chunks.append(file_bytes + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def run_self_test() -> int:
    checks: list[str] = []

    def ok(name: str) -> None:
        checks.append(name)
        print(f"[self-test] OK: {name}", flush=True)

    # 設定検証: bridge_token 必須・短すぎ拒否
    try:
        RelayConfig(discord_bot_token="x", voice_channel_id="123").validate()
        raise AssertionError("bridge_token無しが通ってしまった")
    except ConfigError:
        pass
    try:
        RelayConfig(discord_bot_token="x", voice_channel_id="123",
                    bridge_token="short").validate()
        raise AssertionError("短いbridge_tokenが通ってしまった")
    except ConfigError:
        pass
    RelayConfig(discord_bot_token="x", voice_channel_id="123",
                bridge_token=TOKEN).validate()
    # プレースホルダ・非ASCIIトークンは拒否、既定待ち受けはループバック
    for bad_token in (
            "ここに16文字以上のランダム文字列 (ワーカーと共有する合言葉)",
            "あいうえおかきくけこさしすせそたちつてと"):
        try:
            RelayConfig(discord_bot_token="x", voice_channel_id="123",
                        bridge_token=bad_token).validate()
            raise AssertionError(f"不正トークンが通ってしまった: {bad_token}")
        except ConfigError:
            pass
    assert RelayConfig().bind_host == "127.0.0.1"
    ok("設定検証 (bridge_token必須・最小長・プレースホルダ/非ASCII拒否)")

    # 発話者許可リスト + 他Bot除外
    class FakeUser:
        def __init__(self, uid, bot=False):
            self.id = uid
            self.bot = bot
            self.display_name = f"user{uid}"

    assert VoiceBot.is_allowed_speaker(FakeUser(1), {1})
    assert not VoiceBot.is_allowed_speaker(FakeUser(2), {1})
    assert not VoiceBot.is_allowed_speaker(FakeUser(1, bot=True), {1})
    assert VoiceBot.is_allowed_speaker(FakeUser(2), set())
    assert VoiceBot.count_humans(
        [FakeUser(1), FakeUser(2), FakeUser(3, bot=True)], None, {1}) == 1
    ok("発話者許可リスト・他Bot除外")

    # 細工wav (低レート) はOOM前に拒否、multipart末尾 -- は切り詰めない
    try:
        wav_to_pcm48_stereo(make_wav(0.5, rate=100))
        raise AssertionError("低レートwavが通ってしまった")
    except AudioDecodeError:
        pass
    payload, ctype = _multipart({}, "reply.opus", b"abc--")
    _fields, file_bytes, _name = parse_multipart(payload, ctype)
    assert file_bytes == b"abc--", file_bytes
    ok("wav妥当性検証・multipart末尾保持")

    # ストア: index破損復旧 (seq維持)・期限切れ・読み取りで書き直さない
    with tempfile.TemporaryDirectory() as td:
        store = VoiceBridgeStore(Path(td) / "data", max_age_seconds=3600)
        item = store.add_event("joined", {"names": ["tester"]})
        index_path = Path(td) / "data" / "index.json"
        mtime = index_path.stat().st_mtime_ns
        store.list_after("events", "0")
        store.counts()
        assert index_path.stat().st_mtime_ns == mtime, \
            "読み取りでindexを書き直している"
        # 破損させても seq が巻き戻らない
        index_path.write_text("{broken", encoding="utf-8")
        store2 = VoiceBridgeStore(Path(td) / "data", max_age_seconds=3600)
        item2 = store2.add_event("left")
        assert int(item2["id"]) > int(item["id"]), (item, item2)
        assert list((Path(td) / "data").glob("index.json.corrupt-*"))
        # eventサイズ・深さ上限
        for bad_payload in ({"blob": "x" * 20000},
                            {"a": {"b": {"c": {"d": 1}}}}):
            try:
                if "blob" in bad_payload:
                    store2.add_event("joined", bad_payload)
                else:
                    deep = current = {}
                    for _ in range(30):
                        current["a"] = {}
                        current = current["a"]
                    store2.add_event("joined", deep)
                raise AssertionError("大きすぎるeventが通ってしまった")
            except StorageError:
                pass
    ok("index破損復旧・書き直し抑制・event上限")

    # 音声デコード: wav 16kモノラル -> 48kステレオPCM
    pcm = wav_to_pcm48_stereo(make_wav(0.5, 16000, 1))
    assert len(pcm) == 48000 * 2 * 2 // 2, len(pcm)  # 0.5秒分
    pcm = decode_reply_to_pcm({"filename": "reply.wav"},
                              make_wav(0.25, 48000, 2))
    assert len(pcm) == 48000 * 4 // 4
    ok("wavデコード (ffmpeg不要)")

    # Ogg Opus パケット抽出 + ダミーデコーダでのPCM化
    ogg = make_ogg_opus([b"\xfc" + b"\x00" * 40, b"\xfc" + b"\x11" * 300])
    packets = ogg_opus_packets(ogg)
    assert len(packets) == 2 and len(packets[1]) == 301

    class FakeDecoder:
        def decode(self, packet, fec=False):
            return b"\x01\x00" * 1920  # 20ms分ステレオ

    pcm = opus_to_pcm48_stereo(ogg, decoder=FakeDecoder())
    assert len(pcm) == 2 * 3840
    try:
        decode_reply_to_pcm({"filename": "reply.mp3"}, b"ID3xxxx")
        raise AssertionError("mp3が自前デコード対象になってしまった")
    except AudioDecodeError:
        pass
    ok("Ogg Opusパケット抽出・デコード経路 (libopus差し替え)")

    # VAD区切り + 発話wav化
    seg = UtteranceSegmenter(silence=0.3)
    loud = struct.pack("<hh", 10000, 10000) * 960  # 20ms
    utterance = None
    now = 1000.0
    for _ in range(50):  # 1秒有声
        utterance = seg.feed(loud, now) or utterance
        now += 0.02
    for _ in range(30):  # 無音で確定
        utterance = seg.feed(b"\x00" * len(loud), now) or utterance
        now += 0.02
    assert utterance, "発話が確定しなかった"
    wav = VoiceBot.pcm_to_wav(utterance)
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getframerate() == 16000 and wf.getnchannels() == 1
    assert VoiceBot.join_action(1, False) == "join"
    assert VoiceBot.join_action(0, True) == "leave"
    assert VoiceBot.join_action(0, False) == "wait"
    ok("VAD発話区切り・16kHzモノラルwav化・入退室判定")

    # APIサーバー往復
    with tempfile.TemporaryDirectory() as td:
        store = VoiceBridgeStore(Path(td) / "data")
        server = RelayBridgeServer(store, TOKEN, host="127.0.0.1", port=0)
        server.start()
        try:
            base = server.base_url
            # 認証なし・誤トークンは401
            status, _, _ = _request(base, "GET", "/api/voice_bridge/health",
                                    token=None)
            assert status == 401, status
            status, _, _ = _request(base, "GET", "/api/voice_bridge/health",
                                    token="wrong-token-wrong-token")
            assert status == 401, status
            status, body, _ = _request(base, "GET",
                                       "/api/voice_bridge/health")
            assert status == 200
            health = json.loads(body)
            assert health["status"] == "ok" and health["version"]
            ok("API認証 (Bearer必須・health含む)")

            # 深いJSON・NaN・巨大eventは400/413で落ちない
            deep = b'{"type":"joined","x":' + b'{"a":' * 100 \
                + b'1' + b'}' * 100 + b'}'
            status, _, _ = _request(
                base, "POST", "/api/voice_bridge/event", data=deep,
                content_type="application/json")
            assert status in (400, 413), status
            status, _, _ = _request(
                base, "POST", "/api/voice_bridge/event",
                data=b'{"type":"joined","seconds":NaN}',
                content_type="application/json")
            assert status == 400, status
            status, _, _ = _request(
                base, "POST", "/api/voice_bridge/event",
                data=json.dumps(
                    {"type": "joined", "blob": "x" * 100000}).encode(),
                content_type="application/json")
            assert status == 413, status
            ok("event入力上限 (深さ・NaN・サイズ)")

            # イベント投稿と取得 (/api有無どちらも)
            status, body, _ = _request(
                base, "POST", "/api/voice_bridge/event",
                data=json.dumps(
                    {"type": "joined", "names": ["tester"]}).encode(),
                content_type="application/json")
            assert status == 200, body
            event_id = json.loads(body)["id"]
            status, body, _ = _request(
                base, "GET", "/voice_bridge/events?after=0")
            events = json.loads(body)["events"]
            assert events and events[0]["type"] == "joined"
            assert events[0]["payload"]["names"] == ["tester"]
            status, body, _ = _request(base, "GET", "/api/voice_bridge/events")
            data = json.loads(body)
            assert data["events"] == [] and str(data["latest_id"]) == str(event_id)
            ok("イベント投稿・一覧 (after未指定は空+latest_id)")

            # 発話アップロード -> 一覧 -> ダウンロード
            utterance_wav = make_wav(0.5)
            payload, ctype = _multipart(
                {"name": "tester", "seconds": "0.500"},
                "utterance.wav", utterance_wav)
            status, body, _ = _request(
                base, "POST", "/api/voice_bridge/utterance",
                data=payload, content_type=ctype)
            assert status == 200, body
            utterance_id = json.loads(body)["id"]
            status, body, _ = _request(
                base, "GET", "/api/voice_bridge/utterances?after=0")
            items = json.loads(body)["utterances"]
            assert items[0]["name"] == "tester"
            assert items[0]["seconds"] == 0.5
            status, body, headers = _request(
                base, "GET", f"/api/voice_bridge/utterance/{utterance_id}")
            assert status == 200 and body == utterance_wav
            assert "audio/wav" in headers.get("Content-Type", "")
            # wavでない発話は400
            payload, ctype = _multipart(
                {"name": "x", "seconds": "1"}, "utterance.wav",
                b"not a wav file at all........")
            status, _, _ = _request(
                base, "POST", "/api/voice_bridge/utterance",
                data=payload, content_type=ctype)
            assert status == 400, status
            ok("発話アップロード・一覧・取得・形式検証")

            # 返答アップロード (opus) -> 一覧 -> ダウンロード
            payload, ctype = _multipart(
                {"text": "こんにちは", "in_reply_to": utterance_id},
                "reply.opus", ogg, "audio/ogg")
            status, body, _ = _request(
                base, "POST", "/api/voice_bridge/reply",
                data=payload, content_type=ctype)
            assert status == 200, body
            reply = json.loads(body)
            assert reply["filename"].endswith(".opus")
            status, body, _ = _request(
                base, "GET", "/api/voice_bridge/replies?after=0")
            replies = json.loads(body)["replies"]
            assert replies[0]["text"] == "こんにちは"
            assert str(replies[0]["in_reply_to"]) == str(utterance_id)
            status, body, _ = _request(
                base, "GET", f"/api/voice_bridge/reply/{reply['id']}")
            assert status == 200 and body == ogg
            status, _, _ = _request(
                base, "GET", "/api/voice_bridge/reply/99999")
            assert status == 404
            status, _, _ = _request(base, "GET", "/api/voice_bridge/unknown")
            assert status == 404
            ok("返答アップロード (opus)・一覧・取得・404")

            # ロングポーリング: 新着で即時返る / 無ければwaitで返る
            latest = json.loads(_request(
                base, "GET", "/api/voice_bridge/events")[1])["latest_id"]

            def post_later():
                time.sleep(0.3)
                _request(base, "POST", "/api/voice_bridge/event",
                         data=json.dumps({"type": "left"}).encode(),
                         content_type="application/json")

            threading.Thread(target=post_later, daemon=True).start()
            started = time.monotonic()
            status, body, _ = _request(
                base, "GET",
                f"/api/voice_bridge/events?after={latest}&wait=10")
            elapsed = time.monotonic() - started
            events = json.loads(body)["events"]
            assert events and events[0]["type"] == "left", events
            assert elapsed < 5, elapsed
            started = time.monotonic()
            status, body, _ = _request(
                base, "GET",
                f"/api/voice_bridge/events?after={events[0]['id']}&wait=1")
            elapsed = time.monotonic() - started
            assert json.loads(body)["events"] == []
            assert elapsed >= 0.9, elapsed
            ok("ロングポーリング (新着即時・無新着はwait満了)")
        finally:
            server.shutdown()

    print(f"[self-test] 全{len(checks)}項目 OK")
    return 0
