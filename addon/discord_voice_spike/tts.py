#!/usr/bin/env python3
"""読み上げエンジン (chibi-tts / irodori-cpu / edge-tts)。

- chibi: Node常駐ワーカー (chibi_worker.mjs、JSON Lines) +
  chibi-runtime 0.2.0 (Apache-2.0) + 公式モデル (イメージ同梱、
  SHA256検証済み)。hybrid時のtext返答を宅内で合成する用途にも使う

- irodori (既定): irodori-cpu の worker モード (モデル常駐、JSON Lines) で
  宅内合成。モデル (約1.65GB) は初回起動時に /data 配下へダウンロードされ
  キャッシュされる (HOME を /data/irodori に向ける)。読み上げ文の外部送信なし
- edge: edge-tts (Microsoft オンライン)。読み上げ文が外部送信される

irodori のモデル取得・worker 起動に失敗した場合は例外を上げて止める
(edge への自動フォールバックはしない。原因が隠れるため)。
合成1回の失敗時は worker を再起動して1回だけ再試行する。

worker との通信は select で期限を監視するバイナリ読み書きで行い、
無言で固まった worker・部分行のまま止まった worker・送信で詰まった
worker でもタイムアウトが効く (期限超過時は worker を終了する)。
応答行・PCMサイズにも上限があり、sample_rate は検証してから使う。
edge 合成にも期限・空結果チェック・失敗時の後始末がある。
(VMワーカー版 tts.py と同じ方式)
"""

from __future__ import annotations

from loglevel import emit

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

IRODORI_BIN = os.environ.get("IRODORI_BIN", "/usr/local/bin/irodori-cpu")
# モデルキャッシュ (~/.cache/speech.cpp/models) を /data に置いて永続化する
IRODORI_HOME = os.environ.get("IRODORI_HOME", "/data/irodori")
READY_TIMEOUT = 1800  # 初回はモデル約1.65GBのDLがあるため長めに待つ
SYNTH_TIMEOUT = 300
EDGE_SYNTH_TIMEOUT = 60
CHIBI_READY_TIMEOUT = 60
CHIBI_SYNTH_TIMEOUT = 60
CHIBI_VOICES = ("mio", "yamato")
CHIBI_BASE_DIR = Path(os.environ.get("CHIBI_BASE_DIR", "/app/chibi"))
CHIBI_MODEL_DIR = os.environ.get(
    "CHIBI_MODEL_DIR", str(CHIBI_BASE_DIR / "models" / "chibi"))
CHIBI_NODE_BIN = os.environ.get("CHIBI_NODE_BIN", "node")
MAX_WORKER_LINE_BYTES = 16 * 1024 * 1024  # 応答1行の上限 (暴走 worker 対策)
MAX_PCM_BYTES = 32 * 1024 * 1024  # 合成結果の上限
# edge-tts 出力 (mp3) の上限。書き込み中に監視し、超えたら打ち切る
MAX_EDGE_AUDIO_BYTES = 16 * 1024 * 1024

# worker へ渡す環境変数は最小限にする。Botトークン・SUPERVISOR_TOKEN
# 等の秘密を子プロセスへ継承させない。
_ENV_ALLOWLIST = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
)


