#!/usr/bin/env python3
"""文字起こしエンジン (SenseVoice / faster-whisper)。

- sensevoice (既定): sherpa-onnx の SenseVoice int8 モデル。非自己回帰で
  Whisper 系より桁違いに速い。モデル (約156MB) は初回起動時に公式
  GitHub releases から models/ 配下へダウンロードしてキャッシュする
- whisper: faster-whisper (whisper_model でサイズ選択)。精度優先の代替

どちらも VM 内で完結し、音声の外部送信はない。
モデル取得に失敗した場合は例外を上げて止める (自動フォールバックはしない。
原因が隠れるため)。
"""

from __future__ import annotations

import audioop
import hashlib
import hashlib
import os
import re
import shutil
import tarfile
import threading
import tempfile
import time
import urllib.request
from pathlib import Path

SENSEVOICE_MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
SENSEVOICE_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    f"{SENSEVOICE_MODEL_NAME}.tar.bz2"
)
_TAG_RE = re.compile(r"<\|[^>]*\|>")
# 公式アーカイブと展開後ファイルのSHA256 (固定値。壊れた既存ファイルは
# 再取得し、検証を通らないものは配置しない)
SENSEVOICE_ARCHIVE_SHA256 = (
    "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e")
SENSEVOICE_FILE_SHA256 = {
    "model.int8.onnx":
        "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt":
        "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
}
SENSEVOICE_MAX_ARCHIVE_BYTES = 300 * 1024 * 1024
# ダウンロード全体の期限 (秒)。urlopen の timeout は無通信時間の上限で、
# 少しずつ流れ続ける遅い応答では全体が無制限に伸びるため別に設ける。
# 約156MB を 900秒 = 約1.4Mbps 以上の回線想定
SENSEVOICE_DOWNLOAD_DEADLINE_SECONDS = 900.0
# faster-whisper のモデル取得 (huggingface_hub 経由) の全体期限。
# サイズ上限はライブラリ側に指定手段が無いため期限のみ課す
WHISPER_LOAD_DEADLINE_SECONDS = 1800.0


def download_with_deadline(url: str, dest: Path, *,
                           max_bytes: int, deadline_seconds: float,
                           user_agent: str = "discord-voice-vm",
                           progress=None) -> int:
    """url を dest へ、サイズ上限と全体期限付きでダウンロードする。

    期限は接続開始から数える。少しずつ流れ続けて無通信タイムアウトに
    引っかからない応答でも、全体期限で打ち切る。Content-Length が
    上限を超えていれば本文を読む前に拒否する。取得バイト数を返す。
    """
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    deadline = time.monotonic() + deadline_seconds
    downloaded = 0
    # 接続自体にも期限を渡す。ただし残り全体を渡すと、接続後
    # 停滞した読み取りが全体期限いっぱい (最大900秒) 固まるため、
    # 無通信タイムアウトは最大60秒に抑え、読み取りごとに残り
    # 期限へ縮める (停滞読み取りが全体期限を超えない)
    with urllib.request.urlopen(
            req, timeout=max(1.0, min(60.0, deadline - time.monotonic()))
            ) as resp, open(dest, "wb") as f:
        length = resp.headers.get("Content-Length")
        if length is not None:
            try:
                if int(length) > max_bytes:
                    raise RuntimeError(
                        "ダウンロードサイズが上限を超えています "
                        f"(Content-Length {length} > {max_bytes})")
            except ValueError:
                pass  # 不正なヘッダは実測サイズの上限判定に任せる
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"ダウンロードが全体期限 {deadline_seconds:.0f}秒を"
                    "超えたため打ち切りました")
            _set_read_timeout(resp, min(30.0, remaining))
            try:
                # read1 は1回の受信分だけ返るため、停滞しても
                # ソケットタイムアウト (残り期限以下) で戻ってくる。
                # read(n) は n バイト埋まるまで待ち続ける場合がある
                read1 = getattr(resp, "read1", None)
                chunk = read1(1024 * 64) if read1 else resp.read(1024 * 64)
            except (TimeoutError, OSError) as e:
                raise RuntimeError(
                    "ダウンロードが停滞したため打ち切りました "
                    f"({type(e).__name__})") from e
            if not chunk:
                break
            downloaded += len(chunk)
            if downloaded > max_bytes:
                raise RuntimeError("ダウンロードサイズが上限を超えました")
            f.write(chunk)
            if progress is not None:
                progress(downloaded)
    return downloaded


