"""VMワーカーへの WebSocket クライアント (aiohttp、再接続付き)。

- connect 後 hello {token, client:"ha-addon", session_id} で認証し、
  hello_ok を受けてから connected になる
- 切断時は 1秒→2→4…最大30秒のバックオフで再接続する
  (hello_ok 成功でバックオフをリセット)
- 20秒ごとに ping を送り、受信 ping には pong を返す
- 受信フレームは on_frame(frame) へ渡す (ack/ping/pong/hello_ok/
  error は内部処理)。ack は送信側の待機 (expect_ack) を解決する
- URL・トークンはログに出さない (例外も型名だけ出す。
  aiohttp の例外文字列には接続先URLが含まれ得るため)

aiohttp は discord.py の依存としてアドオンイメージに入っている。
import は接続時まで遅らせる (ws無効時・単体テストで不要なため)。
session_factory を渡すとスタブセッションで差し替えられる:
  session.ws_connect(url) が async context manager (aiohttp互換) か
  awaitable で、ws は send_str/close と async iteration を持つこと。
"""

from __future__ import annotations

import asyncio
import inspect
import uuid

import ws_proto
from loglevel import emit


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value



class _Close:
    pass


_CLOSE = _Close()


def _message_text(msg):
    """aiohttp WSMessage / 文字列を text フレームへ正規化する。"""
    if isinstance(msg, (str, bytes, bytearray)):
        return msg
    msg_type = getattr(msg, "type", None)
    name = getattr(msg_type, "name", None) or str(msg_type)
    if name in ("TEXT", "BINARY"):
        return getattr(msg, "data", None)
    if name in ("CLOSE", "CLOSED", "CLOSING", "ERROR"):
        return _CLOSE
    return None