def minimal_env(home: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env["HOME"] = home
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
    """worker が申告した sample_rate を検証する。不正なら既定値。"""
    try:
        rate = int(value)
    except (TypeError, ValueError):
        return default
    return rate if 8000 <= rate <= 96000 else default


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


class IrodoriTts:
    """irodori-cpu worker (JSON Lines) の常駐クライアント。

    リクエスト: {"type":"synthesize","id":..,"text":..,"voice":..}
    応答: chunk 行 (pcm = 16bit LE モノラル base64) のあと end / error 行。
    """

    name = "irodori"

    def __init__(self, model: str, voice_file: str, threads: int,
                 precision: str = "f32") -> None:
        self.model = model
        self.precision = normalize_precision(precision)
        self.voice_file = voice_file.strip()
        self.voice_name = "main" if self.voice_file else "none"
        self.threads = threads
        self._proc: subprocess.Popen | None = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.sample_rate = 48000
        self.ready_timeout = READY_TIMEOUT
        self.synth_timeout = SYNTH_TIMEOUT
        if self.voice_file and not Path(self.voice_file).is_file():
            raise RuntimeError(
                f"irodori_voice_file が見つかりません: {self.voice_file}。"
                "share フォルダに .voice.gguf を置き、パスを確認してください"
                " (例: /share/voice/main.voice.gguf)"
            )
        self._start()

    def _command(self) -> list[str]:
        cmd = [IRODORI_BIN, "worker", self.model, "--precision", self.precision]
        if self.threads > 0:
            cmd += ["--threads", str(self.threads)]
        if self.voice_file:
            cmd += ["--add-voice", f"{self.voice_name}={self.voice_file}"]
        return cmd

    def _start(self) -> None:
        Path(IRODORI_HOME).mkdir(parents=True, exist_ok=True)
        env = minimal_env(IRODORI_HOME)
        emit("normal",
            f"[tts] irodori-cpu worker を起動します (model={self.model}, "
            f"precision={self.precision}, voice={self.voice_name})。"
            "初回はモデル約1.65GBのダウンロードがあり、数分かかります…",
            flush=True,
        )
        t0 = time.monotonic()
        self._buf = bytearray()
        cache_dir = irodori_cache_dir()
        baseline = dir_size_capped(
            cache_dir, IRODORI_MAX_DOWNLOAD_GROWTH_BYTES)
        self._proc = subprocess.Popen(
            self._command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        )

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
            msg = self._wait_ready(self.ready_timeout,
                                   watch=watch_download)
        except BaseException:
            self._kill()  # 部分起動した worker を残さない
            raise
        model = msg.get("model") if isinstance(msg.get("model"), dict) else {}
        self.sample_rate = _valid_sample_rate(
            model.get("sample_rate"), 48000)
        emit("normal",
            f"[tts] irodori-cpu 準備完了 ({time.monotonic() - t0:.0f}秒、"
            f"sample_rate={self.sample_rate})",
            flush=True,
        )

    def _wait_ready(self, timeout: float, watch=None) -> dict:
        """ready を待つ。watch があれば約5秒ごとに呼ぶ (DL量監視用)。"""
        deadline = time.monotonic() + timeout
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
                    "irodori-cpu worker の起動に失敗しました: "
                    f"{msg.get('error')}")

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
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    def _readline(self, deadline: float,
                  kill_on_timeout: bool = True) -> bytes:
        """期限までに1行読む。無言・部分行のまま固まっても期限で例外。"""
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise RuntimeError("irodori-cpu worker が動いていません")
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
                    "irodori-cpu worker の応答行が上限を超えました")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if kill_on_timeout:
                    self._kill()
                raise TimeoutError(
                    "irodori-cpu worker が期限内に応答しませんでした")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                if kill_on_timeout:
                    self._kill()
                raise TimeoutError(
                    "irodori-cpu worker が期限内に応答しませんでした")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError(
                    "irodori-cpu worker が終了しました "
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
        """期限付きでリクエストを送る (送信詰まりでも固まらない)。"""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("irodori-cpu worker が動いていません")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        fd = proc.stdin.fileno()
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill()
                raise TimeoutError(
                    "irodori-cpu worker への送信が期限を超えました")
            _, ready, _ = select.select([], [fd], [], remaining)
            if not ready:
                self._kill()
                raise TimeoutError(
                    "irodori-cpu worker への送信が期限を超えました")
            written = os.write(fd, view)
            view = view[written:]

    def _synthesize_once(self, text: str) -> bytes:
        """PCM (16bit LE モノラル) を返す。失敗時は例外。"""
        req_id = str(next(self._ids))
        deadline = time.monotonic() + self.synth_timeout
        self._send(
            {"type": "synthesize", "id": req_id, "text": text,
             "voice": self.voice_name},
            deadline,
        )
        pcm = bytearray()
        while True:
            msg = self._read_msg(deadline)
            if msg is None or msg.get("id") != req_id:
                continue
            kind = msg.get("type")
            if kind == "chunk":
                try:
                    chunk = base64.b64decode(
                        msg.get("pcm", ""), validate=True)
                except (ValueError, TypeError) as e:
                    self._kill()
                    raise RuntimeError(
                        "irodori-cpu の合成結果 (base64) が不正です") from e
                pcm += chunk
                if len(pcm) > MAX_PCM_BYTES:
                    self._kill()
                    raise RuntimeError("irodori-cpu の合成結果が大きすぎます")
            elif kind == "end":
                if not pcm or len(pcm) % 2:
                    raise RuntimeError("irodori-cpu の合成結果が不正です")
                return bytes(pcm)
            elif kind == "error":
                raise RuntimeError(
                    f"irodori-cpu 合成エラー: {msg.get('error')}"
                )

    def synthesize(self, text: str) -> Path:
        with self._lock:
            try:
                pcm = self._synthesize_once(text)
            except Exception as e:  # noqa: BLE001 - worker再起動で1回だけ再試行
                emit("quiet",
                    f"[tts] irodori 合成に失敗 ({e!r})。worker を再起動して再試行します",
                    flush=True,
                )
                self._kill()
                self._start()
                pcm = self._synthesize_once(text)
        if not pcm or len(pcm) > MAX_PCM_BYTES:
            raise RuntimeError("irodori の合成結果サイズが不正です")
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

    def close(self) -> None:
        self._kill()


def normalize_chibi_voice(voice: str) -> str:
    v = (voice or "").strip().lower()
    if v in CHIBI_VOICES:
        return v
    emit("quiet", f"[tts] chibi_voice='{voice}' は不明な値です。mio として扱います",
          flush=True)
    return "mio"


class ChibiTts(IrodoriTts):
    """chibi-tts Node常駐ワーカー (JSON Lines) のクライアント。

    irodori版と同じ期限付き読み書きを再利用し、応答形式
    (end行にpcm全体) だけ差し替える。合成は直列 (並行合成は
    CPU競合で大幅に遅くなる実測があるため)。
    """

    name = "chibi"

    def __init__(self, voice: str = "mio") -> None:
        self.voice = normalize_chibi_voice(voice)
        self.voice_name = self.voice
        self.model_dir = CHIBI_MODEL_DIR
        self._proc = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.sample_rate = 24000
        self.ready_timeout = CHIBI_READY_TIMEOUT
        self.synth_timeout = CHIBI_SYNTH_TIMEOUT
        worker = CHIBI_BASE_DIR / "chibi_worker.mjs"
        if not worker.is_file():
            raise RuntimeError(f"chibi_worker.mjs が見つかりません: {worker}")
        if not (CHIBI_BASE_DIR / "node_modules" / "chibi-runtime").is_dir():
            raise RuntimeError(
                "node_modules/chibi-runtime がありません "
                "(アドオンイメージの再ビルドが必要です)")
        for rel in ("chibi-tts/chibi-runtime/chibi-tts-int4.gguf",
                    "chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf",
                    "chibi-yomi/words.tsv"):
            if not (Path(self.model_dir) / rel).is_file():
                raise RuntimeError(
                    f"chibiモデルが見つかりません: {Path(self.model_dir) / rel}")
        self._start()

    def _start(self) -> None:
        t0 = time.monotonic()
        self._buf = bytearray()
        env = minimal_env("/tmp")
        env["CHIBI_MODEL_DIR"] = self.model_dir
        try:
            self._proc = subprocess.Popen(
                [CHIBI_NODE_BIN, str(CHIBI_BASE_DIR / "chibi_worker.mjs")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                env=env, cwd=str(CHIBI_BASE_DIR))
        except OSError as e:
            raise RuntimeError(
                f"Node ({CHIBI_NODE_BIN}) を起動できません: {e}。"
                "Node 22以上が必要です") from e
        try:
            msg = self._wait_ready(self.ready_timeout)
        except BaseException:
            self._kill()
            raise
        self.sample_rate = _valid_sample_rate(msg.get("sample_rate"), 24000)
        emit("normal", f"[tts] chibi-tts 準備完了 ({time.monotonic() - t0:.2f}秒、"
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
                try:
                    pcm = base64.b64decode(msg.get("pcm", ""),
                                           validate=True)
                except (ValueError, TypeError) as e:
                    self._kill()
                    raise RuntimeError(
                        "chibi-tts の合成結果 (base64) が不正です") from e
                if not pcm or len(pcm) % 2 or len(pcm) > MAX_PCM_BYTES:
                    raise RuntimeError("chibi-tts の合成結果サイズが不正です")
                self.sample_rate = _valid_sample_rate(
                    msg.get("sample_rate"), self.sample_rate)
                return pcm
            if msg.get("type") == "error":
                raise RuntimeError(
                    f"chibi-tts 合成エラー: {msg.get('error')}")


def normalize_precision(precision: str) -> str:
    """irodori の精度を検証する。不明な値は f32 に倒す。

    AVX-512 の無い CPU では int8 が plain カーネルに落ちて極端に遅い
    (低スペックCPU 実測で合成64〜83秒) ため、既定は f32。
    """
    p = (precision or "").strip().lower()
    if p in ("f32", "int8", "bf16"):
        return p
    emit("quiet",
        f"[tts] irodori_precision='{precision}' は不明な値です。f32 として扱います",
        flush=True,
    )
    return "f32"


def load_tts(tts_engine: str, edge_voice: str, irodori_model: str,
             irodori_voice_file: str, irodori_threads: int,
             irodori_precision: str = "f32", chibi_voice: str = "mio"):
    """設定に応じたTTSを準備する。失敗時は例外 (フォールバックなし)。"""
    if tts_engine == "chibi":
        return ChibiTts(chibi_voice)
    if tts_engine == "edge":
        return EdgeTts(edge_voice)
    if tts_engine != "irodori":
        emit("quiet",
            f"[tts] tts_engine='{tts_engine}' は不明な値です。"
            "irodori として扱います",
            flush=True,
        )
    return IrodoriTts(irodori_model, irodori_voice_file, irodori_threads,
                      irodori_precision)