def _set_read_timeout(resp, seconds: float) -> None:
    """応答ソケットの無通信タイムアウトを縮める (取れなければ何もしない)。"""
    obj = resp
    for _ in range(6):
        sock = getattr(obj, "_sock", None) or getattr(obj, "sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            try:
                sock.settimeout(max(0.1, seconds))
            except OSError:
                pass
            return
        obj = getattr(obj, "fp", None) or getattr(obj, "raw", None)
        if obj is None:
            return


# 文字起こし1回の期限。音声長に比例させ、固まったエンジンで
# 常駐全体が止まらないようにする (期限超過時は TimeoutError)
TRANSCRIBE_TIMEOUT_MIN_SECONDS = 30.0
TRANSCRIBE_TIMEOUT_MAX_SECONDS = 600.0


def transcribe_timeout_for(pcm_bytes: int,
                           bytes_per_second: int = 192000) -> float:
    """PCMバイト数から文字起こし期限 (秒) を決める。"""
    seconds = max(0, pcm_bytes) / max(1, bytes_per_second)
    return min(TRANSCRIBE_TIMEOUT_MAX_SECONDS,
               max(TRANSCRIBE_TIMEOUT_MIN_SECONDS, seconds * 2 + 30))


class _TranscribeDeadline:
    """エンジン共通の文字起こし期限 + 直列化。

    期限超過したスレッド自体は止められないため、ロックを握った
    ままにして次の文字起こしと同一エンジンで競合させない
    (次はロック取得待ちにも期限が効く)。
    """

    def _init_transcribe_lock(self) -> None:
        self._transcribe_lock = threading.Lock()

    def _run_transcribe(self, fn, pcm_bytes: int,
                        bytes_per_second: int = 192000):
        timeout = transcribe_timeout_for(pcm_bytes, bytes_per_second)
        deadline = time.monotonic() + timeout
        if not self._transcribe_lock.acquire(
                timeout=max(0.1, deadline - time.monotonic())):
            raise TimeoutError(
                f"文字起こしが期限 {timeout:.0f}秒を超えました"
                " (前回の文字起こしが終わっていません)")
        result: dict = {}

        def run() -> None:
            try:
                result["value"] = fn()
            except BaseException as e:  # noqa: BLE001
                result["error"] = e
            finally:
                self._transcribe_lock.release()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(max(0.1, deadline - time.monotonic()))
        if thread.is_alive():
            raise TimeoutError(
                f"文字起こしが期限 {timeout:.0f}秒を超えました")
        if "error" in result:
            raise result["error"]
        return result.get("value")


def load_with_deadline(factory, deadline_seconds: float, label: str):
    """factory() を全体期限付きで実行する (ライブラリ内DLの暴走対策)。

    期限切れ時は例外を上げる。実行中のスレッド自体は止められない
    (デーモンスレッドなのでプロセス終了と一緒に終わる) が、呼び出し
    側は無制限に待ち続けない。
    """
    result: dict = {}

    def run() -> None:
        try:
            result["value"] = factory()
        except BaseException as e:  # noqa: BLE001 - 呼び出し側へ伝える
            result["error"] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(deadline_seconds)
    if thread.is_alive():
        raise RuntimeError(
            f"{label} が全体期限 {deadline_seconds:.0f}秒以内に"
            "終わりませんでした (モデル取得が遅すぎる可能性)")
    if "error" in result:
        raise result["error"]
    return result.get("value")


# 既存キャッシュのhash前サイズ上限。巨大な細工ファイルでhash計算に
# 時間・I/Oを使わせない (実物: model約239MB / tokens約0.3MB)
SENSEVOICE_FILE_MAX_BYTES = {
    "model.int8.onnx": 300 * 1024 * 1024,
    "tokens.txt": 2 * 1024 * 1024,
}


def sha256_file(path: Path, max_bytes: int | None = None) -> str:
    """SHA256を計算する。max_bytes 超過なら読む前に ValueError。"""
    if max_bytes is not None and Path(path).stat().st_size > max_bytes:
        raise ValueError(f"{Path(path).name} がサイズ上限を超えています")
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sensevoice_files_ok(model_dir: Path) -> bool:
    for name, want in SENSEVOICE_FILE_SHA256.items():
        path = model_dir / name
        try:
            if not path.is_file() or sha256_file(
                    path, SENSEVOICE_FILE_MAX_BYTES[name]) != want:
                return False
        except (OSError, ValueError):
            return False
    return True

def pcm_to_16k_mono(pcm: bytes):
    """48kHzステレオ16bit PCM → 16kHzモノラル float32 (numpy配列)。"""
    import numpy as np

    mono = audioop.tomono(pcm, 2, 0.5, 0.5)
    resampled, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
    return np.frombuffer(resampled, dtype=np.int16).astype(np.float32) / 32768.0


def pcm16k_mono_to_float(pcm: bytes):
    """16kHzモノラル16bit PCM → float32 (変換なし。そのまま正規化のみ)。

    宅内アドオンは16kHzモノラルwavを送るため、48kHzステレオへ膨らませて
    再変換する往復を省くための直接経路。値は int16/32768 で、従来経路が
    最終的に recognizer へ渡していた形式と同じ。
    """
    import numpy as np

    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def strip_sensevoice_tags(text: str) -> str:
    """SenseVoice のメタトークン (<|ja|> <|Speech|> 等) を除去する。"""
    return _TAG_RE.sub("", text).strip()


# ---------------------------------------------------------------------------
# SenseVoice (sherpa-onnx)
# ---------------------------------------------------------------------------


def ensure_sensevoice_model(model_dir: str | Path) -> Path:
    """モデルが無ければダウンロード・展開して、モデルフォルダを返す。

    既存ファイルもSHA256で検証し、不一致なら再取得する。アーカイブと
    展開後ファイルの両方を検証し、通ったものだけ配置する (検証失敗時は
    既存ファイルを壊さない)。
    """
    model_dir = Path(model_dir)
    if sensevoice_files_ok(model_dir):
        return model_dir
    if (model_dir / "model.int8.onnx").exists() or \
            (model_dir / "tokens.txt").exists():
        print("[stt] 既存SenseVoiceモデルのSHA256が一致しないため"
              "再取得します", flush=True)
    model_dir.mkdir(parents=True, exist_ok=True)
    print(f"[stt] SenseVoiceモデルをダウンロードします (約156MB、初回のみ): "
          f"{SENSEVOICE_MODEL_URL}", flush=True)
    t0 = time.monotonic()
    archive = model_dir / ".download.tar.bz2"
    try:
        next_report = [32 * 1024 * 1024]

        def progress(downloaded: int) -> None:
            if downloaded >= next_report[0]:
                print(f"[stt] ダウンロード中… "
                      f"{downloaded // (1024 * 1024)}MB", flush=True)
                next_report[0] += 32 * 1024 * 1024

        downloaded = download_with_deadline(
            SENSEVOICE_MODEL_URL, archive,
            max_bytes=SENSEVOICE_MAX_ARCHIVE_BYTES,
            deadline_seconds=SENSEVOICE_DOWNLOAD_DEADLINE_SECONDS,
            progress=progress)
        got = sha256_file(archive)
        if got != SENSEVOICE_ARCHIVE_SHA256:
            raise RuntimeError(
                f"アーカイブのSHA256が一致しません (実際 {got})")
        print(f"[stt] ダウンロード完了 ({downloaded // (1024 * 1024)}MB、"
              f"{time.monotonic() - t0:.0f}秒、SHA256確認済み)。展開します…",
              flush=True)
        with tempfile.TemporaryDirectory(dir=model_dir) as tmp:
            with tarfile.open(archive, "r:bz2") as tar:
                tar.extractall(tmp, filter="data")
            src = Path(tmp) / SENSEVOICE_MODEL_NAME
            for name, want in SENSEVOICE_FILE_SHA256.items():
                candidate = src / name
                if not candidate.is_file():
                    raise RuntimeError(f"展開結果に {name} がありません")
                if sha256_file(candidate,
                               SENSEVOICE_FILE_MAX_BYTES[name]) != want:
                    raise RuntimeError(f"{name} のSHA256が一致しません")
            for name in SENSEVOICE_FILE_SHA256:
                tmp_dest = model_dir / f".{name}.tmp"
                shutil.copyfile(src / name, tmp_dest)
                tmp_dest.replace(model_dir / name)
    except Exception as e:
        archive.unlink(missing_ok=True)
        raise RuntimeError(
            f"SenseVoiceモデルの取得に失敗しました: {e!r}。"
            "インターネット接続を確認して再起動してください"
            " (自動でwhisperには切り替えません)") from e
    archive.unlink(missing_ok=True)
    if not sensevoice_files_ok(model_dir):
        raise RuntimeError("配置後のSenseVoiceモデル検証に失敗しました")
    print(f"[stt] SenseVoiceモデル準備完了 (合計 {time.monotonic() - t0:.0f}秒、"
          f"保存先 {model_dir})", flush=True)
    return model_dir


class SenseVoiceEngine(_TranscribeDeadline):
    name = "sensevoice"

    def __init__(self, model_dir: str) -> None:
        self._init_transcribe_lock()
        import sherpa_onnx

        path = ensure_sensevoice_model(model_dir)
        threads = max(1, min(4, os.cpu_count() or 2))
        print(
            f"[stt] SenseVoiceモデルを読み込み中 (num_threads={threads})…",
            flush=True,
        )
        t0 = time.monotonic()
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(path / "model.int8.onnx"),
            tokens=str(path / "tokens.txt"),
            num_threads=threads,
            language="ja",
            use_itn=True,
        )
        print(
            f"[stt] SenseVoiceモデル読み込み完了 ({time.monotonic() - t0:.1f}秒)",
            flush=True,
        )

    def transcribe(self, pcm: bytes) -> str:
        """48kHzステレオ16bit PCMを文字起こしする (従来経路)。"""
        return self._run_transcribe(
            lambda: self._transcribe_samples(pcm_to_16k_mono(pcm)),
            len(pcm))

    def transcribe_16k_mono(self, pcm: bytes) -> str:
        """16kHzモノラル16bit PCMを変換なしで文字起こしする。"""
        return self._run_transcribe(
            lambda: self._transcribe_samples(pcm16k_mono_to_float(pcm)),
            len(pcm), bytes_per_second=32000)

    def close(self) -> None:
        self.recognizer = None

    def close(self) -> None:
        self.recognizer = None

    def _transcribe_samples(self, samples) -> str:
        stream = self.recognizer.create_stream()
        stream.accept_waveform(16000, samples)
        self.recognizer.decode_stream(stream)
        return strip_sensevoice_tags(stream.result.text)


