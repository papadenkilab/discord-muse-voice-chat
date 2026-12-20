#!/usr/bin/env python3
"""文字起こしエンジン (SenseVoice / faster-whisper / Haas ONNX)。

- sensevoice (既定): sherpa-onnx の SenseVoice int8 モデル。非自己回帰で
  Whisper 系より桁違いに速い。モデル (約156MB) は初回起動時に公式
  GitHub releases から /data 配下へダウンロードしてキャッシュする
- whisper: faster-whisper (whisper_model でサイズ選択)。精度優先の代替

どちらも宅内で完結し、音声の外部送信はない。
モデル取得に失敗した場合は例外を上げて止める (自動フォールバックはしない。
原因が隠れるため)。
"""

from __future__ import annotations

from loglevel import emit

import audioop
import hashlib
import os
import threading
import re
import shutil
import tarfile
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

# 公式リリース (asr-models) のアーカイブと展開後ファイルのSHA256。
# 2026-12-20 に公式URLから取得した実物で確認済み。モデルを更新する
# ときは3つとも取り直すこと。
SENSEVOICE_ARCHIVE_SHA256 = (
    "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e"
)
SENSEVOICE_FILE_SHA256 = {
    "model.int8.onnx": (
        "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"
    ),
    "tokens.txt": (
        "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"
    ),
}
SENSEVOICE_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
# ダウンロード全体の期限 (秒)。urlopen の timeout は無通信時間の上限で、
# 少しずつ流れ続ける遅い応答では全体が無制限に伸びるため別に設ける。
# 約156MB を 900秒 = 約1.4Mbps 以上の回線想定
SENSEVOICE_DOWNLOAD_DEADLINE_SECONDS = 900.0
# faster-whisper のモデル取得 (huggingface_hub 経由) の全体期限。
# サイズ上限はライブラリ側に指定手段が無いため期限のみ課す
WHISPER_LOAD_DEADLINE_SECONDS = 1800.0


