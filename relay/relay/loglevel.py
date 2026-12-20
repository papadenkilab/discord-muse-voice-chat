"""ログ量の制御 (quiet / normal / verbose)。

- quiet: 警告・エラーと参加/退出だけ
- normal (既定): 主要イベント (参加・発話送信・transcript送信・
  返答再生・計測サマリ)。ライブラリ (discord.py / voice_recv) の
  INFO は出さない (WS payload の extra keys 警告や RTCP 通知、
  ハンドシェイク行でログが埋まるため)
- verbose: ライブラリ INFO と詳細診断も出す

環境変数 LOG_LEVEL で指定する (アドオン設定 log_level から変換)。
不正値は normal として扱う。エラー・トレースバックは全レベルで出す。
文字起こし内容などの出力可否は従来どおり debug_log_content が
別に制御する (verbose でも内容は出ない)。
"""

from __future__ import annotations

import logging
import os

LEVELS = {"quiet": 0, "normal": 1, "verbose": 2}
DEFAULT_LEVEL = "normal"

_current = LEVELS[DEFAULT_LEVEL]


def parse_log_level(value) -> str:
    """設定値を quiet/normal/verbose に正規化する (不正値は normal)。"""
    name = str(value or "").strip().lower()
    return name if name in LEVELS else DEFAULT_LEVEL


def set_log_level(value) -> str:
    """現在のログレベルを設定し、正規化後の名前を返す。"""
    global _current
    name = parse_log_level(value)
    _current = LEVELS[name]
    return name


def current_log_level() -> str:
    for name, num in LEVELS.items():
        if num == _current:
            return name
    return DEFAULT_LEVEL


def enabled(min_level: str) -> bool:
    return _current >= LEVELS.get(min_level, LEVELS[DEFAULT_LEVEL])


def emit(min_level: str, *args, **kwargs) -> None:
    """min_level 以上の設定のときだけ print する。"""
    if enabled(min_level):
        print(*args, **kwargs)


def library_log_level() -> int:
    """discord.py / voice_recv 等ライブラリロガーのレベル。

    verbose のときだけ INFO を出し、quiet/normal では WARNING 以上
    (切断エラー等は残る)。
    """
    return logging.INFO if enabled("verbose") else logging.WARNING


def configure_library_logging() -> None:
    level = library_log_level()
    for name in ("discord", "discord.ext.voice_recv", "dave-patch"):
        logging.getLogger(name).setLevel(level)


# import 時に環境変数から初期化する (各モジュール共通)
set_log_level(os.environ.get("LOG_LEVEL", DEFAULT_LEVEL))