# ---------------------------------------------------------------------------
# faster-whisper
# ---------------------------------------------------------------------------


class WhisperEngine(_TranscribeDeadline):
    def __init__(self, model_name: str, model_dir: str) -> None:
        self._init_transcribe_lock()
        from faster_whisper import WhisperModel

        self.name = f"whisper-{model_name}"
        Path(model_dir).mkdir(parents=True, exist_ok=True)
        print(
            f"[stt] Whisperモデル '{model_name}' を読み込み中"
            f" (初回はダウンロードあり、保存先 {model_dir})…",
            flush=True,
        )
        t0 = time.monotonic()
        # 初回はモデル取得 (huggingface_hub) が走るため全体期限を課す
        self.model = load_with_deadline(
            lambda: WhisperModel(
                model_name,
                device="cpu",
                compute_type="int8",
                download_root=model_dir,
            ),
            WHISPER_LOAD_DEADLINE_SECONDS,
            f"Whisperモデル '{model_name}' の準備")
        print(f"[stt] モデル読み込み完了 ({time.monotonic() - t0:.1f}秒)", flush=True)

    def transcribe(self, pcm: bytes) -> str:
        """48kHzステレオ16bit PCMを文字起こしする (従来経路)。"""
        return self._run_transcribe(
            lambda: self._transcribe_samples(pcm_to_16k_mono(pcm)),
            len(pcm))

    def transcribe_16k_mono(self, pcm: bytes) -> str:
        """16kHzモノラル16bit PCMを変換なしで文字起こしする。"""
        return self._run_transcribe(
            lambda: self._transcribe_samples(pcm16k_mono_to_float(pcm)),
            len(pcm), bytes_per_second=32000)

    def close(self) -> None:
        self.model = None

    def close(self) -> None:
        self.model = None

    def _transcribe_samples(self, samples) -> str:
        segments, _info = self.model.transcribe(
            samples,
            language="ja",
            vad_filter=True,
            beam_size=1,  # 速度優先
            condition_on_previous_text=False,
        )
        # 無音・ノイズ区間の幻聴 (「ご視聴ありがとうございます」等) を落とす
        return "".join(
            seg.text for seg in segments if seg.no_speech_prob < 0.6
        ).strip()


