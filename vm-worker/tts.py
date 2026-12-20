#!/usr/bin/env python3
"""読み上げエンジン (chibi-tts / irodori-cpu / edge-tts)。

- chibi (既定): Node常駐ワーカー (chibi_worker.mjs、JSON Lines)
- irodori: irodori-cpu worker (JSON Lines、モデル常駐)
- edge: edge-tts (Microsoft オンライン。読み上げ文が外部送信される)

worker との通信は select で期限を監視するバイナリ読み取りで行い、
無言で固まった worker でもタイムアウトが効く (期限超過時は worker を
終了して再起動し、1回だけ再試行)。応答行・PCMサイズにも上限がある。
worker へはトークン等の秘密を含む環境変数を継承させない。
Python 3.10〜3.12 前提。
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import select
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

IRODORI_BIN = os.environ.get(
    "IRODORI_BIN", str(Path.home() / ".local" / "bin" / "irodori-cpu"))
IRODORI_HOME = os.environ.get("IRODORI_HOME", str(Path.home()))
READY_TIMEOUT = 1800  # 初回はモデル約1.65GBのDLがあるため長め
SYNTH_TIMEOUT = 300
BASE_DIR = Path(__file__).resolve().parent
CHIBI_NODE_BIN = os.environ.get("CHIBI_NODE_BIN", "node")
CHIBI_WORKER = BASE_DIR / "chibi_worker.mjs"
CHIBI_READY_TIMEOUT = 60
CHIBI_SYNTH_TIMEOUT = 60
CHIBI_VOICES = ("yamato", "mio")
EDGE_SYNTH_TIMEOUT = 60
MAX_WORKER_LINE_BYTES = 16 * 1024 * 1024
MAX_PCM_BYTES = 32 * 1024 * 1024
# edge-tts 出力 (mp3) の上限。書き込み中に監視し、超えたら打ち切る
# (上限なしだと異常な応答でディスクを埋められる)
MAX_EDGE_AUDIO_BYTES = 16 * 1024 * 1024

# worker へ渡す環境変数は許可リスト方式にする。拒否リストだと
# 名前から秘密と分からない変数 (AWS_SESSION_TOKEN 以外の認証情報、
# NODE_OPTIONS 等のコード注入系) が素通りするため。
# プロキシは irodori の初回モデル取得に要る場合だけ渡す
# (プロキシURLに認証情報を含む運用があり、不要な worker へは渡さない)
_ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LANGUAGE", "TZ",
    "TMPDIR", "TEMP", "TMP", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    # Windows で Node / irodori を動かす場合に要るもの
    "SystemRoot", "SYSTEMROOT", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PATHEXT", "COMSPEC",
)
_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
              "http_proxy", "https_proxy", "no_proxy")


def _clean_env(extra: dict | None = None,
               include_proxy: bool = False) -> dict:
    names = _ENV_ALLOWLIST + (_PROXY_ENV if include_proxy else ())
    env = {k: os.environ[k] for k in names if k in os.environ}
    if extra:
        env.update(extra)
    return env



# irodori 初回モデル取得 (worker自身がDLする約1.65GB) の増加量上限。
# 取得先キャッシュの増加がこれを超えたら worker を止める
# (想定外に大きい取得でディスクを埋めない)。既存キャッシュ分は
# 起動前サイズを基準にして数えない
IRODORI_MAX_DOWNLOAD_GROWTH_BYTES = 3 * 1024 * 1024 * 1024


def irodori_cache_dir() -> Path:
    return Path(IRODORI_HOME) / ".cache" / "speech.cpp" / "models"


def dir_size_capped(path: Path, cap: int) -> int:
    """ディレクトリ合計サイズ。cap を超えたら早期に打ち切って返す。"""
    total = 0
    try:
        entries = list(path.rglob("*"))[:20000]
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
                if total > cap:
                    return total
        except OSError:
            continue
    return total


def _valid_sample_rate(value, default: int) -> int:
    try:
        rate = int(value)
    except (TypeError, ValueError):
        return default
    return rate if 8000 <= rate <= 96000 else default


class _JsonLineWorker:
    """JSON Lines worker の共通基盤 (期限付き読み書き)。"""

    name = "worker"
    ready_timeout = 60.0
    synth_timeout = 60.0

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._buf = bytearray()
        self.sample_rate = 24000

    def _spawn(self, cmd: list[str], env: dict,
               cwd: str | None = None) -> None:
        self._buf = bytearray()
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=env, cwd=cwd)

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        self._buf = bytearray()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except OSError:
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    def close(self) -> None:
        self._kill()

    def _readline(self, deadline: float,
                  kill_on_timeout: bool = True) -> bytes:
        """期限までに1行読む。無言・部分行のまま固まっても期限で例外。"""
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise RuntimeError(f"{self.name} worker が動いていません")
        fd = proc.stdout.fileno()
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                line = bytes(self._buf[:idx])
                del self._buf[:idx + 1]
                return line
            if len(self._buf) > MAX_WORKER_LINE_BYTES:
                self._kill()
                raise RuntimeError(
                    f"{self.name} worker の応答行が上限を超えました")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if kill_on_timeout:
                    self._kill()
                raise TimeoutError(
                    f"{self.name} worker が期限内に応答しませんでした")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                if kill_on_timeout:
                    self._kill()
                raise TimeoutError(
                    f"{self.name} worker が期限内に応答しませんでした")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError(
                    f"{self.name} worker が終了しました "
                    f"(終了コード {proc.poll()})")
            self._buf += chunk

    def _read_msg(self, deadline: float,
                  kill_on_timeout: bool = True) -> dict | None:
        line = self._readline(deadline, kill_on_timeout=kill_on_timeout)
        if not line.strip():
            return None
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return None
        return msg if isinstance(msg, dict) else None

    def _send(self, payload: dict, deadline: float) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError(f"{self.name} worker が動いていません")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        fd = proc.stdin.fileno()
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill()
                raise TimeoutError(
                    f"{self.name} worker への送信が期限を超えました")
            _, ready, _ = select.select([], [fd], [], remaining)
            if not ready:
                self._kill()
                raise TimeoutError(
                    f"{self.name} worker への送信が期限を超えました")
            written = os.write(fd, view)
            view = view[written:]

    def _wait_ready(self, timeout: float, label: str,
                    watch=None) -> dict:
        """ready を待つ。watch があれば約5秒ごとに呼ぶ (DL量監視用)。

        watch が例外を上げたら worker を止めて伝播する。
        """
        deadline = time.monotonic() + timeout
        try:
            while True:
                slice_deadline = min(deadline, time.monotonic() + 5.0)
                try:
                    msg = self._read_msg(slice_deadline,
                                     kill_on_timeout=False)
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise
                    if watch is not None:
                        watch()
                    continue
                if watch is not None:
                    watch()
                if msg is None:
                    continue
                if msg.get("type") == "ready":
                    return msg
                if msg.get("type") == "fatal":
                    raise RuntimeError(
                        f"{label} の起動に失敗しました: {msg.get('error')}")
        except BaseException:
            self._kill()  # 部分起動した worker を残さない
            raise

    def _synthesize_with_retry(self, text: str, restart) -> bytes:
        with self._lock:
            try:
                return self._synthesize_once(text)
            except Exception as e:  # noqa: BLE001 - 再起動で1回だけ再試行
                print(f"[tts] {self.name} 合成に失敗 ({e!r})。"
                      "worker を再起動して再試行します", flush=True)
                self._kill()
                restart()
                return self._synthesize_once(text)

    def _write_wav(self, pcm: bytes) -> Path:
        if not pcm or len(pcm) > MAX_PCM_BYTES:
            raise RuntimeError(f"{self.name} の合成結果サイズが不正です")
        fd, name = tempfile.mkstemp(suffix=".wav", prefix="tts-")
        os.close(fd)
        path = Path(name)
        try:
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.sample_rate)
                w.writeframes(pcm)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path

    def _synthesize_once(self, text: str) -> bytes:  # pragma: no cover
        raise NotImplementedError


class EdgeTts:
    name = "edge"

    def __init__(self, voice: str) -> None:
        self.voice = voice
        self.synth_timeout = EDGE_SYNTH_TIMEOUT

    def synthesize(self, text: str) -> Path:
        import asyncio

        import edge_tts

        fd, name = tempfile.mkstemp(suffix=".mp3", prefix="tts-")
        os.close(fd)
        path = Path(name)

        async def save_capped() -> int:
            # save() は上限なしで書き続けるため stream() で受け、
            # 書き込み中に合計サイズを監視して超えたら打ち切る
            total = 0
            with path.open("wb") as out:
                async for chunk in edge_tts.Communicate(
                        text, self.voice).stream():
                    if not isinstance(chunk, dict) \
                            or chunk.get("type") != "audio":
                        continue
                    data = chunk.get("data") or b""
                    if not isinstance(data, (bytes, bytearray)):
                        raise RuntimeError(
                            "edge-tts の合成結果が不正です")
                    total += len(data)
                    if total > MAX_EDGE_AUDIO_BYTES:
                        raise RuntimeError(
                            "edge-tts の合成結果が上限 "
                            f"({MAX_EDGE_AUDIO_BYTES} bytes) を超えました")
                    out.write(data)
            return total

        try:
            total = asyncio.run(asyncio.wait_for(
                save_capped(), timeout=self.synth_timeout))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if total == 0 or path.stat().st_size == 0:
            path.unlink(missing_ok=True)
            raise RuntimeError("edge-tts の合成結果が空でした")
        return path

    def close(self) -> None:
        pass


class IrodoriTts(_JsonLineWorker):
    name = "irodori"

    def __init__(self, model: str, voice_file: str, threads: int,
                 precision: str = "int8") -> None:
        super().__init__()
        self.model = model
        self.precision = normalize_precision(precision)
        self.voice_file = voice_file.strip()
        self.voice_name = "main" if self.voice_file else "none"
        self.threads = threads
        self.sample_rate = 48000
        self.ready_timeout = READY_TIMEOUT
        self.synth_timeout = SYNTH_TIMEOUT
        if self.voice_file and not Path(self.voice_file).is_file():
            raise RuntimeError(
                f"irodori_voice_file が見つかりません: {self.voice_file}。"
                " .voice.gguf のパスを確認してください")
        self._start()

    def _command(self) -> list[str]:
        cmd = [IRODORI_BIN, "worker", self.model,
               "--precision", self.precision]
        if self.threads > 0:
            cmd += ["--threads", str(self.threads)]
        if self.voice_file:
            cmd += ["--add-voice", f"{self.voice_name}={self.voice_file}"]
        return cmd

    def _start(self) -> None:
        Path(IRODORI_HOME).mkdir(parents=True, exist_ok=True)
        print(f"[tts] irodori-cpu worker を起動します (model={self.model}, "
              f"precision={self.precision}, voice={self.voice_name})。"
              "モデルが無ければ初回に約1.65GBのダウンロードがあります…",
              flush=True)
        t0 = time.monotonic()
        cache_dir = irodori_cache_dir()
        baseline = dir_size_capped(
            cache_dir, IRODORI_MAX_DOWNLOAD_GROWTH_BYTES)

        def watch_download() -> None:
            growth = dir_size_capped(
                cache_dir,
                baseline + IRODORI_MAX_DOWNLOAD_GROWTH_BYTES) - baseline
            if growth > IRODORI_MAX_DOWNLOAD_GROWTH_BYTES:
                raise RuntimeError(
                    "irodori モデル取得量が上限 "
                    f"({IRODORI_MAX_DOWNLOAD_GROWTH_BYTES // (1024**3)}GB) "
                    "を超えたため worker を停止します")

        try:
            self._spawn(self._command(),
                        _clean_env({"HOME": IRODORI_HOME},
                                   include_proxy=True))
            msg = self._wait_ready(self.ready_timeout, "irodori-cpu worker",
                                   watch=watch_download)
        except BaseException:
            self._kill()
            raise
        model = msg.get("model") if isinstance(msg.get("model"), dict) else {}
        self.sample_rate = _valid_sample_rate(
            model.get("sample_rate"), 48000)
        print(f"[tts] irodori-cpu 準備完了 ({time.monotonic() - t0:.0f}秒、"
              f"sample_rate={self.sample_rate})", flush=True)

    def _synthesize_once(self, text: str) -> bytes:
        req_id = str(next(self._ids))
        deadline = time.monotonic() + self.synth_timeout
        self._send({"type": "synthesize", "id": req_id, "text": text,
                    "voice": self.voice_name}, deadline)
        pcm = bytearray()
        while True:
            msg = self._read_msg(deadline)
            if msg is None or msg.get("id") != req_id:
                continue
            kind = msg.get("type")
            if kind == "chunk":
                pcm += base64.b64decode(msg.get("pcm", ""), validate=False)
                if len(pcm) > MAX_PCM_BYTES:
                    self._kill()
                    raise RuntimeError("irodori-cpu の合成結果が上限を超えました")
            elif kind == "end":
                if not pcm:
                    raise RuntimeError("irodori-cpu の合成結果が空でした")
                return bytes(pcm)
            elif kind == "error":
                raise RuntimeError(
                    f"irodori-cpu 合成エラー: {msg.get('error')}")

    def synthesize(self, text: str) -> Path:
        return self._write_wav(
            self._synthesize_with_retry(text, self._start))


def normalize_chibi_voice(voice: str) -> str:
    v = (voice or "").strip().lower()
    if v in CHIBI_VOICES:
        return v
    print(f"[tts] chibi_voice='{voice}' は不明な値です。mio として扱います",
          flush=True)
    return "mio"


class ChibiTts(_JsonLineWorker):
    name = "chibi"

    def __init__(self, voice: str = "mio", model_dir: str = "") -> None:
        super().__init__()
        self.voice = normalize_chibi_voice(voice)
        self.model_dir = (model_dir or "").strip() or str(
            BASE_DIR / "models" / "chibi")
        self.sample_rate = 24000
        self.ready_timeout = CHIBI_READY_TIMEOUT
        self.synth_timeout = CHIBI_SYNTH_TIMEOUT
        if not CHIBI_WORKER.is_file():
            raise RuntimeError(
                f"chibi_worker.mjs が見つかりません: {CHIBI_WORKER}")
        if not (BASE_DIR / "node_modules" / "chibi-runtime").is_dir():
            raise RuntimeError(
                "node_modules/chibi-runtime がありません。"
                "run_hybrid.sh 経由で起動するか npm ci を実行してください")
        for rel in ("chibi-tts/chibi-runtime/chibi-tts-int4.gguf",
                    "chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf",
                    "chibi-yomi/words.tsv"):
            if not (Path(self.model_dir) / rel).is_file():
                raise RuntimeError(
                    f"chibiモデルが見つかりません: "
                    f"{Path(self.model_dir) / rel}。"
                    "run_hybrid.sh 経由で起動すると自動取得します")
        self._start()

    def _start(self) -> None:
        t0 = time.monotonic()
        try:
            self._spawn([CHIBI_NODE_BIN, str(CHIBI_WORKER)],
                        _clean_env({"CHIBI_MODEL_DIR": self.model_dir}),
                        cwd=str(BASE_DIR))
        except OSError as e:
            raise RuntimeError(
                f"Node ({CHIBI_NODE_BIN}) を起動できません: {e}。"
                "Node 22以上が必要です") from e
        try:
            msg = self._wait_ready(self.ready_timeout, "chibi worker")
        except BaseException:
            self._kill()
            raise
        self.sample_rate = _valid_sample_rate(msg.get("sample_rate"), 24000)
        print(f"[tts] chibi-tts 準備完了 ({time.monotonic() - t0:.2f}秒、"
              f"voice={self.voice}、sample_rate={self.sample_rate})",
              flush=True)

    def _synthesize_once(self, text: str) -> bytes:
        req_id = str(next(self._ids))
        deadline = time.monotonic() + self.synth_timeout
        self._send({"type": "synthesize", "id": req_id, "text": text,
                    "voice": self.voice}, deadline)
        while True:
            msg = self._read_msg(deadline)
            if msg is None or msg.get("id") != req_id:
                continue
            if msg.get("type") == "end":
                pcm = base64.b64decode(msg.get("pcm", ""), validate=False)
                if not pcm or len(pcm) > MAX_PCM_BYTES:
                    raise RuntimeError("chibi-tts の合成結果サイズが不正です")
                self.sample_rate = _valid_sample_rate(
                    msg.get("sample_rate"), self.sample_rate)
                return pcm
            if msg.get("type") == "error":
                raise RuntimeError(
                    f"chibi-tts 合成エラー: {msg.get('error')}")

    def synthesize(self, text: str) -> Path:
        return self._write_wav(
            self._synthesize_with_retry(text, self._start))


def normalize_precision(precision: str) -> str:
    p = (precision or "").strip().lower()
    if p in ("f32", "int8", "bf16"):
        return p
    print(f"[tts] irodori_precision='{precision}' は不明な値です。"
          "f32 として扱います", flush=True)
    return "f32"


def load_tts(tts_engine: str, edge_voice: str, irodori_model: str,
             irodori_voice_file: str, irodori_threads: int,
             irodori_precision: str = "int8",
             chibi_voice: str = "mio", chibi_model_dir: str = ""):
    """設定に応じたTTSを準備する。失敗時は例外 (フォールバックなし)。"""
    if tts_engine == "edge":
        return EdgeTts(edge_voice)
    if tts_engine == "irodori":
        return IrodoriTts(irodori_model, irodori_voice_file,
                          irodori_threads, irodori_precision)
    if tts_engine != "chibi":
        print(f"[tts] tts_engine='{tts_engine}' は不明な値です。"
              "chibi として扱います", flush=True)
    return ChibiTts(chibi_voice, chibi_model_dir)


def self_test() -> int:
    """期限付き読み取りの単体確認 (実workerは起動しない)。"""
    import sys

    class FakeWorker(_JsonLineWorker):
        name = "fake"

        def __init__(self, script: str) -> None:
            super().__init__()
            self._spawn([sys.executable, "-c", script], _clean_env())

    # 正常系: ready行が読める
    w = FakeWorker(
        "import json,sys; print(json.dumps({'type':'ready'}),flush=True);"
        "sys.stdin.readline()")
    try:
        assert w._wait_ready(5, "fake")["type"] == "ready"
    finally:
        w.close()
    # 無言worker: 期限でTimeoutErrorになり、プロセスも終了する
    w = FakeWorker("import time; time.sleep(30)")
    t0 = time.monotonic()
    try:
        w._wait_ready(0.3, "fake")
        raise AssertionError("無言workerでタイムアウトしなかった")
    except TimeoutError:
        assert time.monotonic() - t0 < 5
    assert w._proc is None
    # 部分行のまま固まるworkerも期限で落ちる
    w = FakeWorker(
        "import sys,time; sys.stdout.write('{\"type\":');"
        "sys.stdout.flush(); time.sleep(30)")
    try:
        w._wait_ready(0.3, "fake")
        raise AssertionError("部分行workerでタイムアウトしなかった")
    except TimeoutError:
        pass
    assert w._proc is None
    # 環境変数は許可リスト方式: 名前から秘密と分からないものも
    # 継承しない (拒否リストだと素通りする)
    saved_env = {k: os.environ.get(k) for k in (
        "FAKE_RELAY_TOKEN_FOR_TEST", "SOME_ARBITRARY_SETTING",
        "NODE_OPTIONS", "HTTPS_PROXY", "PATH")}
    os.environ["FAKE_RELAY_TOKEN_FOR_TEST"] = "x"
    os.environ["SOME_ARBITRARY_SETTING"] = "x"
    os.environ["NODE_OPTIONS"] = "--require=/tmp/evil.js"
    os.environ["HTTPS_PROXY"] = "http://proxy.invalid"
    try:
        env = _clean_env({"CHIBI_MODEL_DIR": "/tmp/models"})
        assert "FAKE_RELAY_TOKEN_FOR_TEST" not in env
        assert "SOME_ARBITRARY_SETTING" not in env
        assert "NODE_OPTIONS" not in env
        # プロキシは明示した場合だけ (irodori のモデル取得用)
        assert "HTTPS_PROXY" not in env
        assert _clean_env(include_proxy=True)["HTTPS_PROXY"] == \
            "http://proxy.invalid"
        assert env["CHIBI_MODEL_DIR"] == "/tmp/models"
        if saved_env["PATH"] is not None:
            assert env["PATH"] == saved_env["PATH"]
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    # edge-tts: 出力上限は書き込み中に効き、空結果も弾く
    import types as _types

    def fake_edge(chunks):
        module = _types.ModuleType("edge_tts")

        class Communicate:
            def __init__(self, text, voice):
                pass

            async def stream(self):
                for chunk in chunks:
                    yield chunk

        module.Communicate = Communicate
        return module

    saved_edge = sys.modules.get("edge_tts")
    try:
        sys.modules["edge_tts"] = fake_edge(
            [{"type": "audio", "data": b"x" * 100},
             {"type": "WordBoundary", "offset": 0}])
        out = EdgeTts("ja-JP-NanamiNeural").synthesize("テスト")
        assert out.stat().st_size == 100
        out.unlink(missing_ok=True)
        sys.modules["edge_tts"] = fake_edge(
            [{"type": "audio",
              "data": b"x" * (MAX_EDGE_AUDIO_BYTES + 1)}])
        try:
            EdgeTts("ja-JP-NanamiNeural").synthesize("テスト")
            raise AssertionError("edge-tts 上限が効いていない")
        except RuntimeError:
            pass
        sys.modules["edge_tts"] = fake_edge([])
        try:
            EdgeTts("ja-JP-NanamiNeural").synthesize("テスト")
            raise AssertionError("edge-tts 空結果が通った")
        except RuntimeError:
            pass
    finally:
        if saved_edge is None:
            sys.modules.pop("edge_tts", None)
        else:
            sys.modules["edge_tts"] = saved_edge
    print("[tts] self-test OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())
