"""vm-worker ws_client (統合へ接続する側) の単体テスト。

標準ライブラリだけの偽WSサーバーを立て、ハンドシェイク
(Authorizationヘッダー)、hello送信、push受信、返答送信、
切断後の再接続を検証する。
"""

import base64
import hashlib
import json
import socket
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import ws_client  # noqa: E402


def test_derive_and_validate_url():
    assert ws_client.derive_ws_url("https://ha.example.com") == \
        "wss://ha.example.com/api/voice_bridge/ws"
    assert ws_client.derive_ws_url("https://ha.example.com:8123/") == \
        "wss://ha.example.com:8123/api/voice_bridge/ws"
    assert ws_client.derive_ws_url("http://127.0.0.1:8123") == \
        "ws://127.0.0.1:8123/api/voice_bridge/ws"
    assert ws_client.derive_ws_url("not a url") == ""
    assert ws_client.validate_ws_url("wss://ha.example.com/api/voice_bridge/ws") == ""
    assert ws_client.validate_ws_url("https://ha.example.com") != ""
    assert ws_client.validate_ws_url("wss://user:pass@ha.example.com/ws") != ""


class FakeServer:
    """1接続だけ受ける最小WSサーバー。受信フレームを記録する。"""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.headers = ""
        self.received = []
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.sock.close()

    def _run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            try:
                self._serve(conn)
            except (OSError, ConnectionError):
                pass
            finally:
                conn.close()

    def _serve(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        self.headers = data.decode("iso-8859-1")
        key = ""
        for line in self.headers.split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1(
            (key + ws_client.WS_GUID).encode()).digest()).decode()
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        # hello_ok + push を送る
        self._send(conn, {"v": 1, "type": "hello_ok",
                          "latest": {"utterances": "3"}})
        self._send(conn, {"v": 1, "type": "utterance_available",
                          "item": {"id": "4", "delivery": "text",
                                   "text": "こんにちは"}})
        conn.settimeout(5)
        while not self._stop.is_set():
            frame = self._read_frame(conn)
            if frame is None:
                return
            opcode, payload = frame
            if opcode == 0x8:
                return
            if opcode == 0x9:
                self._send_raw(conn, 0xA, payload)
                continue
            if opcode == 0x1:
                self.received.append(json.loads(payload.decode()))
                if self.received[-1].get("type") == "reply_sentence":
                    self._send(conn, {"v": 1, "type": "ack",
                                      "ack_id": self.received[-1]["id"],
                                      "stored_id": "9"})
                    return  # 切断して再接続を促す

    @staticmethod
    def _send(conn, frame):
        FakeServer._send_raw(
            conn, 0x1, json.dumps(frame).encode())

    @staticmethod
    def _send_raw(conn, opcode, payload):
        length = len(payload)
        if length < 126:
            head = struct.pack("BB", 0x80 | opcode, length)
        else:
            head = struct.pack(">BBH", 0x80 | opcode, 126, length)
        conn.sendall(head + payload)

    @staticmethod
    def _read_exact(conn, count):
        data = b""
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def _read_frame(self, conn):
        head = self._read_exact(conn, 2)
        if head is None:
            return None
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(conn, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(conn, 8))[0]
        mask = self._read_exact(conn, 4) if masked else None
        payload = self._read_exact(conn, length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload


def wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_client_connect_push_send_reconnect():
    server = FakeServer()
    server.start()
    frames = []
    client = ws_client.WsBridgeClient(
        f"ws://127.0.0.1:{server.port}/api/voice_bridge/ws",
        "test-token", on_frame=frames.append, log=lambda *a: None,
        reconnect_initial=0.1, reconnect_max=0.2, ping_interval=30)
    try:
        client.start()
        assert wait_for(lambda: client.connected)
        assert wait_for(lambda: any(
            f.get("type") == "utterance_available" for f in frames))
        assert "Authorization: Bearer test-token" in server.headers
        assert wait_for(lambda: any(
            f.get("type") == "hello" for f in server.received))
        assert client.send({
            "v": 1, "type": "reply_sentence", "id": "k1",
            "in_reply_to": "4", "text": "返答です。",
            "idempotency_key": "k1"})
        assert wait_for(lambda: any(
            f.get("type") == "ack" and f.get("stored_id") == "9"
            for f in frames))
        # サーバー切断後に再接続する
        assert wait_for(lambda: server.connections >= 2)
        assert wait_for(lambda: client.connected)
    finally:
        client.stop()
        server.stop()


def test_client_token_provider_fetched_per_connect():
    # 実HAトークンを持たない環境: 接続のたびに短命トークンを取得する
    server = FakeServer()
    server.start()
    issued = []

    def provider():
        issued.append(f"short-lived-{len(issued) + 1}")
        return issued[-1]

    frames = []
    client = ws_client.WsBridgeClient(
        f"ws://127.0.0.1:{server.port}/api/voice_bridge/ws",
        "", on_frame=frames.append, log=lambda *a: None,
        reconnect_initial=0.1, reconnect_max=0.2, ping_interval=30,
        token_provider=provider)
    try:
        client.start()
        assert wait_for(lambda: client.connected)
        assert "Authorization: Bearer short-lived-1" in server.headers
        assert client.send({
            "v": 1, "type": "reply_sentence", "id": "k1",
            "in_reply_to": "4", "text": "返答です。",
            "idempotency_key": "k1"})
        # 切断後の再接続では新しいトークンを取得し直す
        assert wait_for(lambda: server.connections >= 2)
        assert wait_for(
            lambda: "Bearer short-lived-2" in server.headers)
    finally:
        client.stop()
        server.stop()


def test_client_requires_token_or_provider():
    try:
        ws_client.WsBridgeClient(
            "wss://ha.example.com/api/voice_bridge/ws", "",
            on_frame=lambda f: None)
    except ValueError:
        pass
    else:
        raise AssertionError("token無しはValueErrorになるはず")


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)} tests passed")