def load_engine(stt_engine: str, whisper_model: str, whisper_dir: str,
                sensevoice_dir: str, haas_dir: str = "models/haas-model",
                haas_quant: str = "q4_k", haas_mode: str = "intended"):
    """設定に応じたエンジンを読み込む。失敗時は例外 (フォールバックなし)。"""
    if stt_engine == "haas":
        return HaasEngine(haas_dir, haas_quant, haas_mode)
    if stt_engine == "whisper":
        return WhisperEngine(whisper_model, whisper_dir)
    if stt_engine != "sensevoice":
        print(
            f"[stt] stt_engine='{stt_engine}' は不明な値です。"
            "sensevoice として扱います",
            flush=True,
        )
    return SenseVoiceEngine(sensevoice_dir)



# ---------------------------------------------------------------------------
# Haas-ja-v1.5 (speech.cpp GGUF、intended/verbatim両対応)
# ---------------------------------------------------------------------------
# sherpa-onnx int8変換 (sakurasui) は decoder が verbatim 固定のため、
# フィラー除去 intended を使うには speech.cpp GGUF が必要。speech.cpp
# 公式バイナリは linux x64 のみ (arm64なし) で、かつ AVX2/FMA/F16C
# 必須 (Haswell以降)。Pentium J4205 (Apollo Lake、SSE4.2まで) 等の
# AVXなしCPUでは不正命令で落ちるため、イメージには公式バイナリに
# 加えて SSE4.2 のみでソースビルドした speech-sse42 を同梱し、
# CPUフラグで切り替える。aarch64 では起動時に明示エラーにして
# 呼び出し側で音声送信へ倒す。
HAAS_REPO = "sakasegawa/Haas-ja-v1.5-GGUF"
HAAS_REVISION = "ddee7137f2df76c246607664c136d2a29aba30a2"
HAAS_FILES = {
    "q8_0": ("Haas-629M-ja-v1.5-Q8_0.gguf", 683_840_800,
             "33e969d6609e7f511b2bdadbbe32630ce86ec68f179c9d8ee51639d07aea294b"),
    "q6_k": ("Haas-629M-ja-v1.5-Q6_K.gguf", 536_358_176,
             "46d3563d5903d2fde20454fd3d61c630a9a45c5e682636fd55738da96c2dfca2"),
    "q5_k": ("Haas-629M-ja-v1.5-Q5_K.gguf", 455_480_608,
             "dcf8e22a351ea156bb48109c22c36e8f1b8c35c5669c5a3841679286b47e457d"),
    "q4_k": ("Haas-629M-ja-v1.5-Q4_K.gguf", 379_360_544,
             "7b3070e07c37450d1d66a9bf90d7edb7d753e653aa2f40038f57bb9fed594daf"),
}
HAAS_DOWNLOAD_DEADLINE_SECONDS = 3600.0