def download_with_deadline(url: str, dest: Path, *,
                           max_bytes: int, deadline_seconds: float,
                           user_agent: str = "discord-voice-spike",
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


def sha256_file(path: str | Path, max_bytes: int | None = None) -> str:
    """SHA256を計算する。max_bytes 超過なら読む前に ValueError。"""
    if max_bytes is not None and Path(path).stat().st_size > max_bytes:
        raise ValueError(f"{Path(path).name} がサイズ上限を超えています")
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sensevoice_files_valid(model_dir: str | Path) -> bool:
    """既存キャッシュが期待どおりのモデルファイルか検証する。"""
    model_dir = Path(model_dir)
    for name, expected in SENSEVOICE_FILE_SHA256.items():
        path = model_dir / name
        try:
            if not path.is_file() or sha256_file(
                    path, SENSEVOICE_FILE_MAX_BYTES[name]) != expected:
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


def strip_sensevoice_tags(text: str) -> str:
    """SenseVoice のメタトークン (<|ja|> <|Speech|> 等) を除去する。"""
    return _TAG_RE.sub("", text).strip()


# ---------------------------------------------------------------------------
# SenseVoice (sherpa-onnx)
# ---------------------------------------------------------------------------


def ensure_sensevoice_model(model_dir: str | Path) -> Path:
    """モデルが無ければダウンロード・展開して、モデルフォルダを返す。"""
    model_dir = Path(model_dir)
    if sensevoice_files_valid(model_dir):
        return model_dir
    if (model_dir / "model.int8.onnx").exists() or (
        model_dir / "tokens.txt"
    ).exists():
        emit("quiet",
            "[stt] 既存のSenseVoiceモデルがSHA256検証に一致しないため"
            "再取得します",
            flush=True,
        )

    model_dir.mkdir(parents=True, exist_ok=True)
    emit("normal",
        f"[stt] SenseVoiceモデルをダウンロードします (約156MB、初回のみ): "
        f"{SENSEVOICE_MODEL_URL}",
        flush=True,
    )
    t0 = time.monotonic()
    archive = model_dir / ".download.tar.bz2"
    try:
        next_report = [32 * 1024 * 1024]

        def progress(downloaded: int) -> None:
            if downloaded >= next_report[0]:
                emit("verbose",
                    f"[stt] ダウンロード中… {downloaded // (1024 * 1024)}MB",
                    flush=True,
                )
                next_report[0] += 32 * 1024 * 1024

        downloaded = download_with_deadline(
            SENSEVOICE_MODEL_URL, archive,
            max_bytes=SENSEVOICE_MAX_DOWNLOAD_BYTES,
            deadline_seconds=SENSEVOICE_DOWNLOAD_DEADLINE_SECONDS,
            progress=progress,
        )
        emit("normal",
            f"[stt] ダウンロード完了 ({downloaded // (1024 * 1024)}MB、"
            f"{time.monotonic() - t0:.0f}秒)。SHA256を検証して展開します…",
            flush=True,
        )
        actual = sha256_file(archive)
        if actual != SENSEVOICE_ARCHIVE_SHA256:
            raise RuntimeError(
                "SenseVoiceアーカイブのSHA256が一致しません "
                f"(期待 {SENSEVOICE_ARCHIVE_SHA256}、実際 {actual})"
            )
        with tempfile.TemporaryDirectory(dir=model_dir) as tmp:
            with tarfile.open(archive, "r:bz2") as tar:
                tar.extractall(tmp, filter="data")
            src = Path(tmp) / SENSEVOICE_MODEL_NAME
            for name, expected in SENSEVOICE_FILE_SHA256.items():
                if not (src / name).is_file():
                    raise RuntimeError(f"展開結果に {name} がありません")
                if sha256_file(src / name,
                               SENSEVOICE_FILE_MAX_BYTES[name]) != expected:
                    raise RuntimeError(f"{name} のSHA256が一致しません")
                shutil.move(str(src / name), str(model_dir / name))
    except Exception as e:
        # 中途半端なファイルを残すと次回も失敗し続けるので掃除する
        archive.unlink(missing_ok=True)
        for name in ("model.int8.onnx", "tokens.txt"):
            (model_dir / name).unlink(missing_ok=True)
        raise RuntimeError(
            f"SenseVoiceモデルの取得に失敗しました: {e!r}。"
            "HAのインターネット接続を確認してアドオンを再起動してください"
            " (自動でwhisperには切り替えません)"
        ) from e
    archive.unlink(missing_ok=True)
    emit("normal",
        f"[stt] SenseVoiceモデル準備完了 (合計 {time.monotonic() - t0:.0f}秒、"
        f"保存先 {model_dir})",
        flush=True,
    )
    return model_dir


class SenseVoiceEngine(_TranscribeDeadline):
    name = "sensevoice"

    def __init__(self, model_dir: str) -> None:
        self._init_transcribe_lock()
        import sherpa_onnx

        path = ensure_sensevoice_model(model_dir)
        threads = max(1, min(4, os.cpu_count() or 2))
        emit("normal",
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
        emit("normal",
            f"[stt] SenseVoiceモデル読み込み完了 ({time.monotonic() - t0:.1f}秒)",
            flush=True,
        )

    def transcribe(self, pcm: bytes) -> str:
        return self._run_transcribe(
            lambda: self._transcribe_inner(pcm), len(pcm))

    def _transcribe_inner(self, pcm: bytes) -> str:
        stream = self.recognizer.create_stream()
        stream.accept_waveform(16000, pcm_to_16k_mono(pcm))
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
        emit("normal",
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
            f"Whisperモデル '{model_name}' の準備",
        )
        emit("normal", f"[stt] モデル読み込み完了 ({time.monotonic() - t0:.1f}秒)", flush=True)

    def transcribe(self, pcm: bytes) -> str:
        return self._run_transcribe(
            lambda: self._transcribe_inner(pcm), len(pcm))

    def _transcribe_inner(self, pcm: bytes) -> str:
        segments, _info = self.model.transcribe(
            pcm_to_16k_mono(pcm),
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
                sensevoice_dir: str, haas_dir: str = "/data/haas-model",
                haas_quant: str | None = None, haas_mode: str = "intended",
                haas_threads: int = 0):
    """設定に応じたエンジンを読み込む。失敗時は例外 (フォールバックなし)。

    haas_quant は speech.cpp GGUF 時代の設定で、ONNX int8 化に伴い
    廃止 (指定されていても無視する。ワーカー側Haasでのみ有効)。
    """
    if stt_engine == "haas":
        if haas_quant:
            emit("quiet",
                "[stt] haas_quant はアドオン側Haas (ONNX int8) では"
                "使われません (無視します)",
                flush=True,
            )
        return HaasEngine(haas_dir, haas_mode, haas_threads)
    if stt_engine == "whisper":
        return WhisperEngine(whisper_model, whisper_dir)
    if stt_engine != "sensevoice":
        emit("quiet",
            f"[stt] stt_engine='{stt_engine}' は不明な値です。"
            "sensevoice として扱います",
            flush=True,
        )
    return SenseVoiceEngine(sensevoice_dir)


# ---------------------------------------------------------------------------
# Haas-ja-v1.5 (ONNX Runtime int8、intended/verbatim両対応)
# ---------------------------------------------------------------------------
# フィラー除去 intended は decoder_joint_intended.onnx への差し替えで
# 実現する非公式ONNX変換 (basyauma-tech/Haas-ja-v1.5-onnx、Apache-2.0)
# と推論パッケージ haas-ja-local[onnx] (同、コミット固定でイメージへ
# 同梱) を使う。ONNX Runtime 公式wheelは実行時にCPU機能を判定して
# 経路を選ぶため、AVX2のない Pentium J4205 (Apollo Lake) でも公式
# 配布のまま動く (実測 int8 intended RTF 0.62〜0.82、threads=4)。
# aarch64 向け wheel もあるため arm64 でも使える。
# モデル合計約628MB・メモリ約1.5GB。初回に /data へダウンロードし
# 全ファイルをSHA256検証する。
HAAS_REPO = "basyauma-tech/Haas-ja-v1.5-onnx"
HAAS_REVISION = "9f1cdd891f2cc3f908e396c30a4df17989c64b0c"
# 相対パス -> (サイズ, SHA256)。2026-12-20 に上記リビジョンの実物
# (HF API の LFS oid と小ファイルの実測) で確認済み
HAAS_ONNX_FILES = {
    "config.json": (707,
                    "d678c663057d908eb58ee4633118b432cbbeef26f35baf78d76a3c6e479307c5"),
    "tokenizer.model": (279608,
                        "52c26a73ac9dcb40088efdbc1861739b7c2af2b2f20eb5ef365f6c8704c020bf"),
    "preprocessor.npz": (133686,
                         "5bfc888f7d8abf1c3df123b47f179b71b69deedd790c1b69349d9bd680c616de"),
    "int8/encoder.onnx": (3198708,
                          "3baca0f30d66aed380f263a1164f585a14e86e2bcc476b97968943e4834c1e7f"),
    "int8/encoder.onnx.data": (609822464,
                               "f0c1cb77df33f345aaa9c27f072502d5703d1a2d67e2d3f7fc0569f84da3dada"),
    "int8/decoder_joint.onnx": (7137058,
                                "96de35dd1ad19a545fcf700f506545a3960717ef138247ca4afa7fd9659b3fde"),
    "int8/decoder_joint_intended.onnx": (
        7139951,
        "279d959262db98a0f6ebc365e98d38ad612761b9a4b10605951c661d31147911"),
}
HAAS_DOWNLOAD_DEADLINE_SECONDS = 3600.0


def haas_threads_resolve(threads: int) -> int:
    """haas_threads (0=自動) を実スレッド数にする。自動は min(4, CPU数)。"""
    if threads and threads > 0:
        return max(1, min(8, threads))
    return max(1, min(4, os.cpu_count() or 2))


def ensure_haas_model(model_dir: str | Path) -> Path:
    """Haas ONNX int8 モデル一式が無ければ初回ダウンロードして返す。

    ファイルごとにサイズ・SHA256を検証し、不足・不一致のものだけ
    取得する (途中失敗時は次回そのファイルから再開できる)。
    """
    model_dir = Path(model_dir)
    missing = []
    for rel, (size, sha) in HAAS_ONNX_FILES.items():
        path = model_dir / rel
        try:
            if not path.is_file() or path.stat().st_size != size \
                    or sha256_file(path, size + 1) != sha:
                missing.append(rel)
        except (OSError, ValueError):
            missing.append(rel)
    if not missing:
        return model_dir
    model_dir.mkdir(parents=True, exist_ok=True)
    total = sum(HAAS_ONNX_FILES[rel][0] for rel in missing)
    emit("normal",
        f"[stt] Haas-ja-v1.5モデル (ONNX int8、約{total // (1024*1024)}MB、"
        f"{len(missing)}ファイル) をダウンロードします (初回のみ): "
        f"https://huggingface.co/{HAAS_REPO}",
        flush=True,
    )
    t0 = time.monotonic()
    done = [0]
    next_report = [64 * 1024 * 1024]
    try:
        for rel in missing:
            size, sha = HAAS_ONNX_FILES[rel]
            dest = model_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".download-{dest.name}")
            url = (f"https://huggingface.co/{HAAS_REPO}/resolve/"
                   f"{HAAS_REVISION}/{rel}")

            def progress(downloaded: int, base: int = done[0]) -> None:
                if base + downloaded >= next_report[0]:
                    emit("verbose",
                        f"[stt] ダウンロード中… "
                        f"{(base + downloaded) // (1024 * 1024)}MB"
                        f" / {total // (1024 * 1024)}MB",
                        flush=True,
                    )
                    next_report[0] += 64 * 1024 * 1024

            downloaded = download_with_deadline(
                url, tmp, max_bytes=size,
                deadline_seconds=HAAS_DOWNLOAD_DEADLINE_SECONDS,
                progress=progress,
            )
            if downloaded != size or sha256_file(tmp, size + 1) != sha:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"{rel} のサイズ/SHA256が一致しません")
            tmp.replace(dest)
            done[0] += size
    except Exception as e:
        raise RuntimeError(
            f"Haasモデルの取得に失敗しました: {e!r}。HAの"
            "インターネット接続と空き容量 (約628MB) を確認して"
            "アドオンを再起動してください") from e
    emit("normal",
        f"[stt] Haasモデル準備完了 ({time.monotonic() - t0:.0f}秒、"
        f"保存先 {model_dir})",
        flush=True,
    )
    return model_dir