class WsClient:
    def __init__(
        self,
        url: str,
        token: str,
        on_frame,
        session_id: str | None = None,
        *,
        ping_interval: float = 20.0,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        hello_timeout: float = 10.0,
        session_factory=None,
    ) -> None:
        self._url = url
        self._token = token
        self._on_frame = on_frame
        self.session_id = session_id or uuid.uuid4().hex
        self.ping_interval = ping_interval
        self.reconnect_min = reconnect_min
        self.reconnect_max = reconnect_max
        self.hello_timeout = hello_timeout
        self._session_factory = session_factory
        self._ws = None
        self._session = None
        self._connected = False
        self._stop_event: asyncio.Event | None = None
        self._send_lock = asyncio.Lock()
        self._pending_acks: dict[str, asyncio.Future] = {}
        self.last_pong_at: float | None = None

    @property
    def connected(self) -> bool:
        return self._connected and self._ws is not None

    @staticmethod
    def next_backoff(current: float, maximum: float = 30.0) -> float:
        return min(maximum, current * 2) if current > 0 else maximum

    async def send_frame(self, frame: dict, *, expect_ack: bool = False) -> bool:
        """フレームを送る。未接続・送信失敗なら False (例外は出さない)。

        expect_ack=True で frame["id"] への ack を待てるようにする
        (wait_ack)。送信失敗時は待機登録も取り消す。
        """
        ws = self._ws
        if not self.connected or ws is None:
            return False
        try:
            payload = ws_proto.encode_frame(frame)
        except ValueError:
            emit("quiet", "[ws] 不正なフレームのため送信を中止しました",
                 flush=True)
            return False
        ack_id = str(frame["id"]) if expect_ack and frame.get("id") else None
        if ack_id is not None and ack_id not in self._pending_acks:
            self._pending_acks[ack_id] = \
                asyncio.get_running_loop().create_future()
        try:
            async with self._send_lock:
                await _maybe_await(ws.send_str(payload))
        except Exception as e:  # noqa: BLE001 - 呼び出し側がHTTPへ倒す
            emit("verbose",
                 f"[ws] フレーム送信に失敗しました ({type(e).__name__})",
                 flush=True)
            if ack_id is not None:
                future = self._pending_acks.pop(ack_id, None)
                if future is not None and not future.done():
                    future.cancel()
            return False
        return True

    async def wait_ack(self, ack_id, timeout: float = 10.0) -> bool:
        """expect_ack で送ったフレームへの ack を待つ。"""
        future = self._pending_acks.get(str(ack_id))
        if future is None:
            return False
        try:
            await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
            return True
        except (TimeoutError, asyncio.CancelledError):
            return False
        finally:
            self._pending_acks.pop(str(ack_id), None)

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        await self._close_ws()

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        self._connected = False
        for future in self._pending_acks.values():
            if not future.done():
                future.cancel()
        self._pending_acks.clear()
        if ws is not None:
            try:
                await _maybe_await(ws.close())
            except Exception:  # noqa: BLE001
                pass

    def _make_session(self):
        if self._session_factory is not None:
            return self._session_factory(), {}
        import aiohttp  # discord.py の依存。接続時だけ読む

        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, connect=10))
        return session, {"max_msg_size": 8 * 1024 * 1024}

    async def run(self) -> None:
        """接続→受信→切断時バックオフ再接続を stop() まで繰り返す。"""
        self._stop_event = asyncio.Event()
        backoff = self.reconnect_min
        while not self._stop_event.is_set():
            try:
                established = await self._connect_and_receive()
                if established:
                    backoff = self.reconnect_min
            except asyncio.CancelledError:
                await self._close_ws()
                raise
            except Exception as e:  # noqa: BLE001 - 再接続し続ける
                # 例外文字列にはURLが含まれ得るため型名だけ出す
                emit("quiet",
                     "[ws] ワーカーへの接続が切れました "
                     f"({type(e).__name__})。{backoff:g}秒後に再接続します",
                     flush=True)
            self._connected = False
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=backoff)
                break  # stop() された
            except TimeoutError:
                pass
            backoff = self.next_backoff(backoff, self.reconnect_max)
        await self._close_ws()

    async def _connect_and_receive(self) -> bool:
        """1接続分。hello_ok まで到達したら True。"""
        session, connect_kwargs = self._make_session()
        self._session = session
        established = False
        ping_task = None
        try:
            connect = session.ws_connect(self._url, **connect_kwargs)
            if hasattr(connect, "__aenter__"):
                ws = await connect.__aenter__()
                cm = connect
            else:
                ws = await connect
                cm = None
            self._ws = ws
            try:
                await self._hello(ws)
                established = True
                self._connected = True
                emit("normal", "[ws] ワーカーへ接続しました (hello_ok)",
                     flush=True)
                ping_task = asyncio.create_task(self._ping_loop())
                await self._receive_loop(ws)
            finally:
                self._connected = False
                if ping_task is not None:
                    ping_task.cancel()
                    await asyncio.gather(ping_task, return_exceptions=True)
                await self._close_ws()
                if cm is not None:
                    try:
                        await cm.__aexit__(None, None, None)
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            self._session = None
            try:
                await _maybe_await(session.close())
            except Exception:  # noqa: BLE001
                pass
        return established

    async def _hello(self, ws) -> None:
        payload = ws_proto.encode_frame(
            ws_proto.hello_frame(self._token, self.session_id))
        async with self._send_lock:
            await _maybe_await(ws.send_str(payload))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hello_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ConnectionError("hello timeout")
            raw = await asyncio.wait_for(
                self._next_raw(ws), timeout=remaining)
            if raw is None:
                raise ConnectionError("closed during hello")
            frame = ws_proto.decode_frame(raw)
            frame_type = frame["type"]
            if frame_type == "hello_ok":
                return
            if frame_type == "error":
                # 理由文字列は出さない (認証失敗等。再接続で再試行する)
                raise ConnectionError("hello rejected")
            await self._dispatch(frame, ws)

    async def _ping_loop(self) -> None:
        while self.connected:
            await asyncio.sleep(self.ping_interval)
            if not self.connected:
                return
            if not await self.send_frame(ws_proto.ping_frame()):
                # 送信できない接続は畳んで再接続へ回す
                await self._close_ws()
                return

    async def _next_raw(self, ws):
        """次の text フレーム文字列。close/error なら None。"""
        iterator = getattr(ws, "_ws_proto_iterator", None)
        if iterator is None:
            iterator = ws.__aiter__()
            try:
                ws._ws_proto_iterator = iterator
            except Exception:  # noqa: BLE001 - 属性を付けられない実装
                pass
        while True:
            try:
                msg = await iterator.__anext__()
            except StopAsyncIteration:
                return None
            raw = _message_text(msg)
            if raw is _CLOSE:
                return None
            if raw is not None:
                return raw
            # PING/PONG 等の制御フレームは読み飛ばす

    async def _receive_loop(self, ws) -> None:
        while True:
            raw = await self._next_raw(ws)
            if raw is None:
                return
            try:
                frame = ws_proto.decode_frame(raw)
            except ValueError:
                emit("verbose", "[ws] 不正なフレームを無視しました",
                     flush=True)
                continue
            await self._dispatch(frame, ws)

    async def _dispatch(self, frame: dict, ws=None) -> None:
        frame_type = frame["type"]
        if frame_type == "ping":
            if self.connected:
                await self.send_frame(ws_proto.pong_frame())
            elif ws is not None:
                # hello完了前 (connected=False) でも pong は返す
                async with self._send_lock:
                    await _maybe_await(ws.send_str(
                        ws_proto.encode_frame(ws_proto.pong_frame())))
            return
        if frame_type == "pong":
            self.last_pong_at = asyncio.get_running_loop().time()
            return
        if frame_type == "ack":
            future = self._pending_acks.pop(str(frame["ack_id"]), None)
            if future is not None and not future.done():
                future.set_result(True)
            return
        if frame_type in ("hello_ok", "error"):
            emit("verbose", f"[ws] {frame_type} を受信しました", flush=True)
            return
        await _maybe_await(self._on_frame(frame))