SPEECH_BIN_AVX2 = "/usr/local/bin/speech"
SPEECH_BIN_SSE42 = "/usr/local/bin/speech-sse42"


def cpu_flags(cpuinfo_text: str | None = None) -> set[str]:
    """Linux /proc/cpuinfo の flags を集合で返す (読めなければ空)。"""
    if cpuinfo_text is None:
        try:
            cpuinfo_text = Path("/proc/cpuinfo").read_text(
                encoding="utf-8", errors="ignore")
        except OSError:
            return set()
    for line in cpuinfo_text.splitlines():
        if line.startswith("flags"):
            return set(line.split(":", 1)[1].split())
    return set()


def select_speech_binary(flags: set[str] | None = None,
                         exists=None) -> tuple[str, str]:
    """CPUに合う speech バイナリと選択理由を返す。

    公式バイナリは AVX2/FMA/F16C 必須。揃わないCPU (J4205等) では
    SSE4.2 ビルドを使う。どちらも無ければ明示エラーにする
    (不正命令で落ちるより、呼び出し側の音声フォールバックへ倒す)。
    """
    if flags is None:
        flags = cpu_flags()
    if exists is None:
        exists = lambda p: Path(p).is_file()  # noqa: E731
    if {"avx2", "fma", "f16c"} <= flags and exists(SPEECH_BIN_AVX2):
        return SPEECH_BIN_AVX2, "AVX2/FMA/F16Cあり: 公式バイナリ"
    if exists(SPEECH_BIN_SSE42):
        missing = sorted({"avx2", "fma", "f16c"} - flags)
        reason = ("AVX2/FMA/F16C不足 (" + ",".join(missing) + ")"
                  if missing else "公式バイナリなし")
        return SPEECH_BIN_SSE42, f"{reason}: SSE4.2ビルド"
    raise RuntimeError(
        "このCPUで動く speech.cpp バイナリがありません "
        f"(flags不足: {sorted({'avx2', 'fma', 'f16c'} - flags)}、"
        "SSE4.2ビルドも未同梱)。stt_engine を sensevoice/whisper "
        "にするか、stt_location=worker にしてください")




