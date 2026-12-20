#!/usr/bin/env python3
"""使っていないモデルキャッシュの自動削除 (起動時、モデル読み込み前)。

方針 (一貫させる):
- 選択中のエンジン・モデルのキャッシュだけを残し、それ以外は削除する
  - stt_engine=none (hybrid): SenseVoice・whisper 両キャッシュを全削除
  - stt_engine=sensevoice: whisper キャッシュを全削除
  - stt_engine=whisper: SenseVoice キャッシュを削除し、whisper は
    選択中サイズ以外を削除
  - stt_engine=haas: SenseVoice・whisper を削除し、Haas ONNX
    モデルは残す (旧GGUFキャッシュは削除)
  - tts_engine=edge: irodori キャッシュを全削除
  - tts_engine=irodori: 選択中 irodori_model 以外を削除
- どのモデルか判定できないファイル・フォルダは消さない (安全側)。
  選択中モデルを誤って消すより、容量が残る方を選ぶ
- 削除に失敗しても警告ログのみで起動は続行する
- cleanup_unused_models=false で無効化できる

モデルを切り替えて戻す場合は再ダウンロードになる。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

# irodori キャッシュ: <IRODORI_HOME>/.cache/speech.cpp/models/<repo>/<hash>/<file>.gguf
# 実測 (MF): sakasegawa--Irodori-TTS-v5-Small-MF-GGUF/.../Irodori-TTS-1.3B-MF-v5-Q8_0.gguf
# PDD4 の repo 名 sakasegawa/Irodori-TTS-v5-Small-PDD-4step-GGUF は確認済み。
# 判定はフォルダ名の特徴トークンで行い、どれにも当てはまらなければ残す。
_IRODORI_PATTERNS = (
    ("irodori-tts-v5-pdd4", re.compile(r"PDD[-_]?4(step)?", re.IGNORECASE)),
    ("irodori-tts-v5-pdd2", re.compile(r"PDD[-_]?2(step)?", re.IGNORECASE)),
    ("irodori-tts-v5-mf", re.compile(r"[-_]MF[-_]", re.IGNORECASE)),
    # 無印 v5 は上のどれにも当たらない Irodori-TTS-v5-Small 系
    ("irodori-tts-v5", re.compile(r"Irodori-TTS-v5-Small", re.IGNORECASE)),
)

# whisper キャッシュ (faster-whisper / HuggingFace hub 形式):
# models--Systran--faster-whisper-<size>
_WHISPER_RE = re.compile(
    r"^models--.+--faster-whisper-(tiny|base|small|medium|large(?:-v\d)?)$"
)

# SenseVoice キャッシュ内の既知ファイル (stt.py が置くものだけ)
_SENSEVOICE_FILES = ("model.int8.onnx", "tokens.txt", ".download.tar.bz2")

# Haas キャッシュ内の既知ファイル (stt.py が置くものだけ)。
# ONNX int8 一式と、旧 speech.cpp GGUF (0.1.8以前) の残骸
_HAAS_ONNX_FILES = (
    "config.json", "tokenizer.model", "preprocessor.npz",
    "int8/encoder.onnx", "int8/encoder.onnx.data",
    "int8/decoder_joint.onnx", "int8/decoder_joint_intended.onnx",
)
_HAAS_GGUF_FILES = (
    "Haas-629M-ja-v1.5-Q8_0.gguf", "Haas-629M-ja-v1.5-Q6_K.gguf",
    "Haas-629M-ja-v1.5-Q5_K.gguf", "Haas-629M-ja-v1.5-Q4_K.gguf",
)


def classify_irodori_dir(name: str) -> str | None:
    """irodori キャッシュのフォルダ名からモデル名を判定する。不明は None。"""
    for model, pattern in _IRODORI_PATTERNS:
        if pattern.search(name):
            return model
    return None


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _remove(path: Path, label: str, freed: list[int]) -> None:
    try:
        size = _dir_size(path) if path.is_dir() else path.stat().st_size
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
        freed[0] += size
        print(
            f"[cleanup] 削除: {label} ({path.name}、{size / 1e6:.0f}MB)",
            flush=True,
        )
    except OSError as e:
        print(f"[cleanup] 警告: {path} を削除できませんでした: {e}", flush=True)


def _cleanup_irodori(models_dir: Path, keep_model: str | None,
                     freed: list[int]) -> None:
    """keep_model=None なら判定できる irodori キャッシュを全削除。"""
    if not models_dir.is_dir():
        return
    for entry in sorted(models_dir.iterdir()):
        if not entry.is_dir():
            continue  # 判定できないファイルは残す
        model = classify_irodori_dir(entry.name)
        if model is None:
            print(
                f"[cleanup] 判定できないため残します: {entry.name}",
                flush=True,
            )
            continue
        if keep_model is not None and model == keep_model:
            continue
        _remove(entry, f"irodoriモデル {model}", freed)


def _cleanup_whisper(whisper_dir: Path, keep_size: str | None,
                     freed: list[int]) -> None:
    """keep_size=None なら判定できる whisper キャッシュを全削除。"""
    if not whisper_dir.is_dir():
        return
    for entry in sorted(whisper_dir.iterdir()):
        m = _WHISPER_RE.match(entry.name)
        if not m:
            continue  # 判定できないもの (.locks 等) は残す
        if keep_size is not None and m.group(1) == keep_size:
            continue
        _remove(entry, f"whisperモデル {m.group(1)}", freed)


def _cleanup_sensevoice(sensevoice_dir: Path, freed: list[int]) -> None:
    if not sensevoice_dir.is_dir():
        return
    for name in _SENSEVOICE_FILES:
        p = sensevoice_dir / name
        if p.is_file():
            _remove(p, "SenseVoiceモデル", freed)
    try:
        sensevoice_dir.rmdir()  # 空になったときだけ消える
    except OSError:
        pass


def _cleanup_haas(haas_dir: Path, keep_onnx: bool,
                  freed: list[int]) -> None:
    if not haas_dir.is_dir():
        return
    # 旧GGUFは現行エンジンでは使わないため常に削除
    for name in _HAAS_GGUF_FILES:
        p = haas_dir / name
        if p.is_file():
            _remove(p, "Haas旧GGUFモデル", freed)
    if not keep_onnx:
        for rel in _HAAS_ONNX_FILES:
            p = haas_dir / rel
            if p.is_file():
                _remove(p, "Haasモデル", freed)
        try:
            (haas_dir / "int8").rmdir()
        except OSError:
            pass
    for p in haas_dir.rglob(".download-*"):
        if p.is_file():
            _remove(p, "Haasモデル (未完了ダウンロード)", freed)
    try:
        haas_dir.rmdir()
    except OSError:
        pass


def cleanup_unused_models(
    *,
    stt_engine: str,
    whisper_model: str,
    whisper_dir: str | Path,
    sensevoice_dir: str | Path,
    tts_engine: str,
    irodori_model: str,
    irodori_home: str | Path,
    haas_dir: str | Path = "/data/haas-model",
    haas_quant: str = "q8_0",
) -> int:
    """使っていないモデルキャッシュを削除し、解放したバイト数を返す。

    例外は投げない (失敗は警告ログのみ)。
    """
    freed = [0]
    try:
        if stt_engine == "none":  # hybrid+worker: 宅内STT不使用
            _cleanup_sensevoice(Path(sensevoice_dir), freed)
            _cleanup_whisper(Path(whisper_dir), None, freed)
            _cleanup_haas(Path(haas_dir), False, freed)
        elif stt_engine == "haas":
            _cleanup_sensevoice(Path(sensevoice_dir), freed)
            _cleanup_whisper(Path(whisper_dir), None, freed)
            _cleanup_haas(Path(haas_dir), True, freed)
        elif stt_engine == "whisper":
            _cleanup_sensevoice(Path(sensevoice_dir), freed)
            _cleanup_whisper(Path(whisper_dir), whisper_model, freed)
            _cleanup_haas(Path(haas_dir), False, freed)
        else:  # sensevoice (不明値も stt.py と同じく sensevoice 扱い)
            _cleanup_whisper(Path(whisper_dir), None, freed)
            _cleanup_haas(Path(haas_dir), False, freed)

        models_dir = (
            Path(irodori_home) / ".cache" / "speech.cpp" / "models"
        )
        if tts_engine == "edge":
            _cleanup_irodori(models_dir, None, freed)
        else:  # irodori (不明値も tts.py と同じく irodori 扱い)
            _cleanup_irodori(models_dir, irodori_model, freed)
    except Exception as e:  # noqa: BLE001 - 掃除の失敗で起動を止めない
        print(f"[cleanup] 警告: 自動削除でエラー: {e!r}", flush=True)

    if freed[0] > 0:
        print(
            f"[cleanup] 使っていないモデルを削除し、"
            f"合計 {freed[0] / 1e6:.0f}MB を解放しました",
            flush=True,
        )
    return freed[0]
