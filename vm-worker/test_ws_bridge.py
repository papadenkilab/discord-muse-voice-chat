#!/usr/bin/env python3
"""Unit tests for ws_bridge.py (+ minimal hybrid_worker WS integration).

Run:  python3 -m unittest test_ws_bridge -v
Uses a raw-socket WebSocket client helper; no third-party packages.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

import ws_bridge
from ws_bridge import WsBridgeServer, validate_frame

TOKEN = "test-token-0123456789abcdef"


def encode_client_frame(opcode: int, payload: bytes, fin: bool = True,
                        mask: bool = True) -> bytes:
    first = (0x80 if fin else 0) | opcode
    mask_bit = 0x80 if mask else 0
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first, mask_bit | length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", first, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", first, mask_bit | 127, length)
    if not mask:
        return header + payload
    mask_key = b"\x01\x02\x03\x04"
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return header + mask_key + masked


class RawWsClient:
    """Minimal RFC 6455 client over a raw socket (masked sends)."""

    def __init__(self, port: int, timeout: float = 5.0):
        self.sock = socket.create_connection(("127.0.0.1", port),
                                             timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""

    def handshake(self) -> str:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET / HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n").encode("ascii")
        self.sock.sendall(request)
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            response += chunk
        head, _, rest = response.partition(b"\r\n\r\n")
        self._buf = rest
        text = head.decode("iso-8859-1")
        assert "101" in text.splitlines()[0], text
        expected = base64.b64encode(hashlib.sha1(
            (key + ws_bridge.WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        assert f"Sec-WebSocket-Accept: {expected}" in text, text
        return text

    def send_frame(self, opcode: int, payload: bytes, fin: bool = True,
                   mask: bool = True) -> None:
        self.sock.sendall(encode_client_frame(opcode, payload, fin, mask))

    def send_json(self, frame: dict) -> None:
        self.send_frame(0x1, json.dumps(frame).encode("utf-8"))

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("server closed connection")
            self._buf += chunk
        data, self._buf = self._buf[:count], self._buf[count:]
        return data

    def recv_frame(self) -> tuple[int, bytes]:
        header = self._recv_exact(2)
        opcode = header[0] & 0x0F
        masked = header[1] & 0x80
        length = header[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask_key = self._recv_exact(4) if masked else None
        payload = bytearray(self._recv_exact(length)) if length else bytearray()
        if mask_key:
            for i in range(length):
                payload[i] ^= mask_key[i % 4]
        return opcode, bytes(payload)

    def recv_json(self) -> dict:
        opcode, payload = self.recv_frame()
        assert opcode == 0x1, f"expected text frame, got opcode {opcode}"
        return json.loads(payload.decode("utf-8"))

    def hello(self, token: str = TOKEN, session_id: str = "sess-1",
              **extra) -> dict:
        frame = {"v": 1, "type": "hello", "token": token,
                 "client": "test-client", "session_id": session_id}
        frame.update(extra)
        self.send_json(frame)
        return self.recv_json()

    def close(self) -> None:
        try:
            self.send_frame(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class WsBridgeServerTest(unittest.TestCase):
    def setUp(self):
        self.received: list[dict] = []
        self.logs: list[str] = []
        self.server = WsBridgeServer(
            "127.0.0.1", 0, TOKEN,
            on_frame=self.received.append, log=self.logs.append,
            auth_timeout=2.0)
        self.server.start()
        self.clients: list[RawWsClient] = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.server.stop()

    def connect(self) -> RawWsClient:
        client = RawWsClient(self.server.port)
        client.handshake()
        self.clients.append(client)
        return client

    def test_handshake_and_auth_ok(self):
        client = self.connect()
        reply = client.hello(generation=3)
        self.assertEqual(reply["type"], "hello_ok")
        self.assertEqual(reply["session_id"], "sess-1")
        self.assertEqual(reply["v"], 1)
        self.assertEqual(reply["generation"], 3)
        self.assertTrue(self.server.connected)
        # Token must never appear in logs.
        self.assertFalse(any(TOKEN in line for line in self.logs))

    def test_auth_reject_wrong_token(self):
        client = self.connect()
        reply = client.hello(token="wrong-token")
        self.assertEqual(reply["type"], "error")
        opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)  # close after error
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1008)
        self.assertFalse(self.server.connected)
        self.assertEqual(self.received, [])
        self.assertFalse(any("wrong-token" in line for line in self.logs))

    def test_frame_before_hello_rejected(self):
        client = self.connect()
        client.send_json({"v": 1, "type": "joined", "id": "e1",
                          "names": [], "user_ids": [], "payload": {}})
        reply = client.recv_json()
        self.assertEqual(reply["type"], "error")
        self.assertEqual(self.received, [])

    def test_auth_timeout(self):
        server = WsBridgeServer(
            "127.0.0.1", 0, TOKEN, on_frame=lambda f: None,
            log=lambda m: None, auth_timeout=0.3)
        server.start()
        try:
            client = RawWsClient(server.port)
            self.clients.append(client)
            client.handshake()
            reply = client.recv_json()  # error after timeout, no hello sent
            self.assertEqual(reply["type"], "error")
            self.assertIn("timeout", reply["error"])
        finally:
            server.stop()

    def test_masked_frame_roundtrip_and_ack(self):
        client = self.connect()
        client.hello()
        frame = {"v": 1, "type": "joined", "id": "evt-1",
                 "names": ["tester"], "user_ids": ["42"],
                 "payload": {"names": ["tester"], "user_ids": ["42"]}}
        client.send_json(frame)
        ack = client.recv_json()
        self.assertEqual(ack["type"], "ack")
        self.assertEqual(ack["ack_id"], "evt-1")
        self.assertEqual(ack["session_id"], "sess-1")
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0]["type"], "joined")
        self.assertEqual(self.received[0]["session_id"], "sess-1")

        # Server -> client broadcast stamps v/session_id.
        self.assertTrue(self.server.send({
            "type": "reply_sentence", "id": 1000000001,
            "in_reply_to": "evt-1", "text": "こんにちは。",
            "delivery": "text", "sent_at": "2026-12-21T00:00:00+00:00"}))
        reply = client.recv_json()
        self.assertEqual(reply["type"], "reply_sentence")
        self.assertEqual(reply["v"], 1)
        self.assertEqual(reply["session_id"], "sess-1")
        self.assertEqual(reply["text"], "こんにちは。")

    def test_send_without_client_returns_false(self):
        self.assertFalse(self.server.connected)
        self.assertFalse(self.server.send(
            {"type": "filler", "in_reply_to": "x", "text": "うん。"}))

    def test_ping_pong_opcode_and_json(self):
        client = self.connect()
        client.hello()
        client.send_frame(0x9, b"pingdata")
        opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0xA)
        self.assertEqual(payload, b"pingdata")
        client.send_json({"v": 1, "type": "ping", "id": "p1"})
        pong = client.recv_json()
        self.assertEqual(pong["type"], "pong")
        self.assertEqual(pong["id"], "p1")
        self.assertEqual(self.received, [])  # ping not forwarded

    def test_partial_then_final_ordering(self):
        client = self.connect()
        client.hello()
        for index, text in enumerate(["こん", "こんにち", "こんにちは"]):
            client.send_json({
                "v": 1, "type": "transcript_partial", "id": f"p{index}",
                "utterance_client_id": "u1", "text": text,
                "seconds": 0.5 + index * 0.5, "name": "tester",
                "user_id": "42"})
            self.assertEqual(client.recv_json()["ack_id"], f"p{index}")
        client.send_json({
            "v": 1, "type": "transcript_final", "id": "f1",
            "utterance_client_id": "u1", "text": "こんにちは。",
            "seconds": 2.0, "name": "tester", "user_id": "42",
            "stt_engine": "sensevoice"})
        self.assertEqual(client.recv_json()["ack_id"], "f1")
        types = [f["type"] for f in self.received]
        self.assertEqual(types, ["transcript_partial"] * 3
                         + ["transcript_final"])
        self.assertEqual([f["id"] for f in self.received],
                         ["p0", "p1", "p2", "f1"])

    def test_fragmented_text_frame(self):
        client = self.connect()
        client.hello()
        payload = json.dumps({
            "v": 1, "type": "left", "id": "evt-left",
            "names": [], "user_ids": [], "payload": {}}).encode("utf-8")
        client.send_frame(0x1, payload[:10], fin=False)
        client.send_frame(0x9, b"hb")  # control frame interleaved
        opcode, pong = client.recv_frame()
        self.assertEqual((opcode, pong), (0xA, b"hb"))
        client.send_frame(0x0, payload[10:], fin=True)
        self.assertEqual(client.recv_json()["ack_id"], "evt-left")
        self.assertEqual([f["type"] for f in self.received], ["left"])

    def test_unmasked_client_frame_rejected(self):
        client = self.connect()
        client.hello()
        client.send_frame(0x1, b"{}", mask=False)
        opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1002)

    def test_binary_frame_rejected(self):
        client = self.connect()
        client.hello()
        client.send_frame(0x2, b"\x00\x01")
        opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1003)

    def test_invalid_frame_gets_error_but_stays_connected(self):
        client = self.connect()
        client.hello()
        client.send_json({"v": 1, "type": "transcript_final", "id": "x"})
        reply = client.recv_json()
        self.assertEqual(reply["type"], "error")
        client.send_json({"v": 1, "type": "ping", "id": "still-up"})
        self.assertEqual(client.recv_json()["type"], "pong")
        self.assertEqual(self.received, [])


class ValidateFrameTest(unittest.TestCase):
    def test_valid_frames(self):
        valid = [
            {"v": 1, "type": "hello", "token": "t", "client": "c",
             "session_id": "s"},
            {"v": 1, "type": "ping"},
            {"v": 1, "type": "ack", "ack_id": "a1"},
            {"v": 1, "type": "joined", "id": "e1", "names": ["a"],
             "user_ids": ["1"], "payload": {}},
            {"v": 1, "type": "heard", "id": "e2", "payload": {}},
            {"v": 1, "type": "transcript_partial", "id": "p1",
             "utterance_client_id": "u1", "text": "あ", "seconds": 1.0,
             "name": "a", "user_id": "1"},
            {"v": 1, "type": "transcript_final", "id": "f1",
             "utterance_client_id": "u1", "text": "あ。", "seconds": 1.0,
             "name": "a", "user_id": "1", "stt_engine": "haas"},
            {"v": 1, "type": "utterance_audio_chunk",
             "utterance_client_id": "u1", "seq": 0,
             "data_b64": "AAAA", "format": "wav"},
            {"v": 1, "type": "utterance_audio_final", "id": "a1",
             "utterance_client_id": "u1", "seconds": 1.0, "name": "a",
             "user_id": "1", "format": "wav", "chunks": 3},
            {"v": 1, "type": "reply_sentence", "id": 1000000001,
             "in_reply_to": "f1", "text": "はい。", "delivery": "text",
             "sent_at": "2026-12-21T00:00:00+00:00"},
            {"v": 1, "type": "filler", "in_reply_to": "f1",
             "text": "うん。"},
            {"v": 1, "type": "hello_ok", "session_id": "s"},
        ]
        for frame in valid:
            self.assertIsNone(validate_frame(frame), frame)

    def test_invalid_frames(self):
        invalid = [
            None,
            "not-a-dict",
            {"v": 2, "type": "ping"},
            {"v": 1, "type": "unknown_type"},
            {"v": 1},
            {"v": 1, "type": "hello", "client": "c"},          # no token
            {"v": 1, "type": "hello", "token": ""},
            {"v": 1, "type": "ack"},                            # no ack_id
            {"v": 1, "type": "joined", "names": "not-a-list"},
            {"v": 1, "type": "joined", "id": "e1", "payload": []},
            {"v": 1, "type": "transcript_final", "id": "f1",
             "utterance_client_id": "u1"},                      # no text
            {"v": 1, "type": "transcript_partial", "id": "p1",
             "utterance_client_id": "u1", "text": "あ",
             "seconds": -1},
            {"v": 1, "type": "utterance_audio_chunk",
             "utterance_client_id": "u1", "seq": -1, "data_b64": "AAAA"},
            {"v": 1, "type": "utterance_audio_chunk",
             "utterance_client_id": "u1", "seq": 0},            # no data
            {"v": 1, "type": "utterance_audio_final", "id": "a1",
             "utterance_client_id": "u1", "chunks": "three"},
            {"v": 1, "type": "reply_sentence", "id": 1, "text": ""},
        ]
        for frame in invalid:
            self.assertIsNotNone(validate_frame(frame), frame)


class HybridWorkerWsIntegrationTest(unittest.TestCase):
    """joined via WS activates from idle; partial/final/audio handled;
    replies and filler go back over WS; duplicates are acked only."""

    def setUp(self):
        import hybrid_worker
        self.hw = hybrid_worker
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        cfg = SimpleNamespace(
            poll_interval=0.5, idle_poll_interval=5.0,
            utterance_long_poll_wait_seconds=5.0, engine_hold_seconds=60.0,
            allowed_speakers=[], allow_bots=False,
            reply_delivery="text", reply_provider="echo",
            stt_location="ha", stt_engine="sensevoice",
            whisper_model="small", whisper_dir="", sensevoice_dir="",
            tts_engine="chibi", tts_voice="", irodori_model="",
            irodori_voice_file="", irodori_threads=0,
            irodori_precision="int8", corrections={},
            ha_quick_answers_enabled=False, max_reply_chars=4000,
            filler_enabled=True, filler_delay=1.0,
            max_processing_attempts=3, retry_backoff_seconds=0.0,
            ws_enabled=True, ws_host="127.0.0.1", ws_port=0,
            ws_token=TOKEN,
        )
        self.http_posts: list = []
        test = self

        class FakeClient:
            def fetch_events(self, after=None, wait=None):
                return [], after

            def fetch_utterances(self, after=None, wait=None):
                return [], after

            def post_reply_text(self, text, in_reply_to,
                                idempotency_key=None):
                test.http_posts.append((text, in_reply_to))
                return True

            def download_utterance(self, uid):
                raise AssertionError("WS audio must not be downloaded")

        class FakeQueue:
            def cleanup_stale(self):
                pass

            def cleanup_old(self):
                pass

        self.worker = hybrid_worker.HybridWorker(
            cfg, client=FakeClient(), muse_queue=FakeQueue(),
            state_path=tmp / "voice_state.json",
            history_path=tmp / "history.jsonl")
        self.worker.filler_dir = tmp / "fillers"
        self.assertTrue(self.worker._start_ws_server())
        self.client = RawWsClient(self.worker._ws_server.port)
        self.client.handshake()
        self.assertEqual(self.client.hello()["type"], "hello_ok")

    def tearDown(self):
        self.client.close()
        self.worker._stop_ws_server()
        self.tmp.cleanup()

    def send_and_ack(self, frame: dict) -> None:
        self.client.send_json(frame)
        ack = self.client.recv_json()
        self.assertEqual(ack["type"], "ack")
        self.assertEqual(ack["ack_id"], frame["id"])

    def test_joined_partial_final_audio_and_filler(self):
        worker = self.worker
        self.assertFalse(worker.active)
        self.send_and_ack({
            "v": 1, "type": "joined", "id": "evt-join",
            "names": ["tester"], "user_ids": ["42"],
            "payload": {"names": ["tester"], "user_ids": ["42"]}})
        worker.poll_once(0, 0)
        self.assertTrue(worker.active)  # joined via WS activates from idle
        greeting = self.client.recv_json()
        self.assertEqual(greeting["type"], "reply_sentence")
        self.assertEqual(greeting["in_reply_to"], "evt-join")
        self.assertGreaterEqual(greeting["id"], 1_000_000_000)
        self.assertEqual(greeting["delivery"], "text")
        self.assertEqual(self.http_posts, [])  # WS preferred over HTTP

        # Partials are stored, never replied to.
        for index in range(2):
            self.send_and_ack({
                "v": 1, "type": "transcript_partial", "id": f"p{index}",
                "utterance_client_id": "u1", "text": "こんにち",
                "seconds": 1.0, "name": "tester", "user_id": "42"})
        worker.poll_once(0, 0)
        self.assertEqual(worker._ws_partials["u1"]["count"], 2)

        final = {
            "v": 1, "type": "transcript_final", "id": "utt-1",
            "utterance_client_id": "u1", "text": "こんにちは",
            "seconds": 1.5, "name": "tester", "user_id": "42",
            "stt_engine": "sensevoice"}
        self.send_and_ack(final)
        worker.poll_once(0, 0)
        reply = self.client.recv_json()
        self.assertEqual(reply["type"], "reply_sentence")
        self.assertEqual(reply["in_reply_to"], "utt-1")
        self.assertIn("こんにちは", reply["text"])
        self.assertNotIn("u1", worker._ws_partials)  # consumed by final

        # Duplicate final: acked, not reprocessed (no second reply).
        self.send_and_ack(final)
        worker.poll_once(0, 0)
        self.client.sock.settimeout(0.3)
        with self.assertRaises((socket.timeout, TimeoutError)):
            self.client.recv_json()
        self.client.sock.settimeout(5.0)

        # Filler over WS.
        self.assertTrue(worker._post_filler("ws-utt-2"))
        filler = self.client.recv_json()
        self.assertEqual(filler["type"], "filler")
        self.assertEqual(filler["in_reply_to"], "utt-2")

        # Utterance audio chunks assembled; no HTTP download.
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x00" * 1600)
        audio = buf.getvalue()
        half = len(audio) // 2
        for seq, part in enumerate([audio[:half], audio[half:]]):
            self.client.send_json({
                "v": 1, "type": "utterance_audio_chunk",
                "utterance_client_id": "u2", "seq": seq,
                "data_b64": base64.b64encode(part).decode("ascii"),
                "format": "wav"})
        # Chunks carry no id, hence no ack; wait until queued by
        # sending the final and reading its ack.
        self.send_and_ack({
            "v": 1, "type": "utterance_audio_final", "id": "utt-3",
            "utterance_client_id": "u2", "seconds": 0.1,
            "name": "tester", "user_id": "42", "format": "wav",
            "chunks": 2})

        class FakeStt:
            def transcribe_16k_mono(self, pcm):
                return "テストです"

        worker.stt_loader = lambda *args: FakeStt()
        worker.poll_once(0, 0)
        reply = self.client.recv_json()
        self.assertEqual(reply["type"], "reply_sentence")
        self.assertEqual(reply["in_reply_to"], "utt-3")
        self.assertIn("テストです", reply["text"])
        self.assertEqual(self.http_posts, [])

        # left via WS deactivates.
        self.send_and_ack({
            "v": 1, "type": "left", "id": "evt-left",
            "names": [], "user_ids": [], "payload": {}})
        worker.poll_once(0, 0)
        self.assertFalse(worker.active)

    def test_ws_refused_without_token(self):
        self.worker.cfg.ws_token = ""
        self.worker._stop_ws_server()
        self.assertFalse(self.worker._start_ws_server())
        self.assertIsNone(self.worker._ws_server)


if __name__ == "__main__":
    unittest.main()