SPEECH_ZIP_URL = (
    "https://github.com/nyosegawa/speech.cpp/releases/download/"
    "v0.20.0/speech-0.20.0-linux-x64-cpu.zip")
SPEECH_ZIP_SHA256 = (
    "656efca32843612ef119de566b90fbe0599b9d451b647144cdb102903b2ac7e9")
SPEECH_ZIP_MAX_BYTES = 64 * 1024 * 1024


def ensure_speech_binary(base_dir: str | Path) -> Path:
    """speech.cpp公式バイナリ (AVX2/FMA/F16C必須) を初回取得する。

    AVXなしCPUでは取得前に明示エラーにする (不正命令回避)。
    HAアドオン側にはSSE4.2ビルド併載があるが、ワーカー単体では
    公式バイナリのみのため、その場合は sensevoice か
    stt_location=ha (アドオン側Haas) を案内する。
    """
    flags = cpu_flags()
    missing = sorted({"avx2", "fma", "f16c"} - flags)
    if missing:
        raise RuntimeError(
            "ワーカー側Haasはspeech.cpp公式バイナリ (AVX2/FMA/F16C"
            f"必須) を使うため、このCPU (不足: {missing}) では"
            "使えません。stt_engine=sensevoice にするか、"
            "HAアドオン側のHaas (SSE4.2ビルド併載、"
            "stt_location=ha) を使ってください")
    dest_dir = Path(base_dir) / "speech-bin"
    binary = dest_dir / "speech"
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / ".download-speech.zip"
    print("[stt] speech.cpp v0.20.0 公式バイナリをダウンロードします"
          " (初回のみ)", flush=True)
    try:
        download_with_deadline(
            SPEECH_ZIP_URL, zip_path,
            max_bytes=SPEECH_ZIP_MAX_BYTES, deadline_seconds=900.0)
        if sha256_file(zip_path, SPEECH_ZIP_MAX_BYTES + 1) != \
                SPEECH_ZIP_SHA256:
            raise RuntimeError("speech.cpp zipのSHA256が一致しません")
        import zipfile
        with zipfile.ZipFile(zip_path) as zf:
            data = zf.read("speech")
        tmp = dest_dir / ".speech.tmp"
        tmp.write_bytes(data)
        tmp.chmod(0o755)
        tmp.replace(binary)
    finally:
        zip_path.unlink(missing_ok=True)
    return binary


def ensure_haas_model(model_dir: str | Path, quant: str) -> Path:
    """Haas GGUF が無ければ初回ダウンロード (SHA256検証) して返す。"""
    filename, size, sha = HAAS_FILES[quant]
    model_dir = Path(model_dir)
    path = model_dir / filename
    if path.is_file() and path.stat().st_size == size \
            and sha256_file(path, size + 1) == sha:
        return path
    model_dir.mkdir(parents=True, exist_ok=True)
    url = (f"https://huggingface.co/{HAAS_REPO}/resolve/"
           f"{HAAS_REVISION}/{filename}")
    print(
        f"[stt] Haas-ja-v1.5モデル ({quant}、約{size // (1024*1024)}MB) を"
        f"ダウンロードします (初回のみ): {url}",
        flush=True,
    )
    t0 = time.monotonic()
    tmp = model_dir / f".download-{filename}"
    try:
        next_report = [64 * 1024 * 1024]

        def progress(downloaded: int) -> None:
            if downloaded >= next_report[0]:
                print(
                    f"[stt] ダウンロード中… {downloaded // (1024 * 1024)}MB"
                    f" / {size // (1024 * 1024)}MB",
                    flush=True,
                )
                next_report[0] += 64 * 1024 * 1024

        downloaded = download_with_deadline(
            url, tmp, max_bytes=size,
            deadline_seconds=HAAS_DOWNLOAD_DEADLINE_SECONDS,
            progress=progress,
        )
        if downloaded != size or sha256_file(tmp, size + 1) != sha:
            raise RuntimeError("Haasモデルのサイズ/SHA256が一致しません")
        tmp.replace(path)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Haasモデルの取得に失敗しました: {e!r}。HAの"
            "インターネット接続と空き容量を確認してアドオンを"
            "再起動してください") from e
    print(
        f"[stt] Haasモデル準備完了 ({time.monotonic() - t0:.0f}秒、"
        f"保存先 {path})",
        flush=True,
    )
    return path