class HaasEngine(_TranscribeDeadline):
    """haas-ja-local[onnx] + ONNX Runtime でHaas-ja-v1.5を回す。"""

    def __init__(self, model_dir: str, mode: str = "intended",
                 threads: int = 0, load_fn=None, transcribe_fn=None) -> None:
        self._init_transcribe_lock()
        if mode not in ("intended", "verbatim"):
            mode = "intended"
        self.name = f"haas-int8-{mode}"
        self.mode = mode
        self.threads = haas_threads_resolve(threads)
        path = ensure_haas_model(model_dir)
        if load_fn is None or transcribe_fn is None:
            try:
                from haas_ja_local import load_model, transcribe
            except ImportError as e:
                raise RuntimeError(
                    "haas-ja-local[onnx] が読み込めません "
                    f"({e!r})。アドオンイメージの再ビルドが必要です"
                ) from e
            load_fn = load_fn or load_model
            transcribe_fn = transcribe_fn or transcribe
        self._transcribe_fn = transcribe_fn
        emit("normal",
            f"[stt] Haas-ja-v1.5 (ONNX int8/{mode}) を読み込み中 "
            f"(threads={self.threads})…",
            flush=True,
        )
        t0 = time.monotonic()
        self._backend, self._tokenizer = load_fn(
            path, variant="int8", threads=self.threads)
        emit("normal",
            f"[stt] Haas-ja-v1.5読み込み完了 "
            f"({time.monotonic() - t0:.1f}秒、{mode})",
            flush=True,
        )
        self._warmup()

    def _warmup(self) -> None:
        """初回発話が遅くならないよう1秒の疑似音声で1回推論する。"""
        try:
            import numpy as np

            t = np.arange(16000, dtype=np.float32) / 16000.0
            audio = (0.01 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
            t0 = time.monotonic()
            self._transcribe_fn(
                self._backend, self._tokenizer, audio, mode=self.mode)
            emit("normal",
                f"[stt] Haasウォームアップ完了 "
                f"({time.monotonic() - t0:.1f}秒)",
                flush=True,
            )
        except Exception as e:  # noqa: BLE001 - ウォームアップ失敗で止めない
            emit("quiet", f"[stt] 警告: Haasウォームアップに失敗: {e!r}",
                  flush=True)

    def transcribe(self, pcm: bytes) -> str:
        return self._run_transcribe(
            lambda: self._transcribe_inner(pcm), len(pcm))

    def _transcribe_inner(self, pcm: bytes) -> str:
        result = self._transcribe_fn(
            self._backend, self._tokenizer, pcm_to_16k_mono(pcm),
            mode=self.mode)
        return str(getattr(result, "text", result) or "").strip()