def pcm_to_16k_mono_int16(pcm: bytes) -> bytes:
    """48kHzステレオ16bit PCM → 16kHzモノラル16bit PCM。"""
    mono = audioop.tomono(pcm, 2, 0.5, 0.5)
    converted, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
    return converted


class HaasEngine(_TranscribeDeadline):
    """speech.cpp worker (JSON Lines) 常駐でHaas-ja-v1.5を回す。"""

    def __init__(self, model_dir: str, quant: str = "q8_0",
                 mode: str = "intended", speech_bin: str | None = None,
                 popen=None) -> None:
        self._init_transcribe_lock()
        import json as _json
        import platform
        import subprocess

        self._json = _json
        if quant not in HAAS_FILES:
            quant = "q8_0"
        if mode not in ("intended", "verbatim"):
            mode = "intended"
        self.name = f"haas-{quant}-{mode}"
        self.mode = mode
        machine = platform.machine().lower()
        if popen is None and machine not in ("x86_64", "amd64"):
            raise RuntimeError(
                "Haas (speech.cpp) は linux x64 バイナリのみ配布のため"
                f"このアーキテクチャ ({machine}) では使えません。"
                "stt_engine を sensevoice/whisper にするか、"
                "stt_location=worker にしてください")
        path = ensure_haas_model(model_dir, quant)
        if speech_bin or os.environ.get("SPEECH_BIN"):
            binary = speech_bin or os.environ["SPEECH_BIN"]
            binary_reason = "SPEECH_BIN指定"
        elif popen is not None:
            # テスト用差し替え時は実バイナリの有無を見ない
            binary, binary_reason = SPEECH_BIN_AVX2, "テスト用"
        elif Path(SPEECH_BIN_AVX2).is_file() or \
                Path(SPEECH_BIN_SSE42).is_file():
            binary, binary_reason = select_speech_binary()
        else:
            # ワーカー単体配置: 公式バイナリ (AVX2必須) を初回取得
            binary = str(ensure_speech_binary(Path(model_dir).parent))
            binary_reason = "公式バイナリ取得済み (AVX2)"
        print(f"[stt] speech.cppバイナリ: {binary} ({binary_reason})",
              flush=True)
        threads = max(1, min(4, os.cpu_count() or 2))
        print(
            f"[stt] Haas-ja-v1.5 ({quant}/{mode}) を読み込み中 "
            f"(speech worker、threads={threads})…",
            flush=True,
        )
        t0 = time.monotonic()
        # Botトークン等を子プロセスへ継承させない最小環境
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin",
               "HOME": str(Path(model_dir).parent),
               "LANG": "C.UTF-8"}
        self._proc = (popen or subprocess.Popen)(
            [binary, "worker", str(path), "--device", "cpu",
             "--threads", str(threads),
             "--transcript-mode", mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, text=True,
            encoding="utf-8", bufsize=1,
        )
        self._seq = 0
        ready = self._read_message(timeout=600.0)
        if not ready or ready.get("type") != "ready":
            self.close()
            raise RuntimeError(
                f"speech worker が起動しませんでした: {ready!r}")
        print(
            f"[stt] Haas-ja-v1.5読み込み完了 "
            f"({time.monotonic() - t0:.1f}秒、{mode})",
            flush=True,
        )

    def _read_message(self, timeout: float):
        result: dict = {}

        def run() -> None:
            try:
                line = self._proc.stdout.readline()
                result["value"] = (
                    self._json.loads(line) if line.strip() else None)
            except BaseException as e:  # noqa: BLE001
                result["error"] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("speech worker の応答が期限を超えました")
        if "error" in result:
            raise RuntimeError(
                f"speech worker の応答を読めません: {result['error']!r}")
        return result.get("value")

    def transcribe(self, pcm: bytes) -> str:
        return self._run_transcribe(
            lambda: self._transcribe_inner(pcm), len(pcm))

    def _transcribe_inner(self, pcm: bytes) -> str:
        import base64

        if self._proc.poll() is not None:
            raise RuntimeError("speech worker が終了しています")
        self._seq += 1
        rid = str(self._seq)
        mono = pcm_to_16k_mono_int16(pcm)
        # chunkは1MB程度ずつ (base64で約1.33倍)
        seq = 0
        for off in range(0, max(len(mono), 1), 512 * 1024):
            chunk = mono[off:off + 512 * 1024]
            self._proc.stdin.write(self._json.dumps({
                "type": "chunk", "id": rid, "seq": seq,
                "pcm": base64.b64encode(chunk).decode("ascii"),
            }) + "\n")
            seq += 1
        self._proc.stdin.write(self._json.dumps({
            "type": "transcribe", "id": rid, "sample_rate": 16000,
            "transcript_mode": self.mode,
        }) + "\n")
        self._proc.stdin.flush()
        deadline = time.monotonic() + transcribe_timeout_for(len(pcm))
        while True:
            msg = self._read_message(
                timeout=max(1.0, deadline - time.monotonic()))
            if msg is None:
                raise RuntimeError("speech worker が応答せず終了しました")
            if str(msg.get("id")) != rid:
                continue
            if msg.get("type") == "progress":
                continue
            if msg.get("type") == "end":
                return str(msg.get("text") or "").strip()
            if msg.get("type") in ("error", "cancelled", "fatal"):
                raise RuntimeError(
                    f"Haas文字起こしエラー: {msg.get('error') or msg}")
            # chunk等は読み飛ばす

    def close(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is None:
            return
        self._proc = None
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except OSError:
                pass


def self_test() -> int:
    """SHA256検証の単体確認 (ダウンロードはしない)。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "f.bin"
        path.write_bytes(b"abc")
        assert sha256_file(path) == (
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        assert not sensevoice_files_ok(Path(td))
        # ダウンロードのサイズ上限・全体期限 (偽レスポンスで確認)
        import urllib.request as _urlreq

        class _Resp:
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

        saved_urlopen = _urlreq.urlopen
        try:
            _urlreq.urlopen = lambda req, timeout=None: _Resp(
                [b"x" * 100, b"y" * 100])
            dest = Path(td) / "dl.bin"
            assert download_with_deadline(
                "https://example.invalid/m", dest,
                max_bytes=1000, deadline_seconds=5) == 200
            try:
                download_with_deadline(
                    "https://example.invalid/m", dest,
                    max_bytes=150, deadline_seconds=5)
                raise AssertionError("サイズ上限が効いていない")
            except RuntimeError:
                pass
            # 少しずつ流れ続ける応答は全体期限で打ち切る
            _urlreq.urlopen = lambda req, timeout=None: _Resp(
                [b"x"] * 100, delay=0.05)
            try:
                download_with_deadline(
                    "https://example.invalid/m", dest,
                    max_bytes=100000, deadline_seconds=0.12)
                raise AssertionError("全体期限が効いていない")
            except RuntimeError:
                pass
            # Content-Length が上限超なら本文前に拒否
            class _BigResp(_Resp):
                headers = {"Content-Length": "999999"}

            _urlreq.urlopen = lambda req, timeout=None: _BigResp([b"x"])
            try:
                download_with_deadline(
                    "https://example.invalid/m", dest,
                    max_bytes=1000, deadline_seconds=5)
                raise AssertionError("Content-Length上限が効いていない")
            except RuntimeError:
                pass
        finally:
            _urlreq.urlopen = saved_urlopen
        # ライブラリ内DLの全体期限
        assert load_with_deadline(lambda: 42, 5, "test") == 42
        try:
            load_with_deadline(lambda: time.sleep(2), 0.1, "test")
            raise AssertionError("load期限が効いていない")
        except RuntimeError:
            pass
    print("[stt] self-test OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())


