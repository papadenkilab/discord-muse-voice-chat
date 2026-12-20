#!/usr/bin/env python3
"""Discordボイス ハイブリッド方式のVM側ワーカー (頭脳担当)。

VMからはDiscord VCへUDP音声送信できないため、耳と口は宅内HAアドオンが担当し、
受け渡しはHA統合「voice_bridge」API経由で行う (Discordへの投稿なし):

- 宅内アドオンが発話wavと参加イベントをHA統合へ登録する
- 常駐コスト削減のため、アイドル時 (VCに誰もいない) はeventsだけを
  ロングポーリング (wait=25) で確認し、STT/TTSエンジンはロードしない。
  joinedイベントでエンジンを並行に遅延ロードしてアクティブ化する。
  アクティブ時はutterancesのロングポーリングを既定5秒
  (utterance_long_poll_wait_seconds) に短縮し、その前後でeventsも
  確認する。単一接続を共有するため並行確認はせず、退出検知の遅れを
  最大25秒から最大約5秒へ減らす代わりに、空振り時のリクエストが
  増えるトレードオフを取る (発話検知自体はwait中でも即時)。
  leftイベント後は engine_hold_seconds (既定1800秒) だけ
  エンジンを保持して再入室時のロードを省き、期限切れで解放して
  アイドルに戻る (保持中も active=false)。状態は
  voice_state.json ({"active": bool, "updated_at": ISO}) に書き出す
  (Muse返答担当の起動/停止判定用)
- アクティブ時は発話wav (宅内側は16kHzモノラル) をダウンロードして
  VM内でSenseVoice文字起こしする
- 返答は既定でClaude連携 (muse_queue/ 経由でファイル受け渡し。
  replies/<id>.part へ文単位で追記されれば完結文から先行合成し、
  待ちが長い場合は相槌を1回先行再生する。
  reply_provider=echo のときは復唱)。返答文をchibi-tts (既定。
  irodori/edgeも選択可) で合成し、
  ffmpegでopus (32kbps) に変換して
  reply API へPOSTし (変換失敗時はwavのまま)、
  宅内アドオンがVCで再生する。参加イベント (joined) には挨拶を返す
- 文字起こし結果はDiscordへ投稿しない。ログは既定でメタ情報のみ
  (話者名・文字起こし・返答文は debug_log_content 有効化時のみ)

接続先は config の bridge_mode で切り替えられる (既定 ha):
- ha: HA統合 voice_bridge。接続先は ha_base_url (環境変数 HA_BASE_URL)、
  認証は HA長期アクセストークン (環境変数 HA_TOKEN 推奨、または
  ha_token / ha_token_file)。Muse環境では任意で dynamic_credentials
  のsurrogate方式も使える (ha_auth_mode=dynamic_credentials、または
  autoでトークン未設定かつモジュールがある場合のみ)。配布物単体では
  dynamic_credentials は不要。
- relay: HAなし中継アプリ (discord-voice-relay) がホストする
  voice_bridge互換APIへ relay_base_url + Bearerトークン
  (環境変数 RELAY_BRIDGE_TOKEN 推奨) で直接接続する。
  HA定型即答 (センサー読み取り) は relay では無効になる。

任意でWebSocket経路 (ws_bridge.py、既定無効) も併用できる:
ws_enabled=true + ws_token 設定時に ws_host:ws_port (既定
127.0.0.1:8766) で待ち受け、joined/left/heard・文字起こし
partial/final・発話音声チャンクをpush受信し、返答文・相槌を
reply_sentence / filler フレームでpush送信する (失敗時は従来の
HTTP投稿へフォールバック)。平文ws://のため私的経路 (loopback /
LAN / Tailscale) 前提の試作。

トークンはログに出さない。リダイレクトは追わない。
Discord Botトークンは不要。Python 3.10〜3.12 前提 (audioop使用。
3.13以降では audioop が削除されているため動かない)。
"""

from __future__ import annotations

import audioop
import base64
import codecs
import concurrent.futures
import hashlib
import ipaddress
import http.client
import random
import socket
import ssl
import datetime
import gc
import re
import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

import stt
import tts
import ws_bridge

# Muse固有の dynamic_credentials は任意依存。無くても HAトークン方式と
# relayモードで単体動作する。ある場合だけ surrogate 認証に使える。
dynamic_credential_entry = None
ensure_allowed_url = None
try:
    _dyn_dir = os.environ.get(
        "DYNAMIC_CREDENTIALS_PATH",
        "/opt/muse/skills/custom-connector-setup/bin")
    if Path(_dyn_dir).is_dir() and _dyn_dir not in sys.path:
        sys.path.insert(0, _dyn_dir)
    from dynamic_credentials import (  # noqa: E402
        dynamic_credential_entry as _dyn_entry,
        ensure_allowed_url as _dyn_allowed,
    )
    dynamic_credential_entry = _dyn_entry
    ensure_allowed_url = _dyn_allowed
except Exception:  # noqa: BLE001 - 任意依存。無ければトークン方式のみ
    dynamic_credential_entry = None
    ensure_allowed_url = None

BASE_DIR = Path(__file__).resolve().parent
# 接続先・認証は config/env で指定する (特定環境の既定値は持たない)
HA_BASE_URL = ""
HA_PROVIDER = "custom.home-assistant"
HA_HOST = ""
MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REPLY_AUDIO_BYTES = 16 * 1024 * 1024
# config / トークンファイルの読み取り上限。誤って巨大ファイルや
# デバイスファイルを指してもメモリを食い潰さない
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TOKEN_FILE_BYTES = 64 * 1024
MAX_REPLY_TEXT_CHARS = 4000
MAX_QUEUE_REPLY_BYTES = 256 * 1024
# ロングポーリングのwait秒。アイドル時のevents確認に使う
LONG_POLL_WAIT_SECONDS = 25
# アクティブ時のutterances確認wait既定秒。長くすると退出 (left) 検知が
# その分遅れ、短くすると空振りリクエストが増える
DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS = 5.0
# 一覧API 1回分で保持・処理する上限 (大量バックログで固まらないため。
# 処理上限を超えた分はカーソルを進めず次回ポーリングで続きを取る)
MAX_LIST_ITEMS = 5000
MAX_ITEMS_PER_POLL = 50
MAX_TRANSCRIPT_CHARS = 4000
MAX_UTTERANCE_SECONDS = 180.0
MAX_HISTORY_READ_BYTES = 512 * 1024
# Museキューの定期掃除: タイムアウト後に遅れて書かれた返答ファイル等が
# 蓄積しないよう、古いものを定期的に消す。返答待ち上限 (最大600秒) より
# 十分長く取り、処理中のファイルを消さない
MUSE_QUEUE_STALE_SECONDS = 3600.0
MUSE_QUEUE_CLEANUP_INTERVAL_SECONDS = 600.0
GREETING = "聞こえています。話しかけてください。"
TIMEOUT_REPLY = "すみません、少し考え込んでしまいました。もう一度お願いします。"
MUSE_QUEUE_DIR = BASE_DIR / "muse_queue"
STATE_PATH = BASE_DIR / "voice_state.json"
HISTORY_PATH = BASE_DIR / "history.jsonl"
HISTORY_MAX_TURNS = 20
# 文字起こし誤認識の辞書補正 (既定は最小限。文脈依存の置換は入れない)
DEFAULT_CORRECTIONS = {"天キ": "天気"}
FILLER_DIR = BASE_DIR / "fillers"
# 挨拶・相槌キャッシュ (fillers/) の上限。名前入り挨拶は話者ごとに
# ファイルが増え、設定変更でも旧キーのファイルが残るため、
# 古いものから掃除して肥大を防ぐ
MAX_FILLER_CACHE_FILES = 64
MAX_FILLER_CACHE_BYTES = 32 * 1024 * 1024
# Muse返答待ちが長いときに先行再生する相槌 (事前合成してキャッシュ)
FILLER_TEXTS = ["うん。", "なるほど。", "そうだね。"]
# HA読み取り系の即答に使うセンサー (汎用の例)。
# 実環境のエンティティIDは config.json の ha_entities で指定すること
DEFAULT_HA_ENTITIES = {
    "battery_soc": "sensor.example_battery_soc",  # バッテリー残量 %
    "generation_power": "sensor.example_generation_power",  # 直近発電量 W
    "consumption_power": "sensor.example_consumption_power",  # 消費電力 W
    # スマートメーター瞬時電力 W (正=買電、負=売電)
    "grid_power": "sensor.example_grid_power",
    "living_room_temperature":
        "sensor.example_living_room_temperature",  # リビング温度計 °C
    "bedroom_temperature":
        "sensor.example_bedroom_temperature",  # 寝室温度計 °C
    "weather": "weather.example_home",  # 自宅の天気 (現在)
}


def log(msg: str) -> None:
    # 話者名・文字起こし等の外部入力に改行・制御文字が含まれても
    # ログ行を偽装できないよう1行に潰す
    clean = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", str(msg))
    print(f"[hybrid] {clean}", flush=True)


# 話者名・ユーザーID・文字起こし・返答文をログに出すか。
# 既定は出さない (メタ情報のみ)。Config が debug_log_content
# (環境変数 DEBUG_LOG_CONTENT) で明示有効化したときだけ True になる
DEBUG_LOG_CONTENT = False


def content_log(msg: str) -> None:
    """会話内容を含むログ。debug_log_content 有効化時のみ出す。"""
    if DEBUG_LOG_CONTENT:
        log(f"(debug) {msg}")


def move_file_into_place(src: Path, dst: Path) -> None:
    """srcをdstへ移す。デバイス跨ぎ (/tmp=tmpfs → workspace等) でも失敗しない。

    dstと同一ディレクトリに一時ファイルを作ってコピーし、そこから
    renameする (同一デバイス内なので原子的)。成功したらsrcを消す。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=dst.parent, prefix=dst.name + ".",
                                suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out)
        tmp.replace(dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    src.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------

def _read_text_capped(path: Path, limit: int) -> str:
    """上限付きでテキストファイルを読む。超過時は ValueError。"""
    with path.open("rb") as fh:
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"ファイルが上限 {limit} bytes を超えています")
    return raw.decode("utf-8")


def load_config_file() -> dict:
    path = BASE_DIR / "config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(_read_text_capped(path, MAX_CONFIG_BYTES))
    except (OSError, ValueError) as e:
        log(f"config.json を読めません: {e}")
        return {}
    if not isinstance(data, dict):
        return {}
    if any(str(data.get(key) or "").strip()
           for key in ("ha_token", "relay_token", "ws_token")):
        try:
            if path.stat().st_mode & 0o077:
                log("警告: config.json にトークンが含まれていますが、"
                    "所有者以外も読める権限です。chmod 600 を推奨します")
        except OSError:
            pass
    return data


def _parse_bool(raw, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    return str(raw).strip().lower() not in ("false", "0", "no", "off", "")


def _clamped_float(raw, default: float, lo: float, hi: float,
                   name: str) -> float:
    """有限性・範囲を検証して clamp する。不正値 (nan/inf含む) は既定。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        log(f"{name}={raw!r} は数値でないため既定 {default} を使います")
        return default
    if not math.isfinite(value):
        log(f"{name}={raw!r} は有限でないため既定 {default} を使います")
        return default
    clamped = min(hi, max(lo, value))
    if clamped != value:
        log(f"{name}={value} は範囲外のため {clamped} に制限します")
    return clamped


def _clamped_int(raw, default: int, lo: int, hi: int, name: str) -> int:
    try:
        value = int(float(raw)) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError, OverflowError):
        log(f"{name}={raw!r} は整数でないため既定 {default} を使います")
        return default
    clamped = min(hi, max(lo, value))
    if clamped != value:
        log(f"{name}={value} は範囲外のため {clamped} に制限します")
    return clamped


def _read_token_file(path_value: str, name: str) -> str:
    if not path_value:
        return ""
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        if path.is_file() and path.stat().st_mode & 0o077:
            log(f"警告: {name} ({path}) が所有者以外も読める権限です。"
                "chmod 600 を推奨します")
        return _read_text_capped(
            path, MAX_TOKEN_FILE_BYTES).strip()
    except (OSError, ValueError) as e:
        log(f"{name} を読めません ({path}): {e!r}")
        return ""


def validate_bridge_url(url: str, name: str) -> str:
    """http/https + ホスト必須。userinfo/query/fragment は拒否する。"""
    value = str(url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError(
            f"{name} が不正です: {url!r} "
            "(例: https://ha.example.com / http://192.168.0.10:8123)")
    try:
        _ = parsed.port
    except ValueError as e:
        raise ValueError(f"{name} のポートが不正です: {url!r}") from e
    return value


def warn_if_plain_http(url: str, name: str) -> None:
    """平文HTTPで公開アドレスへトークンを送る場合は警告する (拒否はしない。

    既存の到達経路を壊さないため。LAN/Tailscale等の私的経路を推奨)。
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or not parsed.hostname:
        return
    host = parsed.hostname
    try:
        ip = ipaddress.ip_address(host)
        private = (ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        private = host in ("localhost",) or host.endswith(
            (".local", ".lan", ".home", ".internal"))
    if not private:
        log(f"警告: {name} が平文HTTPで公開アドレス宛てです。"
            "トークンと音声が平文で流れます。https化か"
            "LAN/Tailscale等の私的経路を推奨します")


_PLACEHOLDER_TOKENS = (
    "change-me", "changeme", "placeholder", "your-token", "your_token",
    "example-token", "example_token", "replace-me", "xxxxxxxx",
)


def validate_relay_token(token: str) -> str:
    """relayトークンの強度検証。16文字以上・ASCII印字可能・プレースホルダ不可。"""
    value = str(token or "").strip()
    if not value:
        raise ValueError(
            "relay用Bearerトークンが未設定です "
            "(環境変数 RELAY_BRIDGE_TOKEN か config.json の relay_token / "
            "relay_token_file。中継側 config.json の bridge_token と同じ値)")
    if len(value) < 16:
        raise ValueError(
            "relay用Bearerトークンが短すぎます (16文字以上。"
            "中継側 bridge_token と同じ強いランダム値にしてください)")
    if any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ValueError(
            "relay用Bearerトークンに空白・非ASCII文字は使えません")
    if value.lower().startswith(_PLACEHOLDER_TOKENS):
        raise ValueError(
            "relay用Bearerトークンがプレースホルダのままです。"
            "強いランダム値に置き換えてください")
    return value


class Config:
    def __init__(self) -> None:
        f = load_config_file()

        def pick(env_name: str, key: str, default: str = "") -> str:
            env_value = os.environ.get(env_name, "").strip()
            if env_value:
                return env_value
            # 0 や False も設定値として尊重する (engine_hold_seconds=0 等)
            if key in f and f[key] is not None \
                    and str(f[key]).strip() != "":
                return str(f[key]).strip()
            return default

        def pick_bool(env_name: str, key: str, default: bool) -> bool:
            raw = os.environ.get(env_name)
            if raw is None:
                raw = f.get(key, default)
            return _parse_bool(raw, default)

        # HA接続先・認証 (config/env。特定環境の既定値は持たない)
        self.ha_base_url = pick("HA_BASE_URL", "ha_base_url", HA_BASE_URL)
        self.ha_token = (
            os.environ.get("HA_TOKEN", "").strip()
            or os.environ.get("HOME_ASSISTANT_TOKEN", "").strip()
            or str(f.get("ha_token") or "").strip()
            or _read_token_file(
                pick("HA_TOKEN_FILE", "ha_token_file"), "ha_token_file"))
        # auto: トークンがあればトークン、無ければ dynamic_credentials
        # (Muse環境のみ) / token: トークン必須 /
        # dynamic_credentials: Muse surrogate必須
        self.ha_auth_mode = pick(
            "HA_AUTH_MODE", "ha_auth_mode", "auto").lower()
        if self.ha_auth_mode in ("dynamic", "muse", "surrogate"):
            self.ha_auth_mode = "dynamic_credentials"
        if self.ha_auth_mode not in ("auto", "token", "dynamic_credentials"):
            log(f"ha_auth_mode={self.ha_auth_mode!r} は不正なため "
                "auto として扱います")
            self.ha_auth_mode = "auto"
        self.ha_credential_provider = pick(
            "HA_CREDENTIAL_PROVIDER", "ha_credential_provider",
            HA_PROVIDER)[:200]
        self.ha_allowed_host = pick(
            "HA_ALLOWED_HOST", "ha_allowed_host")[:255]
        # 受け渡し先: ha (既定) / relay (HAなし中継アプリ)
        self.bridge_mode = pick(
            "BRIDGE_MODE", "bridge_mode", "ha").lower()
        if self.bridge_mode not in ("ha", "relay"):
            log(f"bridge_mode={self.bridge_mode!r} は不正なため "
                "ha として扱います")
            self.bridge_mode = "ha"
        self.relay_base_url = pick(
            "RELAY_BASE_URL", "relay_base_url", "http://127.0.0.1:8765")
        self.relay_token = (
            os.environ.get("RELAY_BRIDGE_TOKEN", "").strip()
            or os.environ.get("RELAY_TOKEN", "").strip()
            or str(f.get("relay_token") or "").strip()
            or _read_token_file(
                pick("RELAY_TOKEN_FILE", "relay_token_file"),
                "relay_token_file"))
        # WebSocket経路 (ws_bridge.py、試作)。既定無効。有効化時は
        # ws_token (env WS_TOKEN 推奨、または ws_token / ws_token_file)
        # が必須で、無い場合はWSサーバーを起動しない (HTTP経路は継続)。
        # 平文ws://のため既定はloopbackのみ
        self.ws_enabled = pick_bool("WS_ENABLED", "ws_enabled", False)
        self.ws_host = pick("WS_HOST", "ws_host", "127.0.0.1")[:255]
        self.ws_port = _clamped_int(
            pick("WS_PORT", "ws_port", "8766"),
            8766, 1, 65535, "ws_port")
        self.ws_token = (
            os.environ.get("WS_TOKEN", "").strip()
            or str(f.get("ws_token") or "").strip()
            or _read_token_file(
                pick("WS_TOKEN_FILE", "ws_token_file"), "ws_token_file"))
        # 発話者許可リスト。空なら全員許可 (従来動作)。設定時は表示名か
        # ユーザーIDが一致する発話だけ処理する。他Botの発話は既定で除外。
        # ID方式 (allowed_user_ids) が推奨: 表示名は同名・改名で判定が
        # 崩れる。env (ALLOWED_SPEAKERS) と config の allowed_speakers /
        # allowed_user_ids は上書きでなくマージする (以前は env があると
        # config のIDが無視され、文字列形式だと片方が捨てられていた)。
        # 各値は文字列 (カンマ区切り) でもリストでもよい
        def _allowed_values(raw, label):
            if raw is None:
                return []
            if isinstance(raw, str):
                return raw.split(",")
            if isinstance(raw, (list, tuple)):
                return list(raw)
            if isinstance(raw, (int, float)):
                return [raw]
            log(f"{label} は不正なため無視します")
            return []

        merged: list[str] = []
        for raw, label in (
                (os.environ.get("ALLOWED_SPEAKERS"), "ALLOWED_SPEAKERS"),
                (f.get("allowed_speakers"), "allowed_speakers"),
                (f.get("allowed_user_ids"), "allowed_user_ids")):
            for value in _allowed_values(raw, label):
                text = str(value).strip()[:100]
                if text and text not in merged:
                    merged.append(text)
        self.allowed_speakers = merged[:100]
        self.allow_bots = pick_bool("ALLOW_BOTS", "allow_bots", False)
        # 話者名・文字起こし・返答文のログ出力。既定はメタ情報のみで、
        # デバッグで全文が要るときだけ明示的に有効化する
        self.debug_log_content = pick_bool(
            "DEBUG_LOG_CONTENT", "debug_log_content", False)
        global DEBUG_LOG_CONTENT
        DEBUG_LOG_CONTENT = self.debug_log_content
        self.tts_engine = pick("TTS_ENGINE", "tts_engine", "chibi").lower()
        if self.tts_engine not in ("chibi", "irodori", "edge"):
            log(f"tts_engine={self.tts_engine!r} は不正なため "
                "chibi として扱います")
            self.tts_engine = "chibi"
        self.tts_voice = pick("TTS_VOICE", "tts_voice", "ja-JP-NanamiNeural")[:100]
        self.chibi_voice = pick(
            "CHIBI_VOICE", "chibi_voice", "mio").lower()
        if self.chibi_voice not in ("yamato", "mio"):
            log(f"chibi_voice={self.chibi_voice!r} は不正なため "
                "mio として扱います")
            self.chibi_voice = "mio"
        self.chibi_model_dir = pick(
            "CHIBI_MODEL_DIR", "chibi_model_dir",
            str(BASE_DIR / "models" / "chibi"))
        self.irodori_model = pick(
            "IRODORI_MODEL", "irodori_model", "irodori-tts-v5-mf")[:200]
        self.irodori_voice_file = pick(
            "IRODORI_VOICE_FILE", "irodori_voice_file")
        self.irodori_threads = _clamped_int(
            pick("IRODORI_THREADS", "irodori_threads", "0"),
            0, 0, 64, "irodori_threads")
        self.irodori_precision = pick(
            "IRODORI_PRECISION", "irodori_precision", "int8").lower()
        if self.irodori_precision not in ("f32", "int8", "bf16"):
            log(f"irodori_precision={self.irodori_precision!r} は"
                "不正なため f32 として扱います")
            self.irodori_precision = "f32"
        self.poll_interval = _clamped_float(
            pick("HYBRID_POLL_INTERVAL",
                 "hybrid_poll_interval_seconds", "0.5"),
            0.5, 0.5, 60.0, "hybrid_poll_interval_seconds")
        self.idle_poll_interval = _clamped_float(
            pick("HYBRID_IDLE_POLL_INTERVAL",
                 "hybrid_idle_poll_interval_seconds", "5"),
            5.0, 1.0, 300.0, "hybrid_idle_poll_interval_seconds")
        # アクティブ時の発話ロングポーリングwait。退出検知の最大遅れに
        # 直結するため既定5秒 (25秒だと退出検知が最大25秒遅れる)
        self.utterance_long_poll_wait_seconds = _clamped_float(
            pick("UTTERANCE_LONG_POLL_WAIT_SECONDS",
                 "utterance_long_poll_wait_seconds",
                 str(DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS)),
            DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS,
            1.0, float(LONG_POLL_WAIT_SECONDS),
            "utterance_long_poll_wait_seconds")
        self.engine_hold_seconds = _clamped_float(
            pick("ENGINE_HOLD_SECONDS", "engine_hold_seconds", "1800"),
            1800.0, 0.0, 86400.0, "engine_hold_seconds")
        self.startup_joined_max_age_seconds = _clamped_float(
            pick("STARTUP_JOINED_MAX_AGE_SECONDS",
                 "startup_joined_max_age_seconds", "600"),
            600.0, 0.0, 86400.0, "startup_joined_max_age_seconds")
        # ha: 文字起こしはHAアドオン側 (transcript発話)。ワーカーは
        # STTをロードせず、音声発話が来た場合だけ遅延ロードする
        self.stt_location = pick(
            "STT_LOCATION", "stt_location", "worker").lower()
        if self.stt_location not in ("worker", "ha"):
            log(f"stt_location={self.stt_location!r} は不正なため "
                "worker として扱います")
            self.stt_location = "worker"
        self.stt_engine = pick("STT_ENGINE", "stt_engine", "sensevoice").lower()
        if self.stt_engine not in ("sensevoice", "whisper", "haas"):
            log(f"stt_engine={self.stt_engine!r} は不正なため "
                "sensevoice として扱います")
            self.stt_engine = "sensevoice"
        self.whisper_model = pick("WHISPER_MODEL", "whisper_model", "small")[:100]
        self.whisper_dir = pick(
            "WHISPER_MODEL_DIR", "whisper_model_dir",
            str(BASE_DIR / "models" / "whisper-models"))
        self.sensevoice_dir = pick(
            "SENSEVOICE_MODEL_DIR", "sensevoice_model_dir",
            str(BASE_DIR / "models" / "sensevoice-model"))
        # Haas-ja-v1.5 (speech.cpp、intended対応)。ワーカーCPUが
        # AVX2必須のため、AVXなしHAホストではこちらが本命
        self.haas_dir = pick(
            "HAAS_MODEL_DIR", "haas_model_dir",
            str(BASE_DIR / "models" / "haas-model"))
        self.haas_quant = pick(
            "HAAS_QUANT", "haas_quant", "q4_k").lower()
        if self.haas_quant not in ("q8_0", "q6_k", "q5_k", "q4_k"):
            self.haas_quant = "q4_k"
        self.haas_mode = pick(
            "HAAS_MODE", "haas_mode", "intended").lower()
        if self.haas_mode not in ("intended", "verbatim"):
            self.haas_mode = "intended"
        self.reply_provider = pick(
            "REPLY_PROVIDER", "reply_provider", "muse").lower()
        if self.reply_provider not in ("muse", "echo"):
            log(f"reply_provider={self.reply_provider!r} は不正なため "
                "muse として扱います")
            self.reply_provider = "muse"
        self.muse_reply_timeout = _clamped_float(
            pick("MUSE_REPLY_TIMEOUT", "muse_reply_timeout_seconds", "30"),
            30.0, 1.0, 600.0, "muse_reply_timeout_seconds")
        self.respawn_request_after = _clamped_float(
            pick("RESPAWN_REQUEST_AFTER_SECONDS",
                 "respawn_request_after_seconds", "10"),
            10.0, 0.0, 600.0, "respawn_request_after_seconds")
        self.battery_capacity_kwh = _clamped_float(
            pick("BATTERY_CAPACITY_KWH", "battery_capacity_kwh", "0"),
            0.0, 0.0, 1000.0, "battery_capacity_kwh")
        self.battery_floor_percent = _clamped_float(
            pick("BATTERY_FLOOR_PERCENT", "battery_floor_percent", "15"),
            15.0, 0.0, 90.0, "battery_floor_percent")
        self.filler_enabled = pick_bool(
            "FILLER_ENABLED", "filler_enabled", True)
        self.filler_delay = _clamped_float(
            pick("FILLER_DELAY_SECONDS", "filler_delay_seconds", "1.0"),
            1.0, 0.0, 60.0, "filler_delay_seconds")
        self.reply_format = pick(
            "REPLY_FORMAT", "reply_format", "auto").lower()
        if self.reply_format not in ("auto", "opus", "wav"):
            log(f"reply_format={self.reply_format!r} は不正なため "
                "auto として扱います")
            self.reply_format = "auto"
        # text: 返答文だけ投稿し、宅内側 (HAアドオン chibi) で合成する。
        # ワーカー合成・opus変換・音声投稿を省ける。受け側が未対応
        # (旧統合等) で失敗したら音声投稿へ自動フォールバックする
        self.reply_delivery = pick(
            "REPLY_DELIVERY", "reply_delivery", "text").lower()
        if self.reply_delivery not in ("audio", "text"):
            log(f"reply_delivery={self.reply_delivery!r} は不正なため "
                "text として扱います")
            self.reply_delivery = "text"
        self.volume_normalize_enabled = pick_bool(
            "VOLUME_NORMALIZE_ENABLED", "volume_normalize_enabled", True)
        self.volume_target_rms_dbfs = _clamped_float(
            pick("VOLUME_TARGET_RMS_DBFS", "volume_target_rms_dbfs", "-18"),
            -18.0, -30.0, -6.0, "volume_target_rms_dbfs")
        # 返答文の上限 (暴走した返答で合成・投稿が無制限に続くのを防ぐ)
        self.max_reply_chars = _clamped_int(
            pick("MAX_REPLY_CHARS", "max_reply_chars",
                 str(MAX_REPLY_TEXT_CHARS)),
            MAX_REPLY_TEXT_CHARS, 100, 20000, "max_reply_chars")
        # 処理失敗時の再試行 (合計試行回数と初回バックオフ秒)
        self.max_processing_attempts = _clamped_int(
            pick("MAX_PROCESSING_ATTEMPTS", "max_processing_attempts", "3"),
            3, 1, 10, "max_processing_attempts")
        self.retry_backoff_seconds = _clamped_float(
            pick("RETRY_BACKOFF_SECONDS", "retry_backoff_seconds", "5"),
            5.0, 0.0, 300.0, "retry_backoff_seconds")
        raw_corrections = f.get("corrections", None)
        if raw_corrections is None:
            self.corrections = dict(DEFAULT_CORRECTIONS)
        elif isinstance(raw_corrections, dict):
            self.corrections = {
                str(k)[:100]: str(v)[:100]
                for k, v in list(raw_corrections.items())[:200]
                if str(k) and str(v) and str(k) != str(v)
            }
        else:
            log("corrections は不正なため既定の辞書を使います")
            self.corrections = dict(DEFAULT_CORRECTIONS)
        self.ha_quick_answers_enabled = pick_bool(
            "HA_QUICK_ANSWERS_ENABLED", "ha_quick_answers_enabled", True)
        self.ha_entities = dict(DEFAULT_HA_ENTITIES)
        raw_entities = f.get("ha_entities", None)
        if isinstance(raw_entities, dict):
            for key, value in raw_entities.items():
                if key in self.ha_entities and str(value).strip():
                    self.ha_entities[key] = str(value).strip()[:200]
        elif raw_entities is not None:
            log(f"ha_entities={raw_entities!r} は不正なため既定を使います")
        raw_names = f.get("greeting_names", [])
        if isinstance(raw_names, list):
            self.greeting_names = [str(n).strip()[:30] for n in raw_names
                                   if str(n).strip()][:10]
        else:
            log("greeting_names は不正なため無視します")
            self.greeting_names = []
        if self.bridge_mode == "relay":
            self.ha_quick_answers_enabled = False


# ---------------------------------------------------------------------------
# 返答生成 (echo時の復唱と参加挨拶。muse時は MuseQueue 経由)
# ---------------------------------------------------------------------------

def generate_reply(kind: str, speaker: str, text: str) -> str:
    """固定返答文を生成する (参加挨拶 / echo時の復唱)。

    参加挨拶は話者名があれば名前で呼びかける (複数名は「、」区切りで
    渡される想定。最大3名まで)。
    """
    if kind == "join":
        names = [n.strip() for n in str(speaker or "").split("、")
                 if n.strip()][:3]
        if names:
            return ("、".join(f"{name}さん" for name in names)
                    + "、聞こえています。話しかけてください。")
        return GREETING
    return f"「{text[:100]}」と聞こえました。"


def event_speaker_names(item: dict) -> list[str]:
    """joinedイベントから参加者名を取り出す。

    アドオンは payload={"names": [...]} (または {"name": "..."}) で
    送る。旧アドオン (名前なし) や payload無しでは空リスト。
    """
    payload = item.get("payload") if isinstance(item, dict) else None
    names: list[str] = []
    if isinstance(payload, dict):
        raw = payload.get("names")
        if isinstance(raw, list):
            # 巨大リストで重複除去が重くならないよう先頭だけ見る
            names = [str(n).strip() for n in raw[:50] if str(n).strip()]
        elif payload.get("name"):
            names = [str(payload["name"]).strip()]
    if not names and item.get("name"):
        names = [str(item["name"]).strip()]
    # 重複除去 (順序維持) し、長すぎる名前は切り詰める
    seen: list[str] = []
    for name in names:
        name = name[:30]
        if name and name not in seen:
            seen.append(name)
    return seen


def _truthy_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("true", "1", "yes")


def speaker_identity(item: dict) -> tuple[str, str, bool]:
    """発話アイテムから (表示名, ユーザーID, Botか) を取り出す。

    宅内側の形式差に備え name/speaker/display_name、user_id/speaker_id/
    author_id、bot/is_bot/author_bot と payload 配下の同名キーを見る。
    """
    if not isinstance(item, dict):
        return "", "", False
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    def first(keys):
        for src in (item, payload):
            for key in keys:
                value = src.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
        return ""
    name = first(("name", "speaker", "display_name", "author_name"))[:100]
    user_id = first(("user_id", "speaker_id", "author_id"))[:100]
    is_bot = any(_truthy_flag(src.get(key))
                 for src in (item, payload)
                 for key in ("bot", "is_bot", "author_bot"))
    return name, user_id, is_bot


def speaker_allowed(cfg, item: dict) -> tuple[bool, str]:
    """(許可するか, 理由)。allowed_speakers 空ならBot以外全員許可。"""
    name, user_id, is_bot = speaker_identity(item)
    if is_bot and not getattr(cfg, "allow_bots", False):
        return False, "Botの発話"
    allowed = [str(v).strip() for v in
               (getattr(cfg, "allowed_speakers", None) or []) if str(v).strip()]
    if not allowed:
        return True, ""
    if name and name in allowed:
        return True, ""
    if user_id and user_id in allowed:
        return True, ""
    return False, "許可リスト外の発話者"


def event_speaker_ids(item: dict) -> list[str]:
    payload = item.get("payload") if isinstance(item, dict) else None
    ids: list[str] = []
    if isinstance(payload, dict):
        for key in ("user_ids", "ids", "speaker_ids"):
            raw = payload.get(key)
            if isinstance(raw, list):
                ids += [str(v).strip()[:100] for v in raw[:50]
                        if str(v).strip()]
    _name, user_id, _bot = speaker_identity(item)
    if user_id:
        ids.append(user_id)
    return list(dict.fromkeys(ids))


def item_age_seconds(item: dict, now: float | None = None) -> float | None:
    """一覧アイテム (event/utterance) の経過秒。判定できなければNone。

    統合は created_at (ISO8601) を公開する。ts (epoch秒) があれば
    そちらを優先する。未来時刻 (時計ずれ) は0秒扱い。
    """
    if not isinstance(item, dict):
        return None
    now = time.time() if now is None else now
    ts = item.get("ts")
    if isinstance(ts, (int, float)):
        return max(0.0, now - float(ts))
    created = item.get("created_at")
    if isinstance(created, str) and created:
        try:
            parsed = datetime.datetime.fromisoformat(
                created.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return max(0.0, now - parsed.timestamp())
    return None


def startup_joined_event(events: list, utterances: list,
                         max_age_seconds: float,
                         now: float | None = None) -> dict | None:
    """起動時点で参加中とみなせるjoinedイベントを返す (無ければNone)。

    最後のイベントがjoinedで、その経過が max_age_seconds 以内なら
    参加中。joinedがそれより古くても、joined以降に max_age_seconds
    以内の発話があれば、長い会話の途中で再起動したとみなして
    参加中とする。最後がleft・イベント無し・時刻不明はアイドル。
    """
    if not events:
        return None
    last = events[-1]
    if not isinstance(last, dict) or str(last.get("type") or "") != "joined":
        return None
    age = item_age_seconds(last, now)
    if age is not None and age <= max_age_seconds:
        return last
    if age is None:
        return None
    for utterance in reversed(utterances or []):
        if not isinstance(utterance, dict):
            continue
        if _id_sort_key(utterance.get("id")) <= _id_sort_key(last.get("id")):
            break
        u_age = item_age_seconds(utterance, now)
        if u_age is not None and u_age <= max_age_seconds:
            return last
        break
    return None


# 再再生の依頼とみなす発話 (短い定型のみ。誤爆防止のため保守的に)
_REPLAY_PATTERN = re.compile(
    r"^(すみません|ごめん|ねえ|あの)?[、,]?"
    r"(もう一度|もう一回|もういっかい|もういちど|もう1回)"
    r"(言って|いって|聞かせて)?(ください|お願いします|お願い)?"
    r"[。！？!?]*$"
    r"|^(聞き取れなかった|聞こえなかった|聞き逃した)"
    r"(ので|から)?(もう一度|もう一回)?"
    r"(言って|いって)?(ください|お願いします|お願い)?[。！？!?]*$"
    r"|^(リピート|repeat)(して|お願い)?[。！？!?]*$",
    re.IGNORECASE,
)


def is_replay_request(text: str) -> bool:
    """「もう一度言って」等の再再生依頼かどうか。"""
    t = str(text or "").strip()
    if not t or len(t) > 30:
        return False
    return bool(_REPLAY_PATTERN.match(t))


# 音量正規化のピーク天井 (-1dBFS相当。クリッピング防止)
VOLUME_PEAK_CEILING = 0.89
# ゲインの上下限 (無音に近い音声や極端な音量を増幅しすぎない)
VOLUME_MAX_GAIN = 4.0
VOLUME_MIN_GAIN = 0.1


def normalize_wav_volume(path: Path, target_rms_dbfs: float = -18.0) \
        -> float | None:
    """合成wavの音量を目標RMSに揃えて同じファイルへ書き戻す。

    16bit PCM wavのみ対象 (mp3等はNone)。ピークが天井
    (VOLUME_PEAK_CEILING) を超えないようゲインを制限し、
    クリッピングを防ぐ。無音・極小音量は増幅しない。
    適用したゲイン (変更不要・対象外はNone) を返す。
    """
    if path.suffix.lower() != ".wav":
        return None
    try:
        if path.stat().st_size > MAX_REPLY_AUDIO_BYTES:
            return None  # 巨大wavを全読みしない
    except OSError:
        return None
    try:
        with wave.open(str(path), "rb") as w:
            params = w.getparams()
            frames = w.readframes(w.getnframes())
    except (OSError, wave.Error, EOFError):
        return None
    if params.sampwidth != 2 or not frames:
        return None
    rms = audioop.rms(frames, 2)
    peak = audioop.max(frames, 2)
    if rms < 100 or peak == 0:
        return None  # 無音に近い音声はノイズまで増幅しない
    target_rms = 32767.0 * (10 ** (target_rms_dbfs / 20.0))
    gain = target_rms / rms
    # ピーク天井で制限 (クリッピング防止)
    gain = min(gain, VOLUME_PEAK_CEILING * 32767.0 / peak)
    gain = min(VOLUME_MAX_GAIN, max(VOLUME_MIN_GAIN, gain))
    if abs(gain - 1.0) < 0.05 \
            and peak <= VOLUME_PEAK_CEILING * 32767:
        return None  # ほぼ目標どおり
    normalized = audioop.mul(frames, 2, gain)
    # 同一ディレクトリの一時ファイル経由で原子的に置き換える
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".",
                                suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setparams(params)
            w.writeframes(normalized)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return gain


def apply_corrections(text: str, corrections: dict) -> str:
    """文字起こしの明らかな誤認識だけを辞書で置換する。

    長いキーを優先し、置換結果は再置換しない (1パス置換)。
    文脈依存の補正は辞書に入れない (返答担当の推測に任せる)。
    """
    keys = [k for k in sorted(corrections, key=len, reverse=True) if k]
    if not keys:
        return text
    pattern = re.compile("|".join(re.escape(k) for k in keys))
    return pattern.sub(lambda m: corrections[m.group(0)], text)


# 操作系の発話は即答対象外 (読み取りのみ。誤操作防止)
_OPERATION_WORDS = ("つけて", "消して", "止めて", "開始", "オンに",
                    "オフに", "上げて", "下げて", "設定して")


def _format_number(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


def quick_answer(text: str, entities: dict, get_state,
                 battery_capacity_kwh: float = 0.0,
                 battery_floor_percent: float = 15.0) -> str | None:
    """定型の読み取り質問にHA状態で即答する。対象外・取得失敗はNone。

    get_state(entity_id) は {"state": ..., "attributes": {...}} か
    Noneを返す想定。パターンは誤爆しないよう保守的にし、操作系の
    発話と長い発話は対象外。マッチしたらログに残す。
    """
    t = text.strip()
    if not t or len(t) > 30:
        return None
    if any(word in t for word in _OPERATION_WORDS):
        return None

    def fetch(key: str) -> float | None:
        entity_id = entities.get(key)
        if not entity_id:
            return None
        try:
            state = get_state(entity_id)
        except Exception as e:  # noqa: BLE001 - 失敗時はClaudeへ
            log(f"HA即答: 状態取得エラー ({entity_id}): {e!r}")
            return None
        if not isinstance(state, dict):
            return None
        try:
            return float(state.get("state"))
        except (TypeError, ValueError):
            return None

    # 蓄電池の持続時間: (残量-下限)% x 容量 / 消費電力
    if re.search(r"(蓄電池|バッテリー|電池).*(いつまで|何時間|持つ|もつ)"
                 r"|(いつまで|何時間).*(蓄電池|バッテリー|電池)", t):
        if not battery_capacity_kwh or battery_capacity_kwh <= 0:
            log("HA即答: 持続時間にマッチしましたが"
                "battery_capacity_kwh未設定のためClaude返答へ回します")
            content_log(f"HA即答: 「{t}」")
            return None
        soc = fetch("battery_soc")
        consumption = fetch("consumption_power")
        if soc is None or consumption is None:
            return None
        usable_wh = max(0.0, soc - battery_floor_percent) / 100.0 \
            * battery_capacity_kwh * 1000.0
        if usable_wh <= 0:
            reply = (f"蓄電池の残量は{_format_number(soc)}パーセントで、"
                     "下限近くまで減っています。")
        elif consumption <= 0:
            reply = "今の消費電力がほぼゼロなので、長く持ちます。"
        else:
            hours = usable_wh / consumption
            if hours >= 1:
                reply = (f"今の消費電力{_format_number(consumption)}ワット"
                         f"なら、蓄電池は約{_format_number(hours)}時間"
                         "持ちます。")
            else:
                reply = (f"今の消費電力{_format_number(consumption)}ワット"
                         f"なら、蓄電池は約{int(round(hours * 60))}分"
                         "持ちます。")
        log(f"HA即答: 持続時間計算 soc={soc} "
            f"consumption={consumption} (返答{len(reply)}文字)")
        content_log(f"HA即答: 「{t}」→「{reply}」")
        return reply

    # (キー, パターン, 返答組み立て)
    rules = [
        ("battery_soc",
         r"(蓄電池|バッテリー|電池).*(残量|何パーセント|何%|どれくらい|いくつ)"
         r"|残量.*(蓄電池|バッテリー|電池)",
         lambda v: f"蓄電池の残量は{_format_number(v)}パーセントです。"),
        ("generation_power",
         r"発電(量|電力)?(は|って|してる|している)?.*(どれくらい|何ワット|いくつ|今|？|\?)|今.*発電|発電してる",
         lambda v: f"今の発電量は{_format_number(v)}ワットです。"),
        ("consumption_power",
         r"消費電力(は|って)?.*(どれくらい|何ワット|いくつ|今|？|\?)|今.*消費電力",
         lambda v: f"今の消費電力は{_format_number(v)}ワットです。"),
        ("grid_power",
         r"(買電|売電).*(どれくらい|何ワット|いくつ|今|してる|している|？|\?)"
         r"|今.*(買電|売電)",
         lambda v: (f"今は{_format_number(v)}ワット買電しています。"
                    if v > 0 else
                    f"今は{_format_number(-v)}ワット売電しています。"
                    if v < 0 else "今は買電も売電もほぼゼロです。")),
        ("bedroom_temperature",
         r"寝室.*(温度|室温|何度)",
         lambda v: f"寝室の温度は{_format_number(v)}度です。"),
        ("living_room_temperature",
         r"(リビング|部屋|室内).*(温度|室温|何度)|室温.*(どれくらい|何度|いくつ|今)",
         lambda v: f"リビングの温度は{_format_number(v)}度です。"),
    ]
    for key, pattern, build in rules:
        if re.search(pattern, t):
            value = fetch(key)
            if value is None:
                log(f"HA即答: {key}にマッチしましたが"
                    "状態を取得できないためClaude返答へ回します")
                content_log(f"HA即答: 「{t}」")
                return None
            reply = build(value)
            log(f"HA即答: {key}={value} (返答{len(reply)}文字)")
            content_log(f"HA即答: 「{t}」→「{reply}」")
            return reply
    return None


# HA weatherエンティティの状態 → 日本語
_WEATHER_JA = {
    "sunny": "晴れ", "clear-night": "晴れ", "partlycloudy": "晴れ時々曇り",
    "cloudy": "曇り", "fog": "霧", "rainy": "雨", "pouring": "大雨",
    "snowy": "雪", "snowy-rainy": "みぞれ", "hail": "雹",
    "lightning": "雷", "lightning-rainy": "雷雨", "windy": "強風",
    "windy-variant": "風が強い天気", "exceptional": "異常な天気",
}
_JST = datetime.timezone(datetime.timedelta(hours=9))
_WEEKDAYS_JA = "月火水木金土日"


def fixed_answer(text: str, entities: dict | None = None, get_state=None,
                 now: datetime.datetime | None = None,
                 last_processing_seconds: float | None = None,
                 get_forecast=None) -> str | None:
    """定型発話にワーカー側で即答する (Muse待ちなし)。対象外はNone。

    時刻・曜日、挨拶、「聞こえてる？」等と、HA weatherエンティティが
    読める場合の現在の天気・明日の天気 (予報取得可能な場合)。
    パターンは誤爆しないよう保守的にし、操作系と長い発話は対象外。
    """
    t = text.strip()
    if not t or len(t) > 30:
        return None
    if any(word in t for word in _OPERATION_WORDS):
        return None
    now = now or datetime.datetime.now(_JST)
    reply = None
    if re.fullmatch(r"(今|現在)?(の)?(時刻|時間)?(は)?何時(ですか|だ|？|\?)?",
                    t) or re.fullmatch(r"(今|現在)の時刻(は|を)?(教えて)?[。？?]*", t):
        reply = f"今は{now.hour}時{now.minute}分です。"
    elif re.fullmatch(r"(明日|あした)(は)?何曜日(ですか|？|\?)?", t):
        tomorrow = now + datetime.timedelta(days=1)
        reply = (f"明日は{tomorrow.month}月{tomorrow.day}日、"
                 f"{_WEEKDAYS_JA[tomorrow.weekday()]}曜日です。")
    elif re.fullmatch(r"今日(は)?(何日|何曜日|何月何日)(ですか|？|\?)?", t) \
            or re.fullmatch(r"(今日の)?日付(は|を)?(教えて)?[。？?]*", t):
        reply = (f"今日は{now.month}月{now.day}日、"
                 f"{_WEEKDAYS_JA[now.weekday()]}曜日です。")
    elif re.fullmatch(r"(もしもし|聞こえて(る|ます|います)?(か)?|"
                      r"声(は)?聞こえ(る|ます)(か)?)[。！？!?]*", t):
        reply = "はい、聞こえていますよ。"
    elif re.fullmatch(r"おはよう(ございます)?[。！!]*", t):
        reply = "おはようございます。"
    elif re.fullmatch(r"こんにちは[。！!]*", t):
        reply = "こんにちは。"
    elif re.fullmatch(r"こんばんは[。！!]*", t):
        reply = "こんばんは。"
    elif re.fullmatch(r"ただいま[。！!]*", t):
        reply = "おかえりなさい。"
    elif re.fullmatch(r"おやすみ(なさい)?[。！!]*", t):
        reply = "おやすみなさい。"
    elif re.fullmatch(r"ありがとう(ございます)?[。！!]*", t):
        reply = "どういたしまして。"
    elif last_processing_seconds is not None and re.fullmatch(
            r"(今の|直近の|さっきの)?(返答|応答|処理)?(は|に)?"
            r"(何秒|どれくらい)(かかった|かかりました|かかる)?"
            r"(ですか|？|\?)?", t):
        reply = (f"直近の返答は約"
                 f"{_format_number(last_processing_seconds)}秒でした。")
    elif get_forecast is not None and entities and re.fullmatch(
            r"(明日|あした)の天気(は|って)?(どう|教えて)?[。？?]*", t):
        entity_id = entities.get("weather")
        forecast = None
        if entity_id:
            try:
                forecast = get_forecast(entity_id)
            except Exception as e:  # noqa: BLE001 - 失敗時はClaudeへ
                log(f"定型即答: 予報取得エラー ({entity_id}): {e!r}")
        # forecastは日次リスト想定。明日 (JST) の日付に合うものを探す
        tomorrow = (now + datetime.timedelta(days=1)).date()
        entry = None
        for item in forecast or []:
            if not isinstance(item, dict):
                continue
            raw = str(item.get("datetime") or "")
            try:
                when = datetime.datetime.fromisoformat(
                    raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if when.astimezone(_JST).date() == tomorrow:
                entry = item
                break
        if entry is not None:
            condition = _WEATHER_JA.get(str(entry.get("condition") or ""))
            if condition:
                reply = f"明日の天気は{condition}です。"
                try:
                    high = _format_number(float(entry["temperature"]))
                    low = _format_number(float(entry["templow"]))
                    reply = (f"明日の天気は{condition}で、最高{high}度、"
                             f"最低{low}度です。")
                except (KeyError, TypeError, ValueError):
                    pass
    elif get_state is not None and entities and \
            not re.search(r"明日|あした|明後日|週間|予報", t) and \
            re.fullmatch(r"(今日の|今の|現在の)?天気(は|って)?"
                         r"(どう|どれくらい|何|教えて)?[。？?]*", t):
        entity_id = entities.get("weather")
        state = None
        if entity_id:
            try:
                state = get_state(entity_id)
            except Exception as e:  # noqa: BLE001 - 失敗時はClaudeへ
                log(f"定型即答: 天気取得エラー ({entity_id}): {e!r}")
        if isinstance(state, dict):
            condition = _WEATHER_JA.get(str(state.get("state") or ""))
            if condition:
                reply = f"今の天気は{condition}です。"
                temp = (state.get("attributes") or {}).get("temperature")
                try:
                    reply = (f"今の天気は{condition}で、気温は"
                             f"{_format_number(float(temp))}度です。")
                except (TypeError, ValueError):
                    pass
    if reply is not None:
        log(f"定型即答: マッチしました (返答{len(reply)}文字)")
        content_log(f"定型即答: 「{t}」→「{reply}」")
    return reply


def append_history(path: Path, speaker: str, text: str, reply: str,
                   text_raw: str | None = None,
                   max_turns: int = HISTORY_MAX_TURNS,
                   utterance_id=None) -> None:
    """会話1往復をhistory.jsonlへ追記し、直近max_turns往復に切り詰める。

    1行1往復: {"ts","speaker","text","reply"} (補正があった場合は
    "text_raw" に補正前の文字起こしも入る)。返答担当が起動時に読んで
    文脈を引き継ぐためのもの。記録失敗で会話を止めない (ログのみ)。
    """
    record = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "speaker": str(speaker)[:100],
        "text": str(text)[:MAX_TRANSCRIPT_CHARS],
        "reply": str(reply)[:20000],
    }
    if text_raw is not None and text_raw != text:
        record["text_raw"] = str(text_raw)[:MAX_TRANSCRIPT_CHARS]
    if utterance_id is not None:
        record["utterance_id"] = utterance_id
    try:
        lines = []
        if path.is_file():
            # 外部要因で肥大化していても末尾だけ読む (直近分で足りる)
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > MAX_HISTORY_READ_BYTES:
                    fh.seek(size - MAX_HISTORY_READ_BYTES)
                    raw = fh.read()
                    # 途中から読んだ先頭の欠けた行は捨てる
                    raw = raw.split(b"\n", 1)[-1] if b"\n" in raw else b""
                else:
                    raw = fh.read()
            lines = [line for line in
                     raw.decode("utf-8", "replace").splitlines()
                     if line.strip()]
        lines.append(json.dumps(record, ensure_ascii=False))
        lines = lines[-max_turns:]
        # 同一ディレクトリの一時ファイル経由で原子的に置き換える
        fd, name = tempfile.mkstemp(dir=path.parent,
                                    prefix=path.name + ".", suffix=".tmp")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except Exception as e:  # noqa: BLE001 - 記録失敗で会話を止めない
        log(f"会話履歴の記録エラー: {e!r}")


def mark_history_interrupted(path: Path, utterance_id,
                             heard_text: str) -> bool:
    """割り込み時: 履歴の返答を「聞かれた分」に差し替える (duplex試作)。

    utterance_id が一致する直近レコードの reply を heard_text にし、
    interrupted / reply_full を残す。見つからなければ False。
    返答担当が「全部言った」と誤解して文脈がずれるのを防ぐ。
    """
    try:
        if not path.is_file():
            return False
        lines = [line for line in
                 path.read_text(encoding="utf-8", errors="replace")
                 .splitlines() if line.strip()]
        for index in range(len(lines) - 1, -1, -1):
            try:
                record = json.loads(lines[index])
            except ValueError:
                continue
            if str(record.get("utterance_id")) != str(utterance_id):
                continue
            if record.get("reply") != heard_text:
                record["reply_full"] = record.get("reply")
            record["reply"] = str(heard_text)[:20000]
            record["interrupted"] = True
            lines[index] = json.dumps(record, ensure_ascii=False)
            fd, name = tempfile.mkstemp(dir=path.parent,
                                        prefix=path.name + ".",
                                        suffix=".tmp")
            tmp = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                tmp.replace(path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            return True
        return False
    except Exception as e:  # noqa: BLE001 - 記録失敗で会話を止めない
        log(f"聞かれた分の履歴反映エラー: {e!r}")
        return False


def split_sentences(text: str, min_chars: int = 5) -> list[str]:
    """返答文を文単位に分割する (1文ごとに合成・投稿して再生開始を早める)。

    「。！？」区切りで分け、短すぎる文は前後と結合する。
    """
    text = text.strip()
    if not text:
        return []
    parts = [m.group(0).strip() for m in
             re.finditer(r"[^。！？!?]+[。！？!?]*", text)]
    parts = [part for part in parts if part]
    merged: list[str] = []
    for part in parts:
        if merged and (len(part) < min_chars or len(merged[-1]) < min_chars
                       or part.startswith(("」", "』", ")", "）"))):
            merged[-1] += part
        else:
            merged.append(part)
    return merged or [text]


_SENTENCE_END = "。！？!?"
_CLOSING_BRACKETS = "」』）)】"
_OPEN_BRACKETS = "「『（("
_CLOSE_BRACKETS = "」』）)"


def extract_complete_sentences(text: str) -> tuple[list[str], int]:
    """追記途中のテキストから完結した文だけを取り出す。

    「。！？」で終わる文を順に返し、(文リスト, 消費した文字数) を返す。
    書きかけ文は消費しない。引用内の区切り (「行く。」の直後で文が
    続く可能性がある場合) や括弧が閉じていない文は、続きが来るまで
    保留する。
    """
    sentences: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] not in _SENTENCE_END:
            i += 1
            continue
        end = i + 1
        while end < n and text[end] in _SENTENCE_END:
            end += 1
        # 閉じ括弧が続く場合は文末に含める
        bracket_end = end
        while bracket_end < n and text[bracket_end] in _CLOSING_BRACKETS:
            bracket_end += 1
        if bracket_end > end and bracket_end >= n:
            # 「…。」で終わっていて続きが未着: 文が続く可能性があるため保留
            break
        if bracket_end > end and bracket_end < n \
                and text[bracket_end] in "とにはがをのもへで、":
            # 「…。」と言いました のように引用の後で文が続く
            i = bracket_end
            continue
        end = bracket_end
        sentence = text[start:end]
        opens = sum(sentence.count(c) for c in _OPEN_BRACKETS)
        closes = sum(sentence.count(c) for c in _CLOSE_BRACKETS)
        if opens > closes:
            # 括弧・引用が閉じていない書きかけ
            break
        stripped = sentence.strip()
        if stripped:
            sentences.append(stripped)
        start = end
        i = end
    return sentences, start


class MuseQueue:
    """Muse本体とのファイル受け渡しキュー。

    発話ごとに requests/<utterance_id>.json を書く。返答担当は
    replies/<utterance_id>.part へ文単位で追記し、完了したら全文を
    一時ファイルへ書いて replies/<utterance_id>.txt へ原子的renameする
    (.part の rename でも可。.txt への直接書き込みは書きかけを完成と
    誤認するため不可。ワーカー側でもサイズ・mtimeの安定を確認する)。
    ファイル名の stem は request ファイル名と揃えること (記号を含むIDは
    安全化+ハッシュ付きになるため、id フィールドではなく stem を使う)。
    返答担当は起床直後に replies/<utterance_id>.seen (空ファイル) を
    作る。ワーカーは「起床まで」と「生成〜書き込み」を分けてログする。
    ワーカーは .part の完結した文を増えるたびに on_sentence へ渡し、
    .txt 完成時に残りを処理する。旧方式 (.txt のみ) でも動く。
    処理済みファイルは削除する。
    """

    def __init__(self, base_dir: Path = MUSE_QUEUE_DIR) -> None:
        self.base_dir = base_dir
        self.requests_dir = base_dir / "requests"
        self.replies_dir = base_dir / "replies"
        # 滞留検知時に書く再spawn要求 (hookが拾って担当を起動する)
        self.respawn_request_path = base_dir / "respawn_request.json"

    @staticmethod
    def _safe_id(utterance_id) -> str:
        raw = str(utterance_id)
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", raw)[:100] or "reply"
        if safe != raw:
            # 記号→_ 置換だけだと "a/b" と "a_b" が衝突する
            digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
            safe = f"{safe}-{digest}"
        return safe

    def cleanup_old(self,
                    max_age_seconds: float = MUSE_QUEUE_STALE_SECONDS,
                    now: float | None = None) -> int:
        """起動時に古いキューだけを掃除する。削除件数を返す。

        以前は起動時に全件削除していたが、別ワーカー稼働中や
        返答担当が処理中のファイルを消してしまうため、定期掃除と
        同じく古いもの (既定1時間以上) だけを消す。
        """
        for directory in (self.requests_dir, self.replies_dir):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                log(f"muse_queue掃除エラー ({directory}): {e!r}")
        return self.cleanup_stale(max_age_seconds=max_age_seconds,
                                  now=now)

    def cleanup_stale(self, max_age_seconds: float = MUSE_QUEUE_STALE_SECONDS,
                      now: float | None = None) -> int:
        """古いキューファイルだけを消す (定期掃除用)。削除件数を返す。

        タイムアウト後に返答担当が遅れて書いた .txt/.part/.seen や、
        処理されなかった request・claim が無制限に溜まらないようにする。
        max_age_seconds より新しいもの (処理中の可能性) は触らない。
        """
        now = time.time() if now is None else now
        removed = 0
        for directory, pattern in ((self.requests_dir, "*.json"),
                                   (self.replies_dir, "*.txt"),
                                   (self.replies_dir, "*.part"),
                                   (self.replies_dir, "*.seen"),
                                   (self.replies_dir, "*.tmp"),
                                   (self.requests_dir, "*.tmp")):
            try:
                paths = list(directory.glob(pattern))
            except OSError:
                continue
            for path in paths:
                try:
                    if now - path.stat().st_mtime < max_age_seconds:
                        continue
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        try:
            for path in self.requests_dir.glob("*.claim"):
                try:
                    if now - path.stat().st_mtime < max_age_seconds:
                        continue
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        # 古い再spawn要求も残さない (新しいものは hook が拾う途中かも
        # しれないので触らない)
        try:
            if self.respawn_request_path.is_file() and \
                    now - self.respawn_request_path.stat().st_mtime \
                    >= max_age_seconds:
                self.respawn_request_path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
        if removed:
            log(f"muse_queue定期掃除: 古いファイル {removed}件を削除しました")
        return removed

    def request_reply(self, utterance_id, speaker: str, text: str,
                      timeout: float, on_sentence=None, on_wait=None,
                      respawn_after: float = 10.0,
                      max_chars: int = MAX_REPLY_TEXT_CHARS) \
            -> tuple[str | None, float, int]:
        """requestを書いて返答を待つ。

        .part へ追記された完結文は増えるたびに on_sentence(文) へ渡す
        (合成・投稿は呼び出し側)。on_wait(経過秒, 投稿済み文数) は
        待ちループごとに呼ばれ、相槌の先行再生判定に使う。
        (全文 or None, 待ち秒, on_sentenceへ渡した文数) を返す。
        タイムアウト時は全文None (途中まで渡した文数はそのまま返す)。
        """
        safe = self._safe_id(utterance_id)
        request_path = self.requests_dir / f"{safe}.json"
        reply_path = self.replies_dir / f"{safe}.txt"
        part_path = self.replies_dir / f"{safe}.part"
        seen_path = self.replies_dir / f"{safe}.seen"
        self.requests_dir.mkdir(parents=True, exist_ok=True)
        self.replies_dir.mkdir(parents=True, exist_ok=True)
        # 前回の残骸 (古い返答) を誤採用しないよう、request を書く前に
        # 同じIDの reply/part/seen/claim を消す。この時点で存在する
        # ものは定義上すべて古い (今回のrequestはまだ無い)
        for stale in (reply_path, part_path, seen_path):
            stale.unlink(missing_ok=True)
        shutil.rmtree(
            self.requests_dir / f"{safe}.json.claim", ignore_errors=True)
        payload = {
            "id": utterance_id,
            "speaker": speaker,
            "text": text,
            "created_at": datetime.datetime.now(
                datetime.timezone.utc).isoformat(),
        }
        # 書きかけをClaude側に読まれないよう一時ファイル経由で置く
        tmp_path = self.requests_dir / f"{safe}.{uuid.uuid4().hex}.tmp"
        # 発話内容を含むため所有者だけ読める権限で書く
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False))
        tmp_path.replace(request_path)
        started = time.monotonic()
        reply = None
        # .part のうち完結文として処理済みのテキスト。書き換え検知は
        # 「現在の内容がこれで始まるか」で判定する (サイズ縮小だけで
        # なく、同サイズ・拡大した書き換えも検知できる)
        processed_text = ""
        emitted_sentences: list[str] = []
        part_stat_key = None  # .part の (inode, size, mtime_ns)
        emitted = 0
        seen_at = None  # .seen (無ければ.part/.txt) を最初に観測した時刻
        txt_stable_key = None  # .txt の (size, mtime_ns) 安定確認用
        txt_stable_count = 0
        txt_empty_since = None  # 空.txt を最初に観測した時刻
        respawn_requested = False
        respawn_owner = uuid.uuid4().hex  # 自分の再spawn要求の所有者印
        callback_sec = 0.0  # 合成・投稿・相槌にかかった時間 (待ち時間から除く)

        emitted_chars = 0

        def emit(sentence: str, dedupe: bool = False) -> None:
            nonlocal emitted, callback_sec, emitted_chars
            if dedupe and sentence in emitted_sentences:
                return  # 書き換え後の再読で既出文を重ねない
            if emitted_chars >= max_chars:
                return
            sentence = sentence[:max_chars - emitted_chars]
            emitted_chars += len(sentence)
            emitted += 1
            emitted_sentences.append(sentence)
            if on_sentence is not None:
                t_cb = time.monotonic()
                try:
                    on_sentence(sentence)
                finally:
                    callback_sec += time.monotonic() - t_cb

        try:
            while time.monotonic() - started < timeout:
                if seen_at is None and (seen_path.is_file()
                                        or part_path.is_file()
                                        or reply_path.is_file()):
                    seen_at = time.monotonic()
                # 完成ファイル (.txt) があれば残りを処理して終了
                if reply_path.is_file():
                    # 原子的rename前提だが、直接書き込みでも書きかけを
                    # 完成扱いしないよう size/mtime が2回連続で同じ
                    # ことを確認してから採用する (約50msの遅れ)
                    try:
                        stat = reply_path.stat()
                        key = (stat.st_size, stat.st_mtime_ns)
                    except OSError:
                        key = None
                    if key is not None and key == txt_stable_key:
                        txt_stable_count += 1
                    else:
                        txt_stable_key = key
                        txt_stable_count = 1
                    content = ""
                    content_loaded = False
                    if txt_stable_count >= 2 and key is not None:
                        try:
                            with reply_path.open("rb") as fh:
                                raw = fh.read(MAX_QUEUE_REPLY_BYTES + 1)
                            if len(raw) > MAX_QUEUE_REPLY_BYTES:
                                log("返答ファイルが上限を超えたため"
                                    "切り詰めます")
                                raw = raw[:MAX_QUEUE_REPLY_BYTES]
                            content = raw.decode("utf-8", "replace")
                            content_loaded = True
                        except OSError:
                            content = ""
                    if content.strip():
                        if len(content) > max_chars:
                            log(f"返答文が上限 {max_chars} 文字を超えた"
                                "ため切り詰めます")
                            content = content[:max_chars]
                        reply = content.strip()
                        # .partで処理済みの分を除いた残りを文単位で渡す。
                        # 全文が処理済み接頭辞で始まらない場合 (.partが
                        # 書き換えられた等) は既出文を除いて渡す
                        if content.startswith(processed_text):
                            rest = content[len(processed_text):]
                            for sentence in split_sentences(rest):
                                emit(sentence)
                        else:
                            for sentence in split_sentences(content):
                                emit(sentence, dedupe=True)
                        break
                    if txt_stable_count >= 2 and key is not None \
                            and content_loaded and not content.strip():
                        # 空・空白だけの.txt: 直接書き込みの途中かも
                        # しれないので少しだけ待ち、それでも中身が
                        # 無ければ「空返答」として終了する
                        # (空白だけだと以前はタイムアウトまで待った)
                        if txt_empty_since is None:
                            txt_empty_since = time.monotonic()
                        elif time.monotonic() - txt_empty_since >= 1.0:
                            log("空の返答ファイルのため返答なしで終了します")
                            break
                    else:
                        txt_empty_since = None
                # 追記途中 (.part) の完結文を先行して渡す。
                # 変更があったときだけ全体 (上限256KB) を読み直し、
                # 処理済み接頭辞と照合する。追記でなく書き換えられた
                # 場合 (縮小・同サイズ・拡大いずれも) は既出文を除いて
                # 新しい文だけを渡す。マルチバイト文字の途中で切れた
                # 末尾は増分デコーダが保持し、壊れた文字にしない
                try:
                    pstat = part_path.stat()
                    stat_key = (pstat.st_ino, pstat.st_size,
                                pstat.st_mtime_ns)
                except OSError:
                    stat_key = None
                if stat_key is not None and stat_key != part_stat_key:
                    part_stat_key = stat_key
                    try:
                        with part_path.open("rb") as f:
                            raw = f.read(MAX_QUEUE_REPLY_BYTES + 1)
                    except OSError:
                        raw = b""
                    if len(raw) > MAX_QUEUE_REPLY_BYTES:
                        log("返答 .part が上限を超えたため"
                            "以降を読みません")
                        raw = raw[:MAX_QUEUE_REPLY_BYTES]
                    decoder = codecs.getincrementaldecoder("utf-8")(
                        errors="replace")
                    text = decoder.decode(raw)
                    if text.startswith(processed_text):
                        tail = text[len(processed_text):]
                        sentences, consumed = \
                            extract_complete_sentences(tail)
                        for sentence in sentences:
                            emit(sentence)
                        processed_text += tail[:consumed]
                    elif text:
                        # 書き換え: 完結文のうち既出でないものだけ渡す
                        sentences, consumed = \
                            extract_complete_sentences(text)
                        for sentence in sentences:
                            emit(sentence, dedupe=True)
                        processed_text = text[:consumed]
                # 滞留検知: 起床の痕跡が無いまま一定時間過ぎたら、
                # 担当不在とみなして再spawnを要求する (1回だけ)
                if (not respawn_requested and seen_at is None
                        and respawn_after > 0
                        and time.monotonic() - started >= respawn_after):
                    respawn_requested = True
                    try:
                        self.base_dir.mkdir(parents=True, exist_ok=True)
                        # 他の要求 (新しいもの) を上書きしない。
                        # hook は既存要求で担当を起こすため、それで足りる
                        existing_fresh = False
                        try:
                            existing_fresh = \
                                self.respawn_request_path.is_file() and \
                                time.time() - self.respawn_request_path \
                                .stat().st_mtime < 60
                        except OSError:
                            existing_fresh = False
                        if not existing_fresh:
                            respawn_tmp = self.base_dir / (
                                f".respawn-{uuid.uuid4().hex}.tmp")
                            respawn_tmp.write_text(json.dumps({
                                "utterance_id": utterance_id,
                                "owner": respawn_owner,
                                "requested_at": datetime.datetime.now(
                                    datetime.timezone.utc).isoformat(),
                            }), encoding="utf-8")
                            respawn_tmp.replace(self.respawn_request_path)
                        log(f"キュー滞留検知: {respawn_after:.0f}秒起床が"
                            "無いため担当再spawnを要求しました")
                    except OSError as e:
                        log(f"再spawn要求の書き出しエラー: {e!r}")
                if on_wait is not None:
                    t_cb = time.monotonic()
                    try:
                        on_wait(t_cb - started, emitted)
                    finally:
                        callback_sec += time.monotonic() - t_cb
                time.sleep(0.05)
        finally:
            request_path.unlink(missing_ok=True)
            reply_path.unlink(missing_ok=True)
            part_path.unlink(missing_ok=True)
            seen_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
            shutil.rmtree(
                self.requests_dir / f"{safe}.json.claim",
                ignore_errors=True)
            if respawn_requested:
                # 返答が来た/諦めたら自分の要求だけを取り下げる
                # (他人の要求を消すと再spawnが失われる。所有者印で確認)
                try:
                    payload = json.loads(
                        self.respawn_request_path.read_text(
                            encoding="utf-8"))
                    if payload.get("owner") == respawn_owner:
                        self.respawn_request_path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
        # 待ち時間は合成・投稿・相槌の実行時間を除いた純粋な返答待ち
        wait_sec = max(0.0, time.monotonic() - started - callback_sec)
        if seen_at is not None:
            wake_sec = max(0.0, seen_at - started)
            log(f"Muse待ち内訳: 起床まで {wake_sec:.1f}秒 / "
                f"生成〜書き込み {max(0.0, wait_sec - wake_sec):.1f}秒")
        else:
            log("Muse待ち内訳: 起床未観測 (.seenなし)")
        return reply, wait_sec, emitted


def wav_bytes_to_pcm(data: bytes) -> tuple[bytes, int, int]:
    """wavバイト列 → (16bit PCM, サンプルレート, チャンネル数)。

    レートとチャンネル数は元のまま保持する (16kHzモノラルなら
    48kHzステレオへの往復変換を省いて直接文字起こしできるため)。
    """
    if len(data) > MAX_HTTP_RESPONSE_BYTES:
        raise ValueError(f"wavが上限を超えています ({len(data)} bytes)")
    with wave.open(io.BytesIO(data), "rb") as w:
        channels = w.getnchannels()
        width = w.getsampwidth()
        rate = w.getframerate()
        # 細工wav (極端な低レート等) でリサンプル先が巨大化するのを防ぐ
        if not (8000 <= rate <= 96000) or not (1 <= channels <= 8) \
                or width not in (1, 2, 3, 4):
            raise ValueError(
                f"wav形式が不正です (rate={rate}, channels={channels}, "
                f"width={width})")
        # 低レート・長時間の細工wavでリサンプル先が巨大化するのを防ぐ
        if w.getnframes() > rate * MAX_UTTERANCE_SECONDS:
            raise ValueError(
                f"wavが長すぎます ({w.getnframes() / rate:.0f}秒 > "
                f"{MAX_UTTERANCE_SECONDS:.0f}秒)")
        frames = w.readframes(w.getnframes())
    if width != 2:
        frames = audioop.lin2lin(frames, width, 2)
    return frames, rate, channels


def wav_bytes_to_pcm48k_stereo(data: bytes) -> bytes:
    """wavバイト列 → 48kHzステレオ16bit PCM (stt.transcribe の入力形式)。"""
    frames, rate, channels = wav_bytes_to_pcm(data)
    if channels == 1:
        frames = audioop.tostereo(frames, 2, 1.0, 1.0)
    elif channels > 2:
        # 先頭2chだけ使う
        frames = b"".join(
            frames[i:i + 4] for i in range(0, len(frames) - channels * 2 + 1,
                                           channels * 2)
        )
    if rate != 48000:
        frames, _ = audioop.ratecv(frames, 2, 2, rate, 48000, None)
    return frames


# カーソルIDとして受け付ける数値の最大値 (SQLite INTEGER 上限)。
# 壊れた巨大 latest_id をカーソルに採用すると after=<巨大ID> のまま
# 新着を永久に取りこぼし、巻き戻り検知も効かなくなる
MAX_CURSOR_ID = 2**63 - 1


def _valid_cursor_id(value):
    """カーソルIDを検証・正規化する。不正なら None。

    数値IDは 0..MAX_CURSOR_ID の整数 (先行ゼロ付き文字列・整数値
    float は正規化)。文字列ID (UUID等) は空白・制御文字なしの
    100文字以内だけ許す。bool・dict・list・負数・巨大値・
    非整数 float は捨てる。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= MAX_CURSOR_ID else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() \
                and 0 <= value <= MAX_CURSOR_ID:
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 100:
            return None
        if any(ord(c) < 33 or ord(c) == 127 for c in text):
            return None
        if text.isascii() and text.isdigit():
            # 巨大桁は int 変換前に弾く
            if len(text) > 19:
                return None
            number = int(text)
            return number if number <= MAX_CURSOR_ID else None
        # 数値らしく見えるのに整数でないもの ("-1", "1.5", "1e9") は
        # 文字列IDとして通さず捨てる (順序判定が崩れるため)
        if re.fullmatch(r"[+-]?[0-9][0-9.eE+-]*", text):
            return None
        return text
    return None


def parse_list_response(data, list_keys: tuple[str, ...]):
    """一覧APIの応答を (items, latest_id) に正規化する。

    想定形: [{"id", ...}, ...] または
    {"utterances"|"events"|"items": [...], "latest_id": N}
    (after未指定時は空一覧+最新ID)。latest_id が無ければ items の最大ID。
    壊れた latest_id / item id は検証で捨てる (カーソルが巨大値や
    型違いで固まらないように)。
    """
    items: list = []
    latest = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in list_keys:
            if isinstance(data.get(key), list):
                items = data[key]
                break
        for key in ("latest_id", "last_id", "latest"):
            if data.get(key) is not None:
                latest = _valid_cursor_id(data[key])
                if latest is not None:
                    break
                log(f"一覧応答の {key} が不正なため無視します")
    normalized: list = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = _valid_cursor_id(item.get("id"))
        if item_id is None:
            continue
        normalized.append({**item, "id": item_id})
    items = normalized
    items.sort(key=lambda i: _id_sort_key(i["id"]))
    if len(items) > MAX_LIST_ITEMS:
        # 起動時の「最後のイベント」判定を壊さないよう新しい側を残す
        log(f"一覧が{len(items)}件あるため直近{MAX_LIST_ITEMS}件に"
            "制限します")
        items = items[-MAX_LIST_ITEMS:]
    if items and (latest is None or _id_sort_key(latest)
                  < _id_sort_key(items[-1]["id"])):
        # latest が一覧の最大IDより小さいのは矛盾。大きい方を採る
        latest = items[-1]["id"]
    return items, latest


def _id_sort_key(value):
    normalized = _valid_cursor_id(value)
    if normalized is None:
        return (2, 0, "")
    if isinstance(normalized, int):
        return (0, normalized, "")
    return (1, 0, normalized)


# auto時のopus変換しきい値。実測 (2026-12-20) では当初の想定と逆で、
# 短い返答はopus、長い返答はwavの方が速かった。150KB以下のwavは
# opus変換し、それより大きいものはwavのまま送る (64KBでは大半が
# wavになってしまったため150KBへ)
OPUS_AUTO_THRESHOLD_BYTES = 150 * 1024


def should_convert_to_opus(audio_path: Path, reply_format: str) -> bool:
    """返答音声をopus変換すべきか判定する。

    wav以外 (mp3等、既に圧縮済み) は変換しない。reply_format=wav は
    常に省略、opus は常に変換、auto はサイズしきい値で判定する。
    """
    if audio_path.suffix.lower() != ".wav":
        return False
    if reply_format == "wav":
        return False
    if reply_format == "opus":
        return True
    try:
        return audio_path.stat().st_size <= OPUS_AUTO_THRESHOLD_BYTES
    except OSError:
        return True


def convert_to_opus(audio_path: Path,
                    ffmpeg_bin: str | None = None) -> Path | None:
    """返答音声をffmpegでopus (32kbpsモノラル) に変換する。

    48kHzモノラルwavの約1/24のサイズになり、reply POSTと宅内側の
    ダウンロードが速くなる。ffmpegが無い/変換失敗時はNoneを返し、
    呼び出し側が元の音声 (wav) のまま送る。
    """
    ffmpeg = ffmpeg_bin or shutil.which("ffmpeg")
    if not ffmpeg:
        log("ffmpegが見つからないため返答はwavのまま送ります")
        return None
    fd, name = tempfile.mkstemp(suffix=".opus", prefix="reply-")
    os.close(fd)
    opus_path = Path(name)
    try:
        ffmpeg_env = _ffmpeg_env()
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y",
             "-i", str(audio_path),
             "-c:a", "libopus", "-b:a", "32k", "-ac", "1",
             "-ar", "48000", "-application", "voip",
             str(opus_path)],
            capture_output=True, timeout=15, env=ffmpeg_env,
        )
        if result.returncode != 0 or opus_path.stat().st_size == 0:
            detail = result.stderr.decode("utf-8", "replace").strip()
            log(f"opus変換に失敗したためwavのまま送ります: "
                f"{detail[:200] or '出力が空です'}")
            opus_path.unlink(missing_ok=True)
            return None
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"opus変換に失敗したためwavのまま送ります: {e!r}")
        opus_path.unlink(missing_ok=True)
        return None
    return opus_path


def _ffmpeg_env() -> dict:
    """ffmpegへ秘密を含む親環境を継承させない (最小環境のみ)。"""
    return {k: os.environ[k] for k in (
        "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
        "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}


def detect_utterance_format(data: bytes) -> str:
    """発話音声の形式をマジックバイトで判定する ("wav"/"opus"/"unknown")。

    APIのcontent-typeやファイル名は送信側実装で揺れるため、中身で
    判定する。opusはOggコンテナ + OpusHead (Ogg Vorbis等は除く)。
    """
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[0:4] == b"OggS" and b"OpusHead" in data[:128]:
        return "opus"
    return "unknown"


# --- Android MediaCodec由来Ogg Opusの正規化 ---
# Androidのopusエンコーダが返すcsd-0は素のOpusHeadではなく
# "AOPUSHDR" + 8バイト長 + OpusHead + ... + "AOPUSDLY"/"AOPUSPRL"
# というAndroid独自形式で、これをそのまま先頭ページに入れたOggは
# ffmpegで開けない (Pixel 8a v0.1.2で実測)。送信側で直すのが本筋だが、
# 既に配ったアプリや他実装からの発話も受けられるよう、ワーカー側でも
# 先頭ページを素のOpusHeadに置き換え、ページ連番とCRCを直す。

_OGG_CRC_TABLE = []
for _i in range(256):
    _r = _i << 24
    for _ in range(8):
        _r = ((_r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if _r & 0x80000000 \
            else (_r << 1) & 0xFFFFFFFF
    _OGG_CRC_TABLE.append(_r)


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[
            ((crc >> 24) ^ byte) & 0xFF]
    return crc


def _parse_ogg_pages(data: bytes):
    """Oggページ列を [(header_type, granule, serial, payload, segments)]
    に分解する。segmentsは元のセグメント表 (パケット境界) で、
    再構築時にそのまま使う (1ページ複数パケットを壊さないため)。

    壊れている/上限を超える場合はNone。継続パケット (header_typeの
    bit0) は発話では想定しないため、あればNone (安全側に倒す)。
    """
    pages = []
    pos = 0
    while pos < len(data):
        if len(pages) > 10000 or pos + 27 > len(data) \
                or data[pos:pos + 4] != b"OggS" or data[pos + 4] != 0:
            return None
        header_type = data[pos + 5]
        if header_type & 0x01:
            return None
        granule = int.from_bytes(data[pos + 6:pos + 14], "little")
        serial = int.from_bytes(data[pos + 14:pos + 18], "little")
        segments = data[pos + 26]
        table_end = pos + 27 + segments
        if table_end > len(data):
            return None
        body_len = sum(data[pos + 27:table_end])
        end = table_end + body_len
        if end > len(data):
            return None
        pages.append((header_type, granule, serial, data[table_end:end],
                      list(data[pos + 27:table_end])))
        pos = end
    return pages or None


def _ogg_page(serial: int, sequence: int, header_type: int,
              granule: int, payload: bytes,
              segments: list | None = None) -> bytes:
    if segments is None:
        segments = []
        remaining = len(payload)
        while remaining >= 255:
            segments.append(255)
            remaining -= 255
        segments.append(remaining)
    header = bytearray(27 + len(segments))
    header[0:4] = b"OggS"
    header[5] = header_type
    header[6:14] = granule.to_bytes(8, "little", signed=False)
    header[14:18] = serial.to_bytes(4, "little")
    header[18:22] = sequence.to_bytes(4, "little")
    header[26] = len(segments)
    header[27:] = bytes(segments)
    page = bytes(header) + payload
    crc = _ogg_crc(page)
    return page[:22] + crc.to_bytes(4, "little") + page[26:]


def _extract_opus_head(payload: bytes) -> bytes | None:
    """AOPUSHDR形式の先頭パケットから素のOpusHeadを取り出す。"""
    # "AOPUSHDR" + int64長 + OpusHead...
    if len(payload) < 16 + 19 or not payload.startswith(b"AOPUSHDR"):
        return None
    head = payload[16:]
    if not head.startswith(b"OpusHead"):
        return None
    channels = head[9]
    if not 1 <= channels <= 8:
        return None
    mapping_family = head[18]
    head_len = 19 if mapping_family == 0 else 21 + channels
    if len(head) < head_len:
        return None
    return head[:head_len]


def _normalize_android_opus_ogg(data: bytes) -> bytes:
    """Android MediaMuxer/MediaCodecのogg opusを標準形式へ直す。

    先頭ページのOpusHeadが AOPUSHDR 等の独自ラッパーに包まれており、
    ffmpegが開けないため、OpusHeadだけを取り出してページを組み直す
    (Johnのパッチが土台。ページ連番とCRCを付け直す)。標準形式・
    解析できない入力はそのまま返し、ffmpeg側の判定に委ねる。
    組み直しでは元のセグメント表を保持する (1ページに複数パケットが
    入ったffmpeg製opusを壊さないため)。
    """
    if b"AOPUSHDR" not in data[:128]:
        return data
    pages = _parse_ogg_pages(data)
    if pages is None:
        return data
    first_payload = pages[0][3]
    if first_payload.startswith(b"OpusHead"):
        return data
    head = _extract_opus_head(first_payload)
    if head is None:
        return data
    serial = pages[0][2]
    if any(page[2] != serial for page in pages):
        return data
    out = [_ogg_page(serial, 0, 0x02, 0, head)]
    for sequence, (header_type, granule, _serial, payload,
                   segments) in enumerate(pages[1:], start=1):
        out.append(_ogg_page(serial, sequence,
                             header_type & ~0x02, granule, payload,
                             segments))
    return b"".join(out)


# opus発話のデコード出力上限: 16kHzモノラル16bitで
# MAX_UTTERANCE_SECONDS 分 + wavヘッダー。これを超える細工opusは
# 切り捨てではなく失敗として扱う (下流の長さ検証でも弾かれる)。
MAX_DECODED_UTTERANCE_BYTES = int(MAX_UTTERANCE_SECONDS) * 16000 * 2 + 4096


def decode_opus_utterance(data: bytes,
                          ffmpeg_bin: str | None = None) -> bytes | None:
    """opus (Ogg) 発話を16kHzモノラルwavバイト列へデコードする。

    送信側がopus 24kbps程度に圧縮した発話用。ffmpegが無い/失敗/
    出力が上限超えのときはNoneを返し、呼び出し側がその発話だけを
    捨てる (常駐は止めない)。入力サイズは呼び出し側で
    MAX_HTTP_RESPONSE_BYTES 以下に制限済みの前提だが、ここでも確認する。
    """
    if len(data) > MAX_HTTP_RESPONSE_BYTES:
        log(f"opus発話が上限を超えています ({len(data)} bytes)")
        return None
    ffmpeg = ffmpeg_bin or shutil.which("ffmpeg")
    if not ffmpeg:
        log("ffmpegが見つからないためopus発話をデコードできません")
        return None
    # Android MediaCodec由来のAOPUSHDR先頭ページはffmpegで開けない
    # ため、素のOpusHeadへ正規化してから渡す (素のopusは素通し)。
    data = _normalize_android_opus_ogg(data)
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error",
             "-i", "pipe:0",
             "-t", str(int(MAX_UTTERANCE_SECONDS) + 1),
             "-ac", "1", "-ar", "16000",
             # pipe出力wavはヘッダーのサイズが仮値になるため生PCMで受け、
             # wavヘッダーはこちらで付ける
             "-f", "s16le", "pipe:1"],
            input=data, capture_output=True, timeout=15,
            env=_ffmpeg_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"opus発話のデコードに失敗しました: {e!r}")
        return None
    if result.returncode != 0 or not result.stdout:
        detail = result.stderr.decode("utf-8", "replace").strip()
        log("opus発話のデコードに失敗しました: "
            f"{detail[:200] or '出力が空です'}")
        return None
    if len(result.stdout) > MAX_DECODED_UTTERANCE_BYTES:
        log(f"opus発話のデコード結果が上限を超えています "
            f"({len(result.stdout)} bytes)")
        return None
    pcm = result.stdout[:len(result.stdout) - (len(result.stdout) % 2)]
    if not pcm:
        log("opus発話のデコード結果が空です")
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return buf.getvalue()


def make_idempotency_key(in_reply_to, purpose: str = "reply",
                         index: int = 0, text: str = "") -> str:
    """発話/文単位で安定した冪等キーを作る。

    同じ発話への同じ文の再投稿 (切断リトライ・処理再試行) では同じ
    キーになり、受け側が重複として捨てられる。文の位置 (index) と
    用途 (purpose: reply/greeting/filler/replay) を含めるため、
    同じ文が1返答内に複数回出ても衝突しない。音声バイト列は含めない
    (再合成で波形が変わっても同じ文は同じキーにするため)。
    """
    source = "\0".join((str(purpose), str(in_reply_to), str(index),
                         str(text)))
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]
    return f"hybrid-{digest}"


def build_reply_multipart(wav_path: Path, text: str,
                          in_reply_to,
                          idempotency_key: str | None = None,
                          max_chars: int = MAX_REPLY_TEXT_CHARS) \
        -> tuple[bytes, str]:
    """reply POST用 multipart body と Content-Type を作る。

    冪等キーは Idempotency-Key ヘッダーと idempotency_key フィールドの
    両方で送る (受け側は同じキーの再送を重複として捨てること)。
    """
    if len(text) > max_chars:
        text = text[:max_chars]
    size = wav_path.stat().st_size
    if size > MAX_REPLY_AUDIO_BYTES:
        raise ValueError(
            f"返答音声が上限 {MAX_REPLY_AUDIO_BYTES} bytes を超えています")
    boundary = f"----hybrid{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in (("text", text), ("in_reply_to", in_reply_to),
                        ("idempotency_key",
                         idempotency_key or make_idempotency_key(
                             in_reply_to, "reply", 0, text))):
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        chunks.append(str(value).encode("utf-8") + b"\r\n")
    # 宅内側が拡張子で再生方式を判別できるよう filename を正規化する
    suffix = wav_path.suffix.lower()
    if suffix == ".opus":
        filename, content_type = "reply.opus", "audio/ogg"
    elif suffix == ".mp3":
        filename, content_type = "reply.mp3", "audio/mpeg"
    else:
        filename, content_type = "reply.wav", "audio/wav"
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        (f'Content-Disposition: form-data; name="file"; '
         f'filename="{filename}"\r\n').encode()
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    chunks.append(wav_path.read_bytes() + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def build_reply_text_multipart(text: str, in_reply_to,
                               idempotency_key: str | None = None,
                               max_chars: int = MAX_REPLY_TEXT_CHARS) \
        -> tuple[bytes, str]:
    """text-only reply POST用 multipart body (fileなし、delivery=text)。

    宅内側 (HAアドオン chibi) が文を受け取って合成・再生する。
    旧統合は file 必須で 400 を返すため、呼び出し側が音声投稿へ
    フォールバックする。
    """
    if len(text) > max_chars:
        text = text[:max_chars]
    boundary = f"----hybrid{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in (("text", text), ("in_reply_to", in_reply_to),
                        ("delivery", "text"),
                        ("idempotency_key",
                         idempotency_key or make_idempotency_key(
                             in_reply_to, "reply", 0, text))):
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        chunks.append(str(value).encode("utf-8") + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def read_response_body(resp, limit: int = MAX_HTTP_RESPONSE_BYTES,
                       deadline_seconds: float = 120.0, sock=None,
                       read_timeout: float | None = None) -> bytes:
    """HTTP応答本文を上限付きで読む。超過時は例外 (接続は呼び出し側で破棄)。

    slow drip 対策: resp.read(n) は n バイト揃うか終端まで内部で
    recv を繰り返し、1バイトずつ送られるとソケットタイムアウトが
    毎回リセットされて全体期限の確認に到達しない。そこで
    (1) read1 で1回の受信分だけ受け取って期限を毎回確認し、
    (2) 各受信前にソケットタイムアウトを「期限までの残り」
    (と read_timeout の小さい方) へ縮める。これで本文読み取りは
    deadline_seconds を超えてブロックしない。
    """
    length = None
    getheader = getattr(resp, "getheader", None)
    if callable(getheader):
        try:
            raw = getheader("Content-Length")
            length = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            length = None
    if length is not None and length > limit:
        raise ValueError(f"HTTP応答が上限 {limit} bytes を超えています")
    chunks: list[bytes] = []
    total = 0
    started = time.monotonic()
    read1 = getattr(resp, "read1", None)
    while True:
        remaining = deadline_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise ValueError("HTTP応答の読み取りが期限を超えました")
        if sock is not None:
            timeout = remaining if read_timeout is None else min(
                remaining, read_timeout)
            try:
                sock.settimeout(timeout)
            except OSError:
                pass
        chunk = read1(65536) if callable(read1) else resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"HTTP応答が上限 {limit} bytes を超えています")
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# voice_bridge API クライアント (HA / 中継アプリ共通基盤)
# ---------------------------------------------------------------------------

def _env_proxy():
    raw = (os.environ.get("https_proxy")
           or os.environ.get("HTTPS_PROXY") or "")
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed


def _proxy_bypass(host: str) -> bool:
    """ループバックと NO_PROXY 該当ホストはプロキシを通さず直結する。"""
    h = host.strip().strip("[]").lower()
    if h in ("localhost", "::1") or h.startswith("127."):
        return True
    raw = (os.environ.get("no_proxy")
           or os.environ.get("NO_PROXY") or "")
    for entry in raw.split(","):
        e = entry.strip().lower()
        if not e:
            continue
        if e == "*":
            return True
        e = e.split(":")[0].lstrip(".")
        if h == e or h.endswith("." + e):
            return True
    return False


def _proxy_connect_socket(host: str, port: int):
    """環境変数プロキシへCONNECTして生ソケットを返す (無ければNone)。"""
    if _proxy_bypass(host):
        return None
    proxy = _env_proxy()
    if proxy is None:
        return None
    raw = socket.create_connection(
        (proxy.hostname, proxy.port or 3128), timeout=15)
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    headers = [f"CONNECT {authority} HTTP/1.1",
               f"Host: {authority}"]
    if proxy.username:
        cred = base64.b64encode(
            f"{urllib.parse.unquote(proxy.username)}:"
            f"{urllib.parse.unquote(proxy.password or '')}"
            .encode()).decode()
        headers.append(f"Proxy-Authorization: Basic {cred}")
    raw.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
    response = http.client.HTTPResponse(raw)
    response.begin()
    if response.status != 200:
        raw.close()
        raise RuntimeError(
            f"プロキシCONNECT失敗 (status={response.status})")
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return raw


class _VoiceBridgeBase:
    """voice_bridge互換APIクライアントの共通部 (keep-alive永続接続)。

    HA版と中継アプリ版で接続方法と認証ヘッダーだけが違うため、
    リクエスト・一覧取得・返答POSTはここに集約する。
    切断時の自動リトライは GET と冪等キー付きPOSTだけに限る
    (返答POSTの重複再生防止)。リダイレクトは追わない。
    応答本文にはサイズ・時間の上限がある。一覧取得の失敗
    (HTTPエラー・空応答・JSONでない応答) は例外を上げる
    (呼び出し側が再試行する。空一覧と誤認して古いIDから
    再処理する事故を防ぐため)。
    """

    _conn_label = ""
    _api_label = ""

    def __init__(self) -> None:
        self._conn = None
        self.long_poll_retry_at = 0.0

    def _connect(self):
        raise NotImplementedError

    def _auth_headers(self) -> dict:
        raise NotImplementedError

    def _refresh_auth(self) -> bool:
        """401時に認証を更新して再送してよいか (HA版のみTrue)。"""
        return False

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    close = _close

    def _request_once(self, method, path, data, content_type, timeout,
                      extra_headers=None):
        if self._conn is None:
            self._conn = self._connect()
        self._conn.timeout = timeout
        if getattr(self._conn, "sock", None) is not None:
            self._conn.sock.settimeout(timeout)
        headers = dict(self._auth_headers())
        headers["Connection"] = "keep-alive"
        if extra_headers:
            headers.update(extra_headers)
        if content_type:
            headers["Content-Type"] = content_type
        if data is not None:
            headers["Content-Length"] = str(len(data))
        self._conn.request(method, self._prefix + path,
                           body=data, headers=headers)
        resp = self._conn.getresponse()
        try:
            body = read_response_body(
                resp, sock=getattr(self._conn, "sock", None),
                read_timeout=timeout)
        except Exception:
            self._close()  # 上限超過等では接続を再利用しない
            raise
        if resp.will_close:
            self._close()
        return resp.status, body

    def _request(self, method, path, data=None, content_type=None,
                 quiet=False, timeout=30, extra_headers=None,
                 idempotent=False):
        # 切断リトライは冪等なものだけ (GET / 冪等キー付きPOST /
        # 読み取り専用POST)。返答POSTは冪等キーで重複を防ぐ
        retryable = idempotent or method in ("GET", "HEAD") or bool(
            extra_headers and extra_headers.get("Idempotency-Key"))
        try:
            status, body = self._request_once(
                method, path, data, content_type, timeout, extra_headers)
        except (http.client.HTTPException, OSError) as e:
            self._close()
            if not retryable:
                raise
            log(f"{self._conn_label}接続が切れていたため再接続します "
                f"({method} {path}: {e!r})")
            status, body = self._request_once(
                method, path, data, content_type, timeout, extra_headers)
        if status == 401 and self._refresh_auth():
            # 認証で弾かれたリクエストは処理されていない前提で1回再送
            status, body = self._request_once(
                method, path, data, content_type, timeout, extra_headers)
        if status >= 400 and not quiet:
            # 応答本文は既定でログに出さない (話者名等を反響する
            # サーバー実装でも漏れないようステータスのみ)
            log(f"{self._api_label} {method} {path} -> {status}")
            content_log(
                f"{self._api_label} {method} {path} 応答本文: "
                f"{body[:200].decode('utf-8', 'replace')}")
        return status, body

    def health_ok(self) -> bool:
        try:
            status, _ = self._request(
                "GET", "/api/voice_bridge/health", quiet=True)
        except Exception:  # noqa: BLE001
            return False
        return status == 200

    def _fetch_list(self, endpoint, list_keys, after, wait):
        params = {}
        if after is not None:
            params["after"] = after
        use_wait = bool(wait) and after is not None \
            and time.monotonic() >= self.long_poll_retry_at
        if use_wait:
            params["wait"] = wait
        path = f"/api/voice_bridge/{endpoint}"
        if params:
            path += "?" + urllib.parse.urlencode(params)
        timeout = (wait + 10) if use_wait else 30
        status, body = self._request("GET", path, timeout=timeout)
        if use_wait and status in (400, 404, 405, 501, 502, 503):
            log("ロングポーリングが使えないため60秒間通常ポーリングに"
                "切り替えます (その後再試行)")
            self.long_poll_retry_at = time.monotonic() + 60
            return self._fetch_list(endpoint, list_keys, after, None)
        if status != 200:
            raise RuntimeError(
                f"{self._api_label} {endpoint} 一覧取得失敗 "
                f"(status={status})")
        if not body:
            raise RuntimeError(
                f"{self._api_label} {endpoint} 一覧取得失敗 (空応答)")
        try:
            data = json.loads(body)
        except ValueError as e:
            raise RuntimeError(
                f"{self._api_label} {path}: JSONでない応答") from e
        return parse_list_response(data, list_keys)

    def fetch_utterances(self, after=None, wait=None):
        return self._fetch_list(
            "utterances", ("utterances", "items"), after, wait)

    def fetch_events(self, after=None, wait=None):
        return self._fetch_list("events", ("events", "items"), after, wait)

    def download_utterance(self, utterance_id) -> bytes:
        status, body = self._request(
            "GET",
            "/api/voice_bridge/utterance/"
            f"{urllib.parse.quote(str(utterance_id), safe='')}")
        if status != 200:
            raise RuntimeError(f"発話音声取得失敗 (status={status})")
        return body

    def post_reply(self, wav_path: Path, text: str, in_reply_to,
                   idempotency_key: str | None = None) -> bool:
        # キー未指定でも発話+文から安定したキーを作る (呼び出しごとに
        # 新規生成すると再試行時の重複防止にならないため)
        key = idempotency_key or make_idempotency_key(
            in_reply_to, "reply", 0, text)
        body, content_type = build_reply_multipart(
            wav_path, text, in_reply_to, idempotency_key=key)
        status, _ = self._request(
            "POST", "/api/voice_bridge/reply",
            data=body, content_type=content_type,
            extra_headers={"Idempotency-Key": key})
        return status in (200, 201)

    def post_reply_text(self, text: str, in_reply_to,
                        idempotency_key: str | None = None) -> bool:
        """返答文だけを投稿する (宅内合成用)。未対応受け側ではFalse。"""
        key = idempotency_key or make_idempotency_key(
            in_reply_to, "reply", 0, text)
        body, content_type = build_reply_text_multipart(
            text, in_reply_to, idempotency_key=key)
        status, _ = self._request(
            "POST", "/api/voice_bridge/reply",
            data=body, content_type=content_type,
            extra_headers={"Idempotency-Key": key})
        return status in (200, 201)


class HaVoiceBridge(_VoiceBridgeBase):
    """HA voice_bridge APIクライアント。

    認証は HA長期アクセストークン (Bearer) が基本。Muse環境では
    dynamic_credentials の surrogate 方式も選べる (任意依存)。
    401時は認証を更新して1回だけ再送する。
    """

    _conn_label = "HA"
    _api_label = "HA API"

    def __init__(self, base_url: str = "", token: str = "",
                 auth_mode: str = "auto",
                 credential_provider: str = HA_PROVIDER,
                 allowed_host: str = "") -> None:
        super().__init__()
        if not str(base_url or "").strip():
            raise ValueError(
                "ha_base_url が未設定です (config.json の ha_base_url か"
                "環境変数 HA_BASE_URL。例: https://ha.example.com)")
        self.base_url = validate_bridge_url(base_url, "ha_base_url")
        warn_if_plain_http(self.base_url, "ha_base_url")
        parsed = urllib.parse.urlparse(self.base_url)
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._prefix = parsed.path.rstrip("/")
        self._token = str(token or "").strip()
        self._auth_mode = auth_mode or "auto"
        self._provider = credential_provider or HA_PROVIDER
        self._allowed_host = allowed_host or self._host
        if self._auth_mode == "token" and not self._token:
            raise ValueError(
                "ha_auth_mode=token ですがHAトークンが未設定です "
                "(環境変数 HA_TOKEN 推奨、または ha_token / ha_token_file)")
        if self._auth_mode == "dynamic_credentials" and (
                dynamic_credential_entry is None
                or ensure_allowed_url is None):
            raise ValueError(
                "ha_auth_mode=dynamic_credentials ですが "
                "dynamic_credentials がありません。HAトークン方式"
                "(HA_TOKEN) を使うか Muse環境で実行してください")
        if self._auth_mode == "auto" and not self._token and (
                dynamic_credential_entry is None):
            raise ValueError(
                "HA認証が未設定です。環境変数 HA_TOKEN (推奨) か "
                "config.json の ha_token / ha_token_file に"
                "HA長期アクセストークンを設定してください")
        self._auth_header: tuple[str, str] | None = None

    def _connect(self):
        if self._scheme == "http":
            conn = http.client.HTTPConnection(
                self._host, self._port, timeout=40)
            raw = _proxy_connect_socket(self._host, self._port)
            if raw is not None:
                conn.sock = raw
                return conn
            conn.connect()
            if conn.sock is not None:
                conn.sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return conn
        context = ssl.create_default_context()
        raw = _proxy_connect_socket(self._host, self._port)
        if raw is None:
            conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=40, context=context)
            conn.connect()
            if conn.sock is not None:
                conn.sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return conn
        tls = context.wrap_socket(raw, server_hostname=self._host)
        conn = http.client.HTTPSConnection(
            self._host, self._port, timeout=40, context=context)
        conn.sock = tls
        return conn

    def _auth(self, refresh: bool = False) -> tuple[str, str]:
        if self._token and self._auth_mode != "dynamic_credentials":
            return ("Authorization", f"Bearer {self._token}")
        if self._auth_header is None or refresh:
            if dynamic_credential_entry is None or ensure_allowed_url is None:
                raise RuntimeError(
                    "dynamic_credentials が無いため surrogate 認証を"
                    "使えません。HA_TOKEN を設定してください")
            ensure_allowed_url(self.base_url + "/", [self._allowed_host])
            entry = dynamic_credential_entry(self._provider)
            surrogate = str(entry["surrogate"]).strip()
            placement = entry.get("placement")
            if placement == "bearer_header":
                self._auth_header = ("Authorization", f"Bearer {surrogate}")
            elif isinstance(placement, dict) and isinstance(
                    placement.get("custom_header"), str):
                self._auth_header = (placement["custom_header"], surrogate)
            else:
                raise RuntimeError(
                    f"unsupported credential placement: {placement!r}")
        return self._auth_header

    def _auth_headers(self) -> dict:
        name, value = self._auth()
        return {name: value}

    def _refresh_auth(self) -> bool:
        self._auth(refresh=True)
        return True

    def get_state(self, entity_id: str):
        if not str(entity_id or "").strip():
            return None
        path = ("/api/states/"
                + urllib.parse.quote(str(entity_id), safe=""))
        try:
            status, body = self._request("GET", path, quiet=True)
        except Exception:  # noqa: BLE001
            return None
        if status != 200 or not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None

    def get_forecast(self, entity_id: str):
        if not str(entity_id or "").strip():
            return None
        data = json.dumps({"entity_id": str(entity_id),
                           "type": "daily"}).encode()
        try:
            status, body = self._request(
                "POST",
                "/api/services/weather/get_forecasts?return_response",
                data=data, content_type="application/json", quiet=True,
                idempotent=True)
        except Exception:  # noqa: BLE001
            return None
        if status != 200 or not body:
            return None
        try:
            parsed = json.loads(body)
            forecast = (parsed.get("service_response") or {}) \
                .get(str(entity_id), {}).get("forecast")
        except (ValueError, AttributeError):
            return None
        return forecast if isinstance(forecast, list) else None

    def _get_json(self, path: str, timeout: float = 30):
        status, body = self._request("GET", path, timeout=timeout)
        if status != 200 or not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            log(f"HA API {path}: JSONでない応答")
            return None

# ---------------------------------------------------------------------------
# 中継アプリ voice_bridge互換API クライアント (bridge_mode=relay)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 中継アプリ voice_bridge互換API クライアント (bridge_mode=relay)
# ---------------------------------------------------------------------------

class RelayVoiceBridge(_VoiceBridgeBase):
    """HAなし中継アプリへの直接接続クライアント。

    認証は中継側 bridge_token と同じ Bearer トークン (16文字以上必須)。
    トークンはログに出さない。
    """

    _conn_label = "中継"
    _api_label = "中継API"

    def __init__(self, base_url: str, token: str) -> None:
        super().__init__()
        self.base_url = validate_bridge_url(base_url, "relay_base_url")
        warn_if_plain_http(self.base_url, "relay_base_url")
        parsed = urllib.parse.urlparse(self.base_url)
        self._token = validate_relay_token(token)
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._prefix = parsed.path.rstrip("/")

    def _connect(self):
        raw = _proxy_connect_socket(self._host, self._port)
        if self._scheme == "https":
            context = ssl.create_default_context()
            conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=40, context=context)
            if raw is not None:
                conn.sock = context.wrap_socket(
                    raw, server_hostname=self._host)
                return conn
        else:
            conn = http.client.HTTPConnection(
                self._host, self._port, timeout=40)
            if raw is not None:
                conn.sock = raw
                return conn
        conn.connect()
        if conn.sock is not None:
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return conn

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}


def make_bridge_client(cfg: Config):
    """bridge_mode に応じて受け渡しクライアントを作る (既定はHA)。"""
    if getattr(cfg, "bridge_mode", "ha") == "relay":
        return RelayVoiceBridge(cfg.relay_base_url, cfg.relay_token)
    return HaVoiceBridge(
        getattr(cfg, "ha_base_url", ""),
        token=getattr(cfg, "ha_token", ""),
        auth_mode=getattr(cfg, "ha_auth_mode", "auto"),
        credential_provider=getattr(
            cfg, "ha_credential_provider", HA_PROVIDER),
        allowed_host=getattr(cfg, "ha_allowed_host", ""))


# ---------------------------------------------------------------------------
# ワーカー本体
# ---------------------------------------------------------------------------

class HybridWorker:
    def __init__(self, cfg: Config, client=None, muse_queue=None,
                 state_path: Path = STATE_PATH,
                 history_path: Path | None = None) -> None:
        self.cfg = cfg
        self.client = client or make_bridge_client(cfg)
        self.muse_queue = muse_queue or MuseQueue()
        self._last_queue_cleanup = 0.0
        self.state_path = state_path
        env_history = os.environ.get("HYBRID_HISTORY_PATH", "").strip()
        self.history_path = history_path or (
            Path(env_history) if env_history else HISTORY_PATH)
        self.tts_engine = None
        self.stt_engine = None
        # テストで差し替え可能なエンジンローダー
        self.stt_loader = stt.load_engine
        self.tts_loader = tts.load_tts
        self.active = False
        # 退出後のエンジン保持期限 (monotonic)。Noneなら保持していない。
        # 保持中は active=False のまま (返答担当は止まる)
        self.engine_hold_until: float | None = None
        self.processed_utterances: set[str] = set()
        self.processed_events: set[str] = set()
        # 失敗した発話/イベントの再試行待ち {id: (item, 試行回数, 次回時刻)}
        self._pending_utterances: dict[str, tuple] = {}
        self._pending_events: dict[str, tuple] = {}
        # 挨拶投稿済みだがアクティブ化に失敗したjoined (再試行時に
        # 挨拶を重ねないため)
        self._greeting_posted_events: set[str] = set()
        # 現在処理中の件で返答を1文でも投稿したか (重複防止の判定用)
        self._current_posted = False
        # 相槌キャッシュ [(文, 音声ファイル)]。テストで差し替え可能
        self.filler_dir = FILLER_DIR
        self.fillers: list[tuple[str, Path]] = []
        # 直前返答の音声 [(文, 音声バイト列, 拡張子)]。「もう一度言って」
        # で再合成せず再投稿するために保持する
        self.last_reply_audio: list[tuple[str, bytes, str]] = []
        # 直近発話の処理時間 (「何秒かかった？」即答用)
        self.last_processing_seconds: float | None = None
        self._pending_reply_audio: list[tuple[str, bytes, str]] = []
        # text配送が受け側未対応で失敗したら以後は音声配送に切り替える
        self._text_delivery_failed = False
        self._last_state_write = 0.0
        # active の遷移時刻 (watcher の保持期限判定用)。heartbeat で
        # updated_at だけが進んでも、退出からの経過はここで測れる
        self._state_active: bool | None = None
        self._active_changed_at: str | None = None
        # WebSocket経路 (ws_bridge.py、試作)。受信フレームはWSスレッド
        # からキューへ入れるだけにし、処理は poll_once (メインループ)
        # で行う。返答文の合成IDはHTTP側のID空間と衝突しないよう
        # 1_000_000_000 から採番する
        self._ws_server = None
        self._ws_inbound: queue.Queue = queue.Queue(maxsize=1000)
        # 処理済みフレームID (冪等性)。順序付きで上限を付け、古い
        # ものから捨てる。重複は再処理せずackだけ返す (ackは
        # ws_bridge 側が受信時に送る)
        self._ws_seen_ids: dict[str, None] = {}
        self._ws_seen_lock = threading.Lock()
        # transcript_partial の蓄積 {utterance_client_id: {...}}。
        # 返答はせず、final受信時に件数だけログする
        self._ws_partials: dict[str, dict] = {}
        # 発話音声チャンク {utterance_client_id: {seq: bytes, ...}}
        self._ws_audio_chunks: dict[str, dict] = {}
        self._ws_reply_counter = 1_000_000_000

    # -- 常駐コスト削減: 状態ファイルとエンジンの遅延ロード/解放 --
    def write_state(self) -> None:
        """voice_state.json に現在のactive状態を書き出す。

        active_changed_at は active が切り替わった時刻で、heartbeat
        では更新しない。watcher (watcher_wait.sh) は保持期限を
        updated_at でなくこちらで判定する (heartbeat があると
        updated_at は常に新しく、期限が効かなかった)。
        """
        now_iso = datetime.datetime.now(
            datetime.timezone.utc).isoformat()
        if self._state_active != self.active:
            self._state_active = self.active
            self._active_changed_at = now_iso
        payload = {
            "active": self.active,
            "updated_at": now_iso,
            "active_changed_at": self._active_changed_at,
        }
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.state_path)
            self._last_state_write = time.monotonic()
        except OSError as e:
            log(f"voice_state.json 書き出しエラー: {e!r}")

    def _heartbeat_state(self) -> None:
        """状態ファイルを定期更新する (生存確認用、30秒に1回まで)。

        ワーカーが死んだ場合に updated_at が古くなることで、返答担当
        (watcher_wait.sh) が active=true の残骸を検知して終了できる。
        """
        if time.monotonic() - self._last_state_write >= 30.0:
            self.write_state()

    def current_poll_interval(self) -> float:
        if self.active:
            return self.cfg.poll_interval
        interval = getattr(self.cfg, "idle_poll_interval", 5.0)
        if self._ws_server is not None:
            # WS受信キューを早く捌くためアイドル時も短く回す
            # (joined via WS で即アクティブ化できるように)
            interval = min(interval, 0.5)
        return interval

    # -- WebSocket経路 (ws_bridge.py、試作) --
    def _start_ws_server(self) -> bool:
        """ws_enabled 時にWSサーバーを起動する。失敗してもHTTP経路は続ける。"""
        if not getattr(self.cfg, "ws_enabled", False):
            return False
        if self._ws_server is not None:
            return True
        token = str(getattr(self.cfg, "ws_token", "") or "")
        if not token:
            log("エラー: ws_enabled=true ですが ws_token が未設定のため"
                "WSサーバーを起動しません (env WS_TOKEN か config の"
                " ws_token / ws_token_file を設定してください)")
            return False
        host = str(getattr(self.cfg, "ws_host", "127.0.0.1") or "127.0.0.1")
        raw_port = getattr(self.cfg, "ws_port", 8766)
        port = int(raw_port) if raw_port is not None else 8766
        try:
            server = ws_bridge.WsBridgeServer(
                host, port, token, on_frame=self._on_ws_frame, log=log)
            server.start()
        except (OSError, ValueError) as e:
            log(f"エラー: WSサーバーを起動できません ({host}:{port}): {e!r}")
            return False
        self._ws_server = server
        return True

    def _stop_ws_server(self) -> None:
        server, self._ws_server = self._ws_server, None
        if server is not None:
            try:
                server.stop()
            except Exception as e:  # noqa: BLE001 - 終了処理で止めない
                log(f"WSサーバー停止エラー: {e!r}")

    def _on_ws_frame(self, frame: dict) -> None:
        """WSスレッドからの受信コールバック。キューへ入れるだけ。

        フレームIDで冪等化する: 重複は再処理せず捨てる (ackは
        ws_bridge 側が受信時に返すため、クライアントは再送を止められる)。
        utterance_audio_chunk は id を持たないため、seq単位の重複は
        組み立て時に上書きで吸収する。
        """
        frame_id = frame.get("id")
        with self._ws_seen_lock:
            if frame_id is not None:
                key = str(frame_id)
                if key in self._ws_seen_ids:
                    log(f"ws: 重複フレーム id={key} を再処理せず捨てます")
                    return
            try:
                self._ws_inbound.put_nowait(frame)
            except queue.Full:
                log("ws: 受信キューが満杯のためフレームを捨てます "
                    f"(type={frame.get('type')})")
                return
            if frame_id is not None:
                self._ws_seen_ids[key] = None
                while len(self._ws_seen_ids) > 2000:
                    self._ws_seen_ids.pop(next(iter(self._ws_seen_ids)))

    def _drain_ws_inbound(self, limit: int = 500) -> int:
        """WS受信キューを処理する (poll_once から。アイドル時も呼ぶ)。"""
        processed = 0
        while processed < limit:
            try:
                frame = self._ws_inbound.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                self._handle_ws_frame(frame)
            except Exception as e:  # noqa: BLE001 - 1件の失敗で止めない
                log(f"ws: フレーム処理エラー "
                    f"(type={frame.get('type')}): {e!r}")
        return processed

    def _ws_partial_count(self, utterance_client_id) -> int:
        entry = self._ws_partials.pop(str(utterance_client_id or ""), None)
        return int(entry.get("count", 0)) if entry else 0

    def _handle_ws_frame(self, frame: dict) -> None:
        """WSフレームを既存の event / utterance アイテムへ変換して処理する。

        アイテムIDは HTTP側のID空間と衝突しないよう "ws-<client uuid>"
        とする。返答の in_reply_to では送信時に接頭辞を外して
        クライアントのIDへ戻す。
        """
        frame_type = str(frame.get("type") or "")
        client_id = str(frame.get("id") or "")
        item_id = f"ws-{client_id}"
        if frame_type in ("joined", "left", "heard"):
            payload = dict(frame.get("payload") or {})
            for key in ("names", "user_ids"):
                if frame.get(key) is not None and key not in payload:
                    payload[key] = frame[key]
            if frame_type == "heard":
                # 履歴の utterance_id は "ws-..." 形式で記録されるため、
                # 聞かれた分の参照先も同じ形式へ揃える
                heard_ref = payload.get("in_reply_to",
                                        frame.get("in_reply_to"))
                if heard_ref is not None:
                    ref = str(heard_ref)
                    payload["in_reply_to"] = (
                        ref if ref.startswith("ws-") else f"ws-{ref}")
                if frame.get("heard_text") is not None \
                        and "heard_text" not in payload:
                    payload["heard_text"] = frame["heard_text"]
            names = payload.get("names") or []
            item = {
                "id": item_id,
                "type": frame_type,
                "payload": payload,
                "name": str(names[0]) if names else "",
                "names": names,
                "user_ids": payload.get("user_ids") or [],
                "session_id": frame.get("session_id"),
                "generation": frame.get("generation"),
            }
            log(f"ws: {frame_type} 受信 id={item_id}")
            self._handle_item("event", item)
            return
        if frame_type == "transcript_partial":
            # 途中経過は返答せず蓄積のみ。本文はログに出さず文字数だけ
            utterance_id = str(frame.get("utterance_client_id") or "")
            entry = self._ws_partials.get(utterance_id)
            if entry is None:
                if len(self._ws_partials) >= 100:
                    self._ws_partials.pop(next(iter(self._ws_partials)))
                entry = {"count": 0, "text": "", "seconds": 0.0}
                self._ws_partials[utterance_id] = entry
            entry["count"] += 1
            entry["text"] = str(frame.get("text") or "")
            entry["seconds"] = frame.get("seconds") or 0.0
            log(f"ws: transcript_partial {len(entry['text'])}文字 "
                f"({entry['count']}件目、返答しません)")
            return
        if frame_type == "transcript_final":
            partial_count = self._ws_partial_count(
                frame.get("utterance_client_id"))
            log(f"ws: transcript_final 受信 id={item_id} "
                f"(partial {partial_count}件の後)")
            item = {
                "id": item_id,
                "delivery": "text",
                "text": str(frame.get("text") or ""),
                "name": str(frame.get("name") or ""),
                "user_id": frame.get("user_id"),
                "seconds": frame.get("seconds") or 0.0,
                "stt_engine": str(frame.get("stt_engine") or "ws"),
                "utterance_client_id": frame.get("utterance_client_id"),
                "session_id": frame.get("session_id"),
                "generation": frame.get("generation"),
            }
            self._handle_item("utterance", item)
            return
        if frame_type == "utterance_audio_chunk":
            utterance_id = str(frame.get("utterance_client_id") or "")
            try:
                data = base64.b64decode(
                    str(frame.get("data_b64") or ""), validate=True)
            except (ValueError, TypeError):
                log("ws: utterance_audio_chunk の data_b64 を"
                    "デコードできないため捨てます")
                return
            entry = self._ws_audio_chunks.get(utterance_id)
            if entry is None:
                if len(self._ws_audio_chunks) >= 20:
                    self._ws_audio_chunks.pop(
                        next(iter(self._ws_audio_chunks)))
                entry = {"chunks": {}, "total": 0,
                         "format": str(frame.get("format") or "")}
                self._ws_audio_chunks[utterance_id] = entry
            seq = int(frame.get("seq") or 0)
            previous = entry["chunks"].get(seq)
            total = entry["total"] - (len(previous) if previous else 0) \
                + len(data)
            if total > 16 * 1024 * 1024:
                log("ws: 発話音声が上限16MBを超えるためチャンクを捨てます")
                return
            entry["chunks"][seq] = data
            entry["total"] = total
            if frame.get("format"):
                entry["format"] = str(frame["format"])
            return
        if frame_type == "utterance_audio_final":
            utterance_id = str(frame.get("utterance_client_id") or "")
            entry = self._ws_audio_chunks.pop(utterance_id, None)
            chunks = entry["chunks"] if entry else {}
            expected = frame.get("chunks")
            if isinstance(expected, int) and expected > 0:
                missing = [seq for seq in range(expected)
                           if seq not in chunks]
                if missing:
                    log(f"ws: 発話音声チャンク欠落 {len(missing)}件"
                        f" (期待{expected}件)。届いた分で処理します")
            audio = b"".join(chunks[seq] for seq in sorted(chunks))
            partial_count = self._ws_partial_count(utterance_id)
            log(f"ws: utterance_audio_final 受信 id={item_id} "
                f"({len(chunks)}チャンク、{len(audio) / 1024:.1f}KB、"
                f"partial {partial_count}件の後)")
            item = {
                "id": item_id,
                "name": str(frame.get("name") or ""),
                "user_id": frame.get("user_id"),
                "seconds": frame.get("seconds") or 0.0,
                "format": str(frame.get("format")
                              or (entry or {}).get("format") or ""),
                "utterance_client_id": frame.get("utterance_client_id"),
                "session_id": frame.get("session_id"),
                "generation": frame.get("generation"),
                # handle_utterance がダウンロードの代わりに使う
                "_ws_audio": audio,
            }
            self._handle_item("utterance", item)
            return
        log(f"ws: 未対応フレーム type={frame_type} を捨てます")

    def _ha_stt(self) -> bool:
        return getattr(self.cfg, "stt_location", "worker") == "ha"

    def _engines_loaded(self) -> bool:
        need_stt = not self._ha_stt()
        if self._use_text_delivery():
            return self.stt_engine is not None or not need_stt
        return (self.stt_engine is not None or not need_stt) \
            and self.tts_engine is not None

    def activate(self) -> dict:
        """joined時: STT/TTSを遅延ロードしてアクティブ化する。

        退出後の保持期間内ならロードを省略して保持中エンジンを再利用。
        ロードする場合はSTT/TTSをスレッドで並行ロードする。
        段階計測用の内訳 dict を返す。
        """
        stages = {"stt_load_sec": 0.0, "tts_load_sec": 0.0,
                  "filler_sec": 0.0, "reused": False}
        if self.active:
            stages["reused"] = True
            return stages
        self.engine_hold_until = None
        if self._engines_loaded():
            stages["reused"] = True
            self.active = True
            self.write_state()
            log("アクティブ化: 保持中エンジンを再利用 (ロード省略)")
            stages["filler_sec"] = (self.prepare_fillers()
                                   + self.prepare_greetings())
            return stages
        cfg = self.cfg
        # 挨拶先行投稿でTTSだけロード済みの場合など、不足分だけロードする
        # stt_location=ha では宅内文字起こしのためSTTをロードしない
        # (音声発話が来たら ensure_stt_loaded で遅延ロード)
        need_stt = self.stt_engine is None and not self._ha_stt()
        # text配送では宅内合成のためワーカーTTSをロードしない
        need_tts = self.tts_engine is None and not self._use_text_delivery()

        def load_stt():
            t0 = time.monotonic()
            engine = self.stt_loader(
                cfg.stt_engine, cfg.whisper_model, cfg.whisper_dir,
                cfg.sensevoice_dir,
                getattr(cfg, "haas_dir", "models/haas-model"),
                getattr(cfg, "haas_quant", "q4_k"),
                getattr(cfg, "haas_mode", "intended"),
            )
            return engine, time.monotonic() - t0

        def load_tts():
            t0 = time.monotonic()
            engine = self.tts_loader(
                cfg.tts_engine, cfg.tts_voice, cfg.irodori_model,
                cfg.irodori_voice_file, cfg.irodori_threads,
                cfg.irodori_precision,
                getattr(cfg, "chibi_voice", "mio"),
                getattr(cfg, "chibi_model_dir", ""),
            )
            return engine, time.monotonic() - t0

        # STT (約2.4秒) とTTS (約9.6秒) を並行ロードし、合計を
        # 長い方に近づける。各ロード時間は個別に測ってログへ
        loaded: dict = {}
        errors: dict = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = {}
            if need_stt:
                futures["stt"] = pool.submit(load_stt)
            if need_tts:
                futures["tts"] = pool.submit(load_tts)
            for name, future in futures.items():
                try:
                    loaded[name] = future.result()
                except Exception as e:  # noqa: BLE001 - 後でまとめて上げる
                    errors[name] = e
        if errors:
            # 今回ロードできた分は解放する (部分ロードを残さない)。
            # 以前からあったエンジン (挨拶先行のTTS等) は再試行で
            # 使えるよう残すが、保持期限を付けて無期限に残さない
            for name in ("stt", "tts"):
                engine = loaded.get(name, (None, 0.0))[0]
                close = getattr(engine, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
            if need_stt:
                self.stt_engine = None
            if need_tts:
                self.tts_engine = None
            self.active = False
            self.write_state()
            if self.stt_engine is not None or self.tts_engine is not None:
                hold = float(getattr(
                    self.cfg, "engine_hold_seconds", 1800.0) or 0.0)
                if hold > 0:
                    self.engine_hold_until = time.monotonic() + hold
                else:
                    self._release_engines()
            raise next(iter(errors.values()))
        if need_stt:
            self.stt_engine, stages["stt_load_sec"] = loaded["stt"]
        if need_tts:
            self.tts_engine, stages["tts_load_sec"] = loaded["tts"]
        self.active = True
        self.write_state()
        log(f"アクティブ化: エンジン並行ロード "
            f"STT {stages['stt_load_sec']:.1f}秒 / "
            f"TTS {stages['tts_load_sec']:.1f}秒")
        stages["filler_sec"] = (self.prepare_fillers()
                                   + self.prepare_greetings())
        return stages

    def ensure_tts_loaded(self) -> float:
        """TTSだけ先にロードする (chibiの挨拶即投稿用)。ロード秒数を返す。"""
        if self.tts_engine is not None:
            return 0.0
        cfg = self.cfg
        t0 = time.monotonic()
        try:
            engine = self.tts_loader(
                cfg.tts_engine, cfg.tts_voice, cfg.irodori_model,
                cfg.irodori_voice_file, cfg.irodori_threads,
                cfg.irodori_precision,
                getattr(cfg, "chibi_voice", "mio"),
                getattr(cfg, "chibi_model_dir", ""),
            )
        except Exception:
            self.tts_engine = None  # 部分ロードを残さない
            raise
        self.tts_engine = engine
        return time.monotonic() - t0

    def _cache_key(self) -> str:
        """相槌・挨拶キャッシュのキー (エンジン・モデル・声・音量設定)。"""
        cfg = self.cfg
        key_source = "|".join(str(getattr(cfg, name, "")) for name in (
            "tts_engine", "irodori_model", "irodori_voice_file",
            "irodori_precision", "tts_voice", "chibi_voice",
            "chibi_model_dir", "reply_format",
            "volume_normalize_enabled", "volume_target_rms_dbfs"))
        return hashlib.sha1(key_source.encode("utf-8")).hexdigest()[:8]

    def _greeting_cache_paths(self, text: str) -> tuple[Path, Path]:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        stem = f"greeting-{self._cache_key()}-{digest}"
        return (self.filler_dir / f"{stem}.opus",
                self.filler_dir / f"{stem}.wav")

    def _find_cached_greeting(self, text: str) -> Path | None:
        """事前合成済みの挨拶音声があればそのパスを返す (ロード前でも可)。"""
        for path in self._greeting_cache_paths(text):
            try:
                if path.is_file() and 0 < path.stat().st_size \
                        <= MAX_REPLY_AUDIO_BYTES:
                    # 使ったキャッシュは新しくして掃除で残す (LRU)
                    try:
                        os.utime(path, None)
                    except OSError:
                        pass
                    return path
            except OSError:
                continue
        return None

    def _prune_filler_cache(self) -> int:
        """fillers/ の挨拶・相槌キャッシュを上限内へ掃除する。削除件数。

        対象は greeting-*/filler-* の opus/wav のみ。件数・合計
        サイズの上限を超えた分を古い順 (mtime) に消す。
        """
        try:
            entries = []
            for pattern in ("greeting-*.opus", "greeting-*.wav",
                            "filler-*.opus", "filler-*.wav"):
                for path in self.filler_dir.glob(pattern):
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    entries.append((stat.st_mtime, stat.st_size, path))
        except OSError:
            return 0
        entries.sort()
        total = sum(size for _mtime, size, _path in entries)
        removed = 0
        while entries and (len(entries) > MAX_FILLER_CACHE_FILES
                           or total > MAX_FILLER_CACHE_BYTES):
            _mtime, size, path = entries.pop(0)
            try:
                path.unlink(missing_ok=True)
                total -= size
                removed += 1
            except OSError:
                break
        if removed:
            log(f"挨拶・相槌キャッシュを{removed}件掃除しました")
        return removed

    def prepare_greetings(self, texts: list[str] | None = None) -> float:
        """挨拶音声を事前合成してキャッシュする (fillers/、設定ハッシュ管理)。

        既定では名前なし挨拶と config の greeting_names 分を対象にする。
        texts 指定時はその文だけ (実際に使った名前入り挨拶の次回用)。
        入室時にキャッシュがあればエンジンロード前でも挨拶を先に
        投稿できる。失敗しても会話は続行する。準備秒数を返す。
        """
        started = time.monotonic()
        self._prune_filler_cache()
        if self.tts_engine is None:
            return 0.0
        if self._use_text_delivery():
            return 0.0  # 宅内合成のため事前合成キャッシュ不要
        if getattr(self.cfg, "tts_engine", "") == "chibi":
            return 0.0  # ロード・合成とも速いため事前合成キャッシュ不要
        if texts is None:
            texts = [GREETING] + [
                generate_reply("join", name, "")
                for name in getattr(self.cfg, "greeting_names", []) or []]
        missing = [t for t in dict.fromkeys(texts)
                   if self._find_cached_greeting(t) is None]
        if not missing:
            return 0.0
        try:
            self.filler_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log(f"挨拶キャッシュ作成エラー: {e!r}")
            return time.monotonic() - started
        for text in missing:
            opus_path, wav_path = self._greeting_cache_paths(text)
            try:
                audio_path = self.tts_engine.synthesize(text)
                self._normalize_volume(audio_path)
                converted = convert_to_opus(audio_path) \
                    if should_convert_to_opus(
                        audio_path,
                        getattr(self.cfg, "reply_format", "auto")) else None
                if converted is not None:
                    move_file_into_place(converted, opus_path)
                    audio_path.unlink(missing_ok=True)
                else:
                    move_file_into_place(audio_path, wav_path)
            except Exception as e:  # noqa: BLE001 - 挨拶は通常合成へ
                log(f"挨拶事前合成エラー ({len(text)}文字): {e!r}")
                content_log(f"挨拶事前合成エラー対象: 「{text}」")
        self._prune_filler_cache()
        return time.monotonic() - started

    def _post_cached_audio(self, path: Path, text: str, in_reply_to,
                           detected_at=None) -> tuple[bool, int]:
        """キャッシュ済み音声を投稿する。(成否, 送信バイト)"""
        try:
            if path.stat().st_size > MAX_REPLY_AUDIO_BYTES:
                log("キャッシュ音声が上限を超えているため投稿しません")
                return False, 0
            data = path.read_bytes()
        except OSError as e:
            log(f"キャッシュ音声読み取りエラー: {e!r}")
            return False, 0
        self._pending_reply_audio.append(
            (text, data, path.suffix.lower() or ".wav"))
        try:
            ok = self.client.post_reply(
                path, text, in_reply_to,
                idempotency_key=make_idempotency_key(
                    in_reply_to, "greeting", 0, text))
        except Exception as e:  # noqa: BLE001
            log(f"キャッシュ音声投稿エラー: {e!r}")
            return False, len(data)
        if ok:
            self._current_posted = True
        elapsed = (time.monotonic() - detected_at) \
            if detected_at is not None else None
        log(f"文投稿 挨拶(キャッシュ): "
            + (f"検知から{elapsed:.1f}秒 " if elapsed is not None else "")
            + f"{len(text)}文字" + ("" if ok else " (投稿失敗)"))
        content_log(f"文投稿 挨拶(キャッシュ): 「{text}」")
        return ok, len(data)

    def ensure_stt_loaded(self) -> float:
        """STTだけ遅延ロードする (stt_location=ha で音声発話が来た場合)。"""
        if self.stt_engine is not None:
            return 0.0
        cfg = self.cfg
        t0 = time.monotonic()
        try:
            engine = self.stt_loader(
                cfg.stt_engine, cfg.whisper_model, cfg.whisper_dir,
                cfg.sensevoice_dir,
                getattr(cfg, "haas_dir", "models/haas-model"),
                getattr(cfg, "haas_quant", "q4_k"),
                getattr(cfg, "haas_mode", "intended"),
            )
        except Exception:
            self.stt_engine = None
            raise
        self.stt_engine = engine
        return time.monotonic() - t0

    def prepare_fillers(self) -> float:
        """相槌音声を事前合成してキャッシュする (museモードのみ)。

        エンジン・モデル・声が変わったら別ファイルになるよう、
        ファイル名に設定のハッシュを含める。失敗しても会話は続行する。
        準備にかかった秒数を返す (段階計測用)。
        """
        started = time.monotonic()
        if self.fillers or not getattr(self.cfg, "filler_enabled", True):
            return 0.0
        if getattr(self.cfg, "reply_provider", "muse") != "muse":
            return 0.0
        if self._use_text_delivery():
            return 0.0  # 相槌もtext投稿する (キャッシュ不要)
        if getattr(self.cfg, "tts_engine", "") == "chibi":
            return 0.0  # 相槌はその場で合成する (キャッシュ不要)
        if self.tts_engine is None:
            return 0.0
        key = self._cache_key()
        try:
            self.filler_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log(f"相槌キャッシュ作成エラー: {e!r}")
            return time.monotonic() - started
        prepared: list[tuple[str, Path]] = []
        for index, text in enumerate(FILLER_TEXTS):
            opus_path = self.filler_dir / f"filler-{key}-{index}.opus"
            wav_path = self.filler_dir / f"filler-{key}-{index}.wav"
            cached = opus_path if opus_path.is_file() \
                and opus_path.stat().st_size > 0 else \
                wav_path if wav_path.is_file() \
                and wav_path.stat().st_size > 0 else None
            if cached is not None:
                prepared.append((text, cached))
                continue
            try:
                audio_path = self.tts_engine.synthesize(text)
                self._normalize_volume(audio_path)
                converted = convert_to_opus(audio_path)
                if converted is not None:
                    move_file_into_place(converted, opus_path)
                    audio_path.unlink(missing_ok=True)
                    prepared.append((text, opus_path))
                else:
                    move_file_into_place(audio_path, wav_path)
                    prepared.append((text, wav_path))
            except Exception as e:  # noqa: BLE001 - 相槌なしで続行
                log(f"相槌合成エラー ({len(text)}文字): {e!r}")
                content_log(f"相槌合成エラー対象: 「{text}」")
        self.fillers = prepared
        self._prune_filler_cache()
        if prepared:
            log(f"相槌キャッシュ準備完了: {len(prepared)}種")
        return time.monotonic() - started

    def _normalize_volume(self, audio_path: Path) -> None:
        """合成wavの音量を目標RMSに揃える (失敗しても会話は続行)。"""
        if not getattr(self.cfg, "volume_normalize_enabled", True):
            return
        try:
            normalize_wav_volume(
                audio_path,
                getattr(self.cfg, "volume_target_rms_dbfs", -18.0))
        except Exception as e:  # noqa: BLE001 - 正規化失敗で止めない
            log(f"音量正規化エラー: {e!r}")

    def _commit_last_reply_audio(self) -> None:
        """今回の返答音声を「直前返答」として確定する (再再生用)。"""
        if self._pending_reply_audio:
            total = sum(len(data) for _, data, _
                        in self._pending_reply_audio)
            # 保持しすぎない (opusなら通常数十KB。wav長文でも上限で切る)
            if total <= 8 * 1024 * 1024:
                self.last_reply_audio = list(self._pending_reply_audio)
        self._pending_reply_audio = []

    def _replay_last_reply(self, in_reply_to, detected_at=None) \
            -> tuple[bool, int]:
        """直前返答の音声を再合成せず再投稿する。(成否, 送信バイト)"""
        sent_total = 0
        all_ok = True
        for index, (sentence, data, suffix) in \
                enumerate(self.last_reply_audio):
            if suffix == ".txt":
                ok = self._post_sentence_text(
                    sentence, in_reply_to, "replay", index)
                if ok:
                    self._current_posted = True
                all_ok = all_ok and ok
                log(f"文投稿 再再生{index + 1}文目: {len(sentence)}文字 "
                    f"text (宅内合成)"
                    + ("" if ok else " (投稿失敗)"))
                continue
            fd, name = tempfile.mkstemp(suffix=suffix or ".wav",
                                        prefix="replay-")
            path = Path(name)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                ok = self.client.post_reply(
                    path, sentence, in_reply_to,
                    idempotency_key=make_idempotency_key(
                        in_reply_to, "replay", index, sentence))
            finally:
                path.unlink(missing_ok=True)
            sent_total += len(data)
            if ok:
                self._current_posted = True
            all_ok = all_ok and ok
            elapsed = (time.monotonic() - detected_at) \
                if detected_at is not None else None
            log(f"文投稿 再再生{index + 1}文目: "
                + (f"検知から{elapsed:.1f}秒 " if elapsed is not None
                   else "")
                + f"{len(sentence)}文字"
                + ("" if ok else " (投稿失敗)"))
            content_log(f"文投稿 再再生{index + 1}文目: 「{sentence}」")
        return all_ok, sent_total

    def _post_filler(self, in_reply_to, detected_at=None) -> bool:
        """相槌を1つ投稿する。chibiはその場で合成し、他はキャッシュを使う。"""
        if self._use_text_delivery():
            text = random.choice(FILLER_TEXTS)
            ok = self._post_sentence_text(text, in_reply_to, "filler", 0)
            if not ok:
                self._text_delivery_failed = True
                log("text相槌が受け付けられなかったため、音声配送へ"
                    "切り替えます")
                return False
            self._current_posted = True
            elapsed = (time.monotonic() - detected_at) \
                if detected_at is not None else None
            log(f"文投稿 相槌: "
                + (f"検知から{elapsed:.1f}秒 " if elapsed is not None
                   else "")
                + f"{len(text)}文字 text (宅内合成)")
            return True
        if not self.fillers:
            if getattr(self.cfg, "tts_engine", "") != "chibi" \
                    or self.tts_engine is None:
                return False
            text = random.choice(FILLER_TEXTS)
            audio_path = None
            opus_path = None
            try:
                audio_path = self.tts_engine.synthesize(text)
                self._normalize_volume(audio_path)
                opus_path = convert_to_opus(audio_path) \
                    if should_convert_to_opus(
                        audio_path,
                        getattr(self.cfg, "reply_format", "auto")) else None
                ok = self.client.post_reply(
                    opus_path or audio_path, text, in_reply_to,
                    idempotency_key=make_idempotency_key(
                        in_reply_to, "filler", 0, text))
            except Exception as e:  # noqa: BLE001 - 相槌なしで続行
                log(f"相槌合成・投稿エラー: {e!r}")
                return False
            finally:
                for path in (audio_path, opus_path):
                    if path is not None:
                        path.unlink(missing_ok=True)
            if ok:
                self._current_posted = True
            elapsed = (time.monotonic() - detected_at) \
                if detected_at is not None else None
            log(f"文投稿 相槌: "
                + (f"検知から{elapsed:.1f}秒 " if elapsed is not None
                   else "")
                + f"{len(text)}文字")
            content_log(f"文投稿 相槌: 「{text}」")
            return ok
        text, path = random.choice(self.fillers)
        try:
            ok = self.client.post_reply(
                path, text, in_reply_to,
                idempotency_key=make_idempotency_key(
                    in_reply_to, "filler", 0, text))
        except Exception as e:  # noqa: BLE001
            log(f"相槌投稿エラー: {e!r}")
            return False
        if ok:
            self._current_posted = True
        elapsed = (time.monotonic() - detected_at) \
            if detected_at is not None else None
        log(f"文投稿 相槌: "
            + (f"検知から{elapsed:.1f}秒 " if elapsed is not None else "")
            + f"{len(text)}文字")
        content_log(f"文投稿 相槌: 「{text}」")
        return ok

    def _release_engines(self) -> None:
        """エンジンを実際に解放する (保持期限切れ・即解放時)。"""
        for label, engine in (("TTS", self.tts_engine),
                              ("STT", self.stt_engine)):
            close = getattr(engine, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as e:  # noqa: BLE001
                    log(f"{label}解放エラー: {e!r}")
        self.tts_engine = None
        self.stt_engine = None
        self.fillers = []
        self.engine_hold_until = None
        gc.collect()
        log("アイドル化: エンジンを解放しました")

    def _expire_held_engines(self) -> None:
        """保持期限を過ぎたエンジンを解放する (ポーリングごとに確認)。"""
        if self.active or self.engine_hold_until is None:
            return
        if time.monotonic() >= self.engine_hold_until:
            self._release_engines()

    def deactivate(self) -> None:
        """left時: アイドルに戻る。エンジンは保持期間だけ残す。

        engine_hold_seconds (既定1800) の間はSTT/TTSを保持し、再入室
        時のロードを省く。保持中も active=false を書き出すため
        返答担当は止まる。0なら即解放 (従来動作)。
        """
        was_active = self.active
        self.active = False
        self.last_reply_audio = []  # 次セッションへ持ち越さない
        self._pending_reply_audio = []
        # 退出後に古い発話/joinedの再試行で再アクティブ化しない
        if self._pending_utterances or self._pending_events:
            log("退出のため再試行待ちを破棄します "
                f"(発話{len(self._pending_utterances)}件 / "
                f"イベント{len(self._pending_events)}件)")
            self._pending_utterances = {}
            self._pending_events = {}
            self._greeting_posted_events = set()
        self.write_state()
        if self.stt_engine is None and self.tts_engine is None:
            self.engine_hold_until = None
            return
        if not was_active and self.engine_hold_until is not None:
            return  # 既に保持中。期限は延ばさない
        hold = float(getattr(self.cfg, "engine_hold_seconds", 1800.0) or 0.0)
        if hold > 0:
            self.engine_hold_until = time.monotonic() + hold
            log(f"アイドル化: エンジンを{hold:.0f}秒保持します "
                "(再入室時はロード省略)")
        else:
            self._release_engines()

    def _use_text_delivery(self) -> bool:
        return (getattr(self.cfg, "reply_delivery", "text") == "text"
                and not self._text_delivery_failed)

    def _post_sentence_text(self, sentence: str, in_reply_to,
                            key_purpose: str, key_index: int) -> bool:
        """文をtext配送で投稿する。失敗時はFalse (呼び出し側で音声へ)。

        WSクライアント接続中はまず reply_sentence / filler フレームで
        pushし、失敗したら従来のHTTP投稿へフォールバックする。
        """
        server = self._ws_server
        if server is not None and server.connected:
            started = time.monotonic()
            self._ws_reply_counter += 1
            reply_id = self._ws_reply_counter
            # WS経由の発話ID "ws-<client uuid>" はクライアント側の
            # IDへ戻して in_reply_to に入れる
            ref = in_reply_to
            if isinstance(ref, str) and ref.startswith("ws-"):
                ref = ref[3:]
            frame = {
                "v": 1,
                "type": "filler" if key_purpose == "filler"
                        else "reply_sentence",
                "id": reply_id,
                "in_reply_to": ref,
                "text": sentence,
                "delivery": "text",
                "sent_at": datetime.datetime.now(
                    datetime.timezone.utc).isoformat(),
            }
            try:
                sent = server.send(frame)
            except Exception as e:  # noqa: BLE001 - HTTPへフォールバック
                log(f"ws: 返答送信エラー: {e!r}")
                sent = False
            elapsed = time.monotonic() - started
            if sent:
                log(f"投稿 via ws: {frame['type']} id={reply_id} "
                    f"{len(sentence)}文字 送信{elapsed:.3f}秒")
                content_log(f"投稿 via ws: 「{sentence}」")
                return True
            log(f"ws: 返答送信に失敗したためHTTP投稿へ"
                f"フォールバックします (送信{elapsed:.3f}秒)")
        post_text = getattr(self.client, "post_reply_text", None)
        if not callable(post_text):
            return False
        try:
            return bool(post_text(
                sentence, in_reply_to,
                idempotency_key=make_idempotency_key(
                    in_reply_to, key_purpose, key_index, sentence)))
        except Exception as e:  # noqa: BLE001
            log(f"text返答投稿エラー: {e!r}")
            return False

    def _post_reply(self, reply: str, in_reply_to, split: bool = True,
                    detected_at=None, first_sentence_no: int = 1,
                    key_purpose: str = "reply",
                    key_index_base: int | None = None) \
            -> tuple[float, float, float, float, bool, int]:
        """返答を文単位に分割し、1文ごとに合成・opus変換・reply POSTする。

        最初の文を早く再生開始させるため。in_reply_toは全て同じ発話IDで、
        宅内側は投稿順に再生する。
        (合成秒合計, 正規化秒合計, opus変換秒合計, 投稿秒合計,
        全文成否, 送信バイト合計) を返す。合成と音量正規化は分けて測る。
        opus変換に失敗した文は元の音声 (wav) のまま送る。
        """
        max_chars = int(getattr(
            self.cfg, "max_reply_chars", MAX_REPLY_TEXT_CHARS)
            or MAX_REPLY_TEXT_CHARS)
        if len(reply) > max_chars:
            log(f"返答文が上限 {max_chars} 文字を超えたため切り詰めます")
            reply = reply[:max_chars]
        sentences = (split_sentences(reply) if split else [reply]) or [reply]
        synth_total = normalize_total = convert_total = post_total = 0.0
        sent_total = 0
        all_ok = True
        for index, sentence in enumerate(sentences):
            key_index = (first_sentence_no if key_index_base is None
                         else key_index_base) + index
            if self._use_text_delivery():
                t2 = time.monotonic()
                ok = self._post_sentence_text(
                    sentence, in_reply_to, key_purpose, key_index)
                post_sec = time.monotonic() - t2
                post_total += post_sec
                if ok:
                    self._current_posted = True
                    # 再再生用に文だけ保持する (拡張子 .txt が目印)
                    self._pending_reply_audio.append(
                        (sentence, b"", ".txt"))
                    elapsed = (time.monotonic() - detected_at) \
                        if detected_at is not None else None
                    log(f"文投稿 {first_sentence_no + index}文目: "
                        + (f"検知から{elapsed:.1f}秒 "
                           if elapsed is not None else "")
                        + f"{len(sentence)}文字 text "
                        + f"投稿{post_sec:.2f}秒 (宅内合成)")
                    content_log(
                        f"文投稿 {first_sentence_no + index}文目: "
                        f"「{sentence}」")
                    continue
                # 旧統合・旧中継はtext返答を受け付けない。無言で
                # 消さず、この文から音声配送へ切り替えて続ける
                self._text_delivery_failed = True
                log("text返答が受け付けられなかったため、音声配送へ"
                    "切り替えます (統合0.1.2以上+アドオン0.1.4以上で"
                    "tts_engine=chibi が必要です)")
                if self.tts_engine is None:
                    self.ensure_tts_loaded()
            t0 = time.monotonic()
            audio_path = self.tts_engine.synthesize(sentence)
            synth_sec = time.monotonic() - t0
            synth_total += synth_sec
            # 文ごとの音量ばらつきを揃える (挨拶もここを通る)
            t0 = time.monotonic()
            self._normalize_volume(audio_path)
            normalize_total += time.monotonic() - t0
            t1 = time.monotonic()
            opus_path = convert_to_opus(audio_path) \
                if should_convert_to_opus(
                    audio_path,
                    getattr(self.cfg, "reply_format", "auto")) else None
            convert_sec = time.monotonic() - t1
            convert_total += convert_sec
            send_path = opus_path or audio_path
            size = 0
            try:
                size = send_path.stat().st_size
                sent_total += size
                # 再再生用に投稿した音声を保持する (再合成しないため。
                # 巨大な音声は保持しない)
                if size <= 8 * 1024 * 1024:
                    self._pending_reply_audio.append(
                        (sentence, send_path.read_bytes(),
                         send_path.suffix.lower() or ".wav"))
            except OSError:
                pass
            t2 = time.monotonic()
            try:
                # 冪等キーは発話+用途+文位置+文で安定させる。再試行で
                # 同じ文を再投稿しても受け側が重複として捨てられる
                ok = self.client.post_reply(
                    send_path, sentence, in_reply_to,
                    idempotency_key=make_idempotency_key(
                        in_reply_to, key_purpose, key_index, sentence))
            finally:
                for path in (audio_path, opus_path):
                    if path is not None:
                        try:
                            path.unlink()
                        except OSError:
                            pass
            post_sec = time.monotonic() - t2
            post_total += post_sec
            if ok:
                self._current_posted = True
            all_ok = all_ok and ok
            # 文単位の投稿時刻 (1文目までの時間を測るため毎文残す)。
            # 形式・サイズ・変換/投稿秒も出す (reply_format=wav/opus の
            # 比較測定用。変換を省いた分と投稿が増えた分を文ごとに比べる)
            elapsed = (time.monotonic() - detected_at) \
                if detected_at is not None else None
            fmt = send_path.suffix.lower().lstrip(".") or "wav"
            log(f"文投稿 {first_sentence_no + index}文目: "
                + (f"検知から{elapsed:.1f}秒 " if elapsed is not None
                   else "")
                + f"{len(sentence)}文字 {fmt} {size / 1024:.1f}KB "
                + f"合成{synth_sec:.2f}秒 変換{convert_sec:.2f}秒 "
                + f"投稿{post_sec:.2f}秒"
                + ("" if ok else " (投稿失敗)"))
            content_log(
                f"文投稿 {first_sentence_no + index}文目: 「{sentence}」")
        return (synth_total, normalize_total, convert_total, post_total,
                all_ok, sent_total)

    def handle_utterance(self, item: dict) -> bool:
        """発話を処理する。成功 (空文字起こし・許可外含む) でTrue。

        処理済み登録は成功後だけ行う。失敗時は例外を上げ、呼び出し側
        (poll_once) が再試行を予約する。返答を一部投稿済みの失敗は
        重複防止のため再試行しない (poll_once側で判定)。
        """
        uid = str(item["id"])
        if uid in self.processed_utterances:
            return True
        self._current_posted = False
        speaker, _user_id, _is_bot = speaker_identity(item)
        allowed, reason = speaker_allowed(self.cfg, item)
        if not allowed:
            log(f"発話 id={uid}: {reason}のため処理しません")
            content_log(f"許可外の話者: {speaker or '(不明)'}")
            self.processed_utterances.add(uid)
            return True
        # 段階計測の起点は発話受信時点 (エンジンロード分も含める)
        detected_at = time.monotonic()
        activation = self.activate() if not self.active else None
        transcript = None
        if item.get("delivery") == "text":
            transcript = str(item.get("text") or "").strip()
        if transcript is not None:
            # HA側で文字起こし済み: ダウンロードもSTTもしない
            download_sec = 0.0
            stt_sec = 0.0
            audio_data = b""
            wav_data = b""
            engine_name = str(item.get("stt_engine") or "ha")[:100]
            log(f"発話 id={uid}: transcript受信 "
                f"({engine_name}、{len(transcript)}文字、"
                "ワーカーSTTなし)")
            text_raw = transcript[:MAX_TRANSCRIPT_CHARS * 2]
            text = apply_corrections(
                text_raw,
                getattr(self.cfg, "corrections", DEFAULT_CORRECTIONS))
            if len(text) > MAX_TRANSCRIPT_CHARS:
                log(f"文字起こしが上限 {MAX_TRANSCRIPT_CHARS} 文字を"
                    "超えたため切り詰めます")
                text = text[:MAX_TRANSCRIPT_CHARS]
            if text != text_raw:
                log(f"文字起こし補正: 適用しました "
                    f"({len(text_raw)}文字→{len(text)}文字)")
                content_log(f"文字起こし補正: 「{text_raw}」→「{text}」")
        else:
            t0 = time.monotonic()
            ws_audio = item.get("_ws_audio")
            if isinstance(ws_audio, (bytes, bytearray)) and ws_audio:
                # WS経由で受信済みの発話音声。ダウンロードはしない
                audio_data = bytes(ws_audio)
                log(f"発話 id={uid}: ws音声受信 "
                    f"{len(audio_data) / 1024:.1f}KB "
                    "(ダウンロードなし)")
            else:
                audio_data = self.client.download_utterance(item["id"])
            download_sec = time.monotonic() - t0
            audio_format = detect_utterance_format(audio_data)
            if audio_format == "opus":
                decoded = decode_opus_utterance(audio_data)
                if decoded is None:
                    # デコードできない発話は再試行しても直らないため捨てる
                    log(f"発話 id={uid}: opusをデコードできないため"
                        "この発話を処理しません "
                        f"(受信 {len(audio_data) / 1024:.1f}KB)")
                    self.processed_utterances.add(uid)
                    return True
                log(f"発話 id={uid}: opus受信 "
                    f"{len(audio_data) / 1024:.1f}KB "
                    f"(ダウンロード {download_sec:.1f}秒)")
                wav_data = decoded
            elif audio_format == "wav":
                wav_data = audio_data
            else:
                log(f"発話 id={uid}: 未対応の音声形式のため"
                    "この発話を処理しません "
                    f"(受信 {len(audio_data) / 1024:.1f}KB)")
                self.processed_utterances.add(uid)
                return True
            t0 = time.monotonic()
            pcm, rate, channels = wav_bytes_to_pcm(wav_data)
            self.ensure_stt_loaded()
            direct = getattr(self.stt_engine, "transcribe_16k_mono", None)
            try:
                if rate == 16000 and channels == 1 and callable(direct):
                    # 既に16kHzモノラル: 48kHzステレオへの往復変換を省く
                    text_raw = direct(pcm).strip()
                else:
                    text_raw = self.stt_engine.transcribe(
                        wav_bytes_to_pcm48k_stereo(wav_data)).strip()
            except TimeoutError:
                # 文字起こし期限超過: 再試行しても同じく固まる可能性が
                # 高いため、この発話は捨てて次へ進む (常駐を止めない)
                log(f"発話 id={uid}: 文字起こしが期限を超えたため"
                    "この発話を処理しません")
                self.processed_utterances.add(uid)
                return True
            if len(text_raw) > MAX_TRANSCRIPT_CHARS * 2:
                text_raw = text_raw[:MAX_TRANSCRIPT_CHARS * 2]
            # 明らかな誤認識だけ辞書補正してからClaudeへ渡す
            text = apply_corrections(
                text_raw, getattr(self.cfg, "corrections", DEFAULT_CORRECTIONS))
            if len(text) > MAX_TRANSCRIPT_CHARS:
                log(f"文字起こしが上限 {MAX_TRANSCRIPT_CHARS} 文字を"
                    "超えたため切り詰めます")
                text = text[:MAX_TRANSCRIPT_CHARS]
            if text != text_raw:
                log(f"文字起こし補正: 適用しました "
                    f"({len(text_raw)}文字→{len(text)}文字)")
                content_log(f"文字起こし補正: 「{text_raw}」→「{text}」")
            stt_sec = time.monotonic() - t0
        if not text:
            log(f"発話 id={uid}: 空の文字起こしのため返答しません "
                f"(受信 {len(audio_data) / 1024:.1f}KB、"
                f"ダウンロード {download_sec:.1f}秒、"
                f"文字起こし {stt_sec:.1f}秒)")
            self.processed_utterances.add(uid)
            return True
        log(f"発話 id={uid}: 文字起こし {len(text)}文字")
        content_log(f"{speaker or '(不明)'}: 「{text}」")
        claude_wait_sec = 0.0
        synth_sec = normalize_sec = convert_sec = post_sec = 0.0
        sent_bytes = 0
        ok = True
        self._pending_reply_audio = []
        # 「もう一度言って」は直前返答を再合成せず再投稿する。
        # 直前返答が無ければ通常の返答経路へ回す
        reply = None
        replayed = False
        if is_replay_request(text) and self.last_reply_audio:
            log("再再生: 直前返答を再投稿します")
            replayed = True
            reply = "".join(s for s, _, _ in self.last_reply_audio)
            t2 = time.monotonic()
            ok, sent_bytes = self._replay_last_reply(
                item["id"], detected_at=detected_at)
            post_sec = time.monotonic() - t2
        # 定型発話 (時刻・挨拶・天気等) はワーカー側で即答する
        if reply is None and \
                getattr(self.cfg, "reply_provider", "muse") == "muse":
            ha_enabled = getattr(self.cfg, "ha_quick_answers_enabled", True)
            get_state = getattr(self.client, "get_state", None) \
                if ha_enabled else None
            get_forecast = getattr(self.client, "get_forecast", None) \
                if ha_enabled else None
            reply = fixed_answer(
                text,
                getattr(self.cfg, "ha_entities", DEFAULT_HA_ENTITIES)
                if ha_enabled else None,
                get_state if callable(get_state) else None,
                last_processing_seconds=self.last_processing_seconds,
                get_forecast=get_forecast
                if callable(get_forecast) else None)
        # HA読み取り系の定型質問はClaudeを介さず即答する
        if reply is None and \
                getattr(self.cfg, "ha_quick_answers_enabled", True):
            get_state = getattr(self.client, "get_state", None)
            if callable(get_state):
                reply = quick_answer(
                    text,
                    getattr(self.cfg, "ha_entities", DEFAULT_HA_ENTITIES),
                    get_state,
                    battery_capacity_kwh=getattr(
                        self.cfg, "battery_capacity_kwh", 0.0),
                    battery_floor_percent=getattr(
                        self.cfg, "battery_floor_percent", 15.0))
        if reply is not None and not replayed:
            synth_sec, normalize_sec, convert_sec, post_sec, ok, sent_bytes = \
                self._post_reply(reply, item["id"],
                                 detected_at=detected_at)
        elif not replayed and \
                getattr(self.cfg, "reply_provider", "muse") == "muse":
            # ストリーミング: 完結した文が届くたびに合成・投稿する。
            # 待ちが長い場合は相槌を1回だけ先行再生する
            posted_sentences: list[str] = []
            filler_sent = False
            last_keepalive = 0.0

            def on_sentence(sentence: str) -> None:
                nonlocal synth_sec, normalize_sec, convert_sec, post_sec
                nonlocal sent_bytes, ok
                posted_sentences.append(sentence)
                s, n, c, p, sentence_ok, sent = self._post_reply(
                    sentence, item["id"], split=False,
                    detected_at=detected_at,
                    first_sentence_no=len(posted_sentences))
                synth_sec += s
                normalize_sec += n
                convert_sec += c
                post_sec += p
                sent_bytes += sent
                ok = ok and sentence_ok

            def on_wait(elapsed: float, emitted: int) -> None:
                nonlocal filler_sent, last_keepalive
                # Muse待ちの間にHA接続を温めておく (プロキシ/nginxの
                # アイドル切断で投稿時に再接続+リトライになるのを防ぐ)。
                # 切れていればこの待ち時間内に再接続が済む
                if elapsed - last_keepalive >= 10.0:
                    last_keepalive = elapsed
                    health = getattr(self.client, "health_ok", None)
                    if callable(health):
                        try:
                            health()
                        except Exception:  # noqa: BLE001
                            pass
                if filler_sent or emitted > 0:
                    return
                if not getattr(self.cfg, "filler_enabled", True):
                    return
                if elapsed < getattr(self.cfg, "filler_delay", 1.0):
                    return
                filler_sent = True
                self._post_filler(item["id"], detected_at=detected_at)

            reply, claude_wait_sec, emitted = \
                self.muse_queue.request_reply(
                    item["id"], speaker, text,
                    getattr(self.cfg, "muse_reply_timeout", 30.0),
                    on_sentence=on_sentence, on_wait=on_wait,
                    respawn_after=getattr(
                        self.cfg, "respawn_request_after", 10.0),
                    max_chars=int(getattr(
                        self.cfg, "max_reply_chars",
                        MAX_REPLY_TEXT_CHARS) or MAX_REPLY_TEXT_CHARS),
                )
            if reply is None and emitted == 0:
                log(f"Muse返答タイムアウト "
                    f"({claude_wait_sec:.1f}秒) のため定型文を返します")
                reply = TIMEOUT_REPLY
                synth_sec, normalize_sec, convert_sec, post_sec, ok, sent_bytes = \
                    self._post_reply(reply, item["id"],
                                     detected_at=detected_at)
            elif reply is None:
                # 途中まで投稿済み: 定型文は重ねず、そのまま終える
                log(f"Muse返答タイムアウト "
                    f"({claude_wait_sec:.1f}秒、{emitted}文投稿済み)")
                reply = "".join(posted_sentences)
        elif not replayed:
            reply = generate_reply("utterance", speaker, text)
            synth_sec, normalize_sec, convert_sec, post_sec, ok, sent_bytes = \
                self._post_reply(reply, item["id"],
                                 detected_at=detected_at)
        # 今回の返答音声を直前返答として確定 (再再生時は据え置き)
        if not replayed:
            self._commit_last_reply_audio()
        # 会話履歴を永続化 (返答担当の再起動時に文脈を引き継ぐため。
        # echoモードでも記録する。失敗しても会話は止めない)
        append_history(self.history_path, speaker, text, reply,
                       text_raw=text_raw, utterance_id=item.get("id"))
        total = time.monotonic() - detected_at
        self.last_processing_seconds = total
        load_part = ""
        if activation is not None:
            load_part = (
                f"STTロード {activation['stt_load_sec']:.1f}秒 / "
                f"TTSロード {activation['tts_load_sec']:.1f}秒 / "
                f"相槌準備 {activation['filler_sec']:.1f}秒 / ")
        content_log(f"返答: 「{reply}」")
        log(f"返答 {len(reply or '')}文字 受信 {len(wav_data) / 1024:.1f}KB / "
            f"送信 {sent_bytes / 1024:.1f}KB、段階計測: {load_part}"
            f"ダウンロード {download_sec:.1f}秒 / "
            f"文字起こし {stt_sec:.1f}秒 / "
            f"Muse返答待ち {claude_wait_sec:.1f}秒 / 合成 {synth_sec:.1f}秒 / "
            f"正規化 {normalize_sec:.1f}秒 / opus変換 {convert_sec:.1f}秒 / "
            f"投稿 {post_sec:.1f}秒、受信から投稿完了まで {total:.1f}秒"
            f" ({'投稿OK' if ok else '投稿失敗'})")
        if ok:
            self.processed_utterances.add(uid)
        return ok

    def handle_event(self, item: dict) -> bool:
        """イベントを処理する。成功でTrue、失敗は例外/Falseで再試行対象。

        挨拶を投稿した後にSTTロード等で失敗した場合は、挨拶投稿済みを
        記録して再試行時に挨拶を重ねずアクティブ化だけやり直す
        (挨拶だけ出て active=false のまま固まる経路の対策)。
        """
        eid = str(item["id"])
        if eid in self.processed_events:
            return True
        self._current_posted = False
        event_type = str(item.get("type") or "")
        if event_type == "heard":
            # duplex試作: 割り込みで聞かれた分だけ履歴へ反映する
            payload = item.get("payload") \
                if isinstance(item.get("payload"), dict) else {}
            heard_text = str(payload.get("heard_text")
                             or item.get("heard_text") or "")
            updated = mark_history_interrupted(
                self.history_path,
                payload.get("in_reply_to", item.get("in_reply_to")),
                heard_text)
            log(f"(割り込み) 聞かれた分 {len(heard_text)}文字を"
                f"履歴へ{'反映しました' if updated else '反映できませんでした'}")
            self.processed_events.add(eid)
            return True
        if event_type == "left":
            log("(退出)")
            self.deactivate()
            self.processed_events.add(eid)
            return True
        if event_type != "joined":
            self.processed_events.add(eid)
            return True
        names = event_speaker_names(item)
        ids = event_speaker_ids(item)
        allowed = [str(v).strip() for v in
                   (getattr(self.cfg, "allowed_speakers", None) or [])
                   if str(v).strip()]
        # 許可リスト設定時は名前もIDも無い参加も拒否する (fail-close。
        # 身元不明の参加でエンジン起動・挨拶投稿をしない)
        if allowed and not (
                set(names) & set(allowed) or set(ids) & set(allowed)):
            log(f"(参加 {len(names)}名) 許可リスト外"
                "(または身元不明) のためアクティブ化しません")
            content_log(f"許可外の参加者: {'、'.join(names) or '不明'}")
            self.processed_events.add(eid)
            return True
        detected_at = time.monotonic()
        reply = generate_reply("join", "、".join(names), "")
        greeting_done = eid in self._greeting_posted_events
        if not greeting_done:
            log(f"(参加 {len(names)}名) -> 挨拶 {len(reply)}文字")
            content_log(
                f"(参加{': ' + '、'.join(names) if names else ''}) "
                f"-> 返答「{reply}」")
        self._pending_reply_audio = []
        synth_sec = normalize_sec = convert_sec = post_sec = 0.0
        ok, sent_bytes, posted = True, 0, greeting_done
        tts_load_sec = None
        cached = None if greeting_done else self._find_cached_greeting(reply)
        if not greeting_done and self._use_text_delivery():
            synth_sec, normalize_sec, convert_sec, post_sec, ok, \
                sent_bytes = self._post_reply(
                    reply, item["id"], split=False,
                    detected_at=detected_at, key_purpose="greeting",
                    key_index_base=0)
            posted = ok
            if ok:
                self._greeting_posted_events.add(eid)
        elif cached is not None and not self._engines_loaded():
            t2 = time.monotonic()
            ok, sent_bytes = self._post_cached_audio(
                cached, reply, item["id"], detected_at=detected_at)
            post_sec = time.monotonic() - t2
            posted = ok
            if ok:
                self._greeting_posted_events.add(eid)
        elif not greeting_done and \
                getattr(self.cfg, "tts_engine", "") == "chibi":
            # chibiはロードが速いためSTTを待たず挨拶を即投稿し、
            # その後で残り (STT) をロードする
            tts_load_sec = self.ensure_tts_loaded()
            synth_sec, normalize_sec, convert_sec, post_sec, ok, \
                sent_bytes = self._post_reply(
                    reply, item["id"], split=False,
                    detected_at=detected_at, key_purpose="greeting",
                    key_index_base=0)
            posted = ok
            if ok:
                self._greeting_posted_events.add(eid)
        # アクティブ化。失敗したら例外を上げて再試行させる
        # (挨拶投稿済みでもここは必ずやり直す)
        activation = self.activate()
        if tts_load_sec is not None:
            activation["tts_load_sec"] = tts_load_sec
        if not posted:
            cached = self._find_cached_greeting(reply)
            if cached is None:
                t0 = time.monotonic()
                self.prepare_greetings([reply])
                synth_sec = time.monotonic() - t0
                cached = self._find_cached_greeting(reply)
            if cached is not None:
                t2 = time.monotonic()
                ok, sent_bytes = self._post_cached_audio(
                    cached, reply, item["id"], detected_at=detected_at)
                post_sec += time.monotonic() - t2
            else:
                synth_sec, normalize_sec, convert_sec, post_sec, ok, \
                    sent_bytes = self._post_reply(
                        reply, item["id"], split=False,
                        detected_at=detected_at, key_purpose="greeting",
                        key_index_base=0)
            if ok:
                self._greeting_posted_events.add(eid)
        self._commit_last_reply_audio()
        total = time.monotonic() - detected_at
        log(f"送信 {sent_bytes / 1024:.1f}KB、段階計測: "
            f"STTロード {activation['stt_load_sec']:.1f}秒 / "
            f"TTSロード {activation['tts_load_sec']:.1f}秒 / "
            f"相槌準備 {activation['filler_sec']:.1f}秒 / "
            f"合成 {synth_sec:.1f}秒 / 正規化 {normalize_sec:.1f}秒 / "
            f"opus変換 {convert_sec:.1f}秒 / 投稿 {post_sec:.1f}秒、"
            f"イベント受信から挨拶投稿完了まで {total:.1f}秒"
            f" ({'投稿OK' if ok else '投稿失敗'})")
        if ok:
            self.processed_events.add(eid)
            self._greeting_posted_events.discard(eid)
        return ok

    @staticmethod
    def _trim(processed: set[str]) -> set[str]:
        if len(processed) > 1000:
            return set(sorted(processed, key=_id_sort_key)[-500:])
        return processed

    # -- 失敗再試行 --
    def _schedule_retry(self, kind: str, item: dict, error=None) -> None:
        """失敗した発話/イベントを再試行待ちに入れる (上限で諦める)。

        返答を一部投稿済みの発話は重複再生を避けるため再試行しない。
        ただしjoinedのアクティブ化失敗は挨拶投稿済みでも再試行する
        (handle_event側で挨拶の重複を防ぐ)。
        """
        pending = (self._pending_utterances if kind == "utterance"
                   else self._pending_events)
        processed = (self.processed_utterances if kind == "utterance"
                     else self.processed_events)
        key = str(item.get("id"))
        if kind == "utterance" and self._current_posted:
            log(f"発話 id={key} は返答投稿済みのため再試行しません")
            processed.add(key)
            pending.pop(key, None)
            return
        attempts = pending.get(key, (item, 0, 0.0))[1] + 1
        max_attempts = int(getattr(
            self.cfg, "max_processing_attempts", 3) or 3)
        if attempts >= max_attempts:
            log(f"{kind} id={key} は{attempts}回失敗したため諦めます"
                + (f" ({error!r})" if error else ""))
            processed.add(key)
            pending.pop(key, None)
            self._greeting_posted_events.discard(key)
            return
        backoff = float(getattr(
            self.cfg, "retry_backoff_seconds", 5.0) or 0.0)
        delay = min(60.0, backoff * (2 ** (attempts - 1))) if backoff else 0.0
        pending[key] = (item, attempts, time.monotonic() + delay)
        log(f"{kind} id={key} の処理に失敗しました"
            f" ({attempts}/{max_attempts}回目、{delay:.0f}秒後に再試行)"
            + (f": {error!r}" if error else ""))

    def _process_pending(self, kind: str) -> None:
        pending = (self._pending_utterances if kind == "utterance"
                   else self._pending_events)
        handler = (self.handle_utterance if kind == "utterance"
                   else self.handle_event)
        now = time.monotonic()
        for key, (item, _attempts, due) in list(pending.items()):
            if due > now:
                continue
            try:
                ok = handler(item)
            except Exception as e:  # noqa: BLE001
                self._schedule_retry(kind, item, e)
            else:
                if ok:
                    pending.pop(key, None)
                else:
                    self._schedule_retry(kind, item)

    def _next_retry_wait(self) -> int | None:
        dues = [due for _item, _n, due in
                list(self._pending_utterances.values())
                + list(self._pending_events.values())]
        if not dues:
            return None
        return max(1, min(LONG_POLL_WAIT_SECONDS,
                          math.ceil(min(dues) - time.monotonic())))

    def _handle_item(self, kind: str, item: dict) -> None:
        handler = (self.handle_utterance if kind == "utterance"
                   else self.handle_event)
        try:
            ok = handler(item)
        except Exception as e:  # noqa: BLE001 - 1件の失敗で止めない
            self._schedule_retry(kind, item, e)
        else:
            if not ok:
                self._schedule_retry(kind, item)

    def _active_utterance_wait(self) -> float:
        """アクティブ時の発話ロングポーリングwait秒 (設定をclamp)。"""
        raw = getattr(self.cfg, "utterance_long_poll_wait_seconds",
                      DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS
        if not math.isfinite(value):
            value = DEFAULT_UTTERANCE_LONG_POLL_WAIT_SECONDS
        return min(float(LONG_POLL_WAIT_SECONDS), max(1.0, value))

    def _fetch_list_safe(self, kind: str, last, wait):
        """一覧取得。失敗したらログしてNone (カーソルは進めない)。

        取得失敗でpoll_once全体を落とすと、処理済み分のカーソル更新
        まで失われるため、ここで吸収して次回ポーリングで再試行する。
        """
        fetch = (self.client.fetch_utterances if kind == "utterance"
                 else self.client.fetch_events)
        try:
            return fetch(last, wait=wait)
        except Exception as e:  # noqa: BLE001 - 次回再試行
            log(f"{kind}一覧取得エラー (次回再試行): {e!r}")
            return None

    def _check_id_rollback(self, kind: str, last, items, latest):
        """ID巻き戻り (受け側リセット等) を検知したら再同期先を返す。

        最新IDがカーソルより小さい場合、受け側のID採番が振り直された
        とみなす。カーソルを最新IDへ戻し、旧ID空間の処理済み・
        再試行待ちを破棄する (残すと新ID空間の同じIDが処理済みとして
        捨てられる)。イベント側の巻き戻りでは参加状態も不明になる
        ためアイドルへ戻す (次のjoined/発話で再アクティブ化する)。
        巻き戻りでなければNone。
        """
        ids = [item["id"] for item in items
               if _valid_cursor_id(item.get("id")) is not None]
        latest = _valid_cursor_id(latest)
        if latest is not None:
            ids.append(latest)
        if last is None or not ids:
            return None
        candidate = max(ids, key=_id_sort_key)
        if _id_sort_key(candidate) >= _id_sort_key(last):
            return None
        log(f"警告: {kind} のID巻き戻りを検知しました "
            f"(カーソル {last} -> 最新 {candidate})。"
            "受け側がリセットされたとみなして再同期します")
        if kind == "utterance":
            self.processed_utterances = set()
            self._pending_utterances = {}
        else:
            self.processed_events = set()
            self._pending_events = {}
            self._greeting_posted_events = set()
            self.deactivate()
        return candidate

    def _handle_items(self, kind: str, items, last, latest):
        """取得した一覧を処理してカーソルを進める。

        1回に処理するのは MAX_ITEMS_PER_POLL 件まで (残りはカーソルを
        進めず次回に回し、イベント確認を長時間塞がない)。
        latest へは空一覧のときだけ進める (一覧がページングされて
        いる場合に未取得分を飛ばさないため)。
        """
        latest = _valid_cursor_id(latest)
        rolled = self._check_id_rollback(kind, last, items, latest)
        if rolled is not None:
            return rolled
        batch = items[:MAX_ITEMS_PER_POLL]
        if len(items) > len(batch):
            log(f"{kind} が{len(items)}件溜まっているため"
                f"{len(batch)}件だけ処理し、残りは次回に回します")
        for item in batch:
            self._handle_item(kind, item)
            last = item["id"]
        if not items and latest is not None and \
                _id_sort_key(latest) > _id_sort_key(last):
            last = latest
        return last

    def _poll_events(self, last_event, last_utterance, wait):
        """eventsを1回確認する。(last_event, last_utterance) を返す。"""
        fetched = self._fetch_list_safe("event", last_event, wait)
        if fetched is None:
            return last_event, last_utterance
        events, latest = fetched
        latest = _valid_cursor_id(latest)
        rolled = self._check_id_rollback(
            "event", last_event, events, latest)
        if rolled is not None:
            return rolled, last_utterance
        batch = events[:MAX_ITEMS_PER_POLL]
        if len(events) > len(batch):
            log(f"event が{len(events)}件溜まっているため"
                f"{len(batch)}件だけ処理し、残りは次回に回します")
        for item in batch:
            was_active = self.active
            self._handle_item("event", item)
            last_event = item["id"]
            if self.active and not was_active:
                last_utterance = self._poll_utterances(last_utterance)
        if not events and latest is not None and \
                _id_sort_key(latest) > _id_sort_key(last_event):
            last_event = latest
        return last_event, last_utterance

    def poll_once(self, last_utterance, last_event):
        """1回分のポーリング。アイドル時はeventsだけ確認する。

        失敗した発話/イベントは再試行待ちに保持し、期限が来たら
        新規取得より先に再処理する (last_* は進めてよい)。
        アクティブ時は発話ロングポーリング (既定wait=5) の前後で
        eventsを確認し、退出検知の遅れを最大でそのwait程度に抑える
        (単一接続共有のため並行確認はしない。空振りリクエストが
        増えるトレードオフ)。
        (last_utterance, last_event) の更新後を返す。
        """
        self._heartbeat_state()
        self._expire_held_engines()
        # WS受信キューを捌く (アイドル時もここで処理するため、
        # joined via WS でアクティブ化できる)
        if self._ws_server is not None or not self._ws_inbound.empty():
            self._drain_ws_inbound()
        # 遅延返答ファイル等の蓄積防止 (10分間隔で古いものだけ掃除)
        last_cleanup = getattr(self, "_last_queue_cleanup", 0.0)
        if time.monotonic() - last_cleanup \
                >= MUSE_QUEUE_CLEANUP_INTERVAL_SECONDS:
            self._last_queue_cleanup = time.monotonic()
            try:
                self.muse_queue.cleanup_stale()
            except Exception as e:  # noqa: BLE001 - 掃除失敗で止めない
                log(f"muse_queue定期掃除エラー: {e!r}")
        self._process_pending("event")
        # 発話の再試行はアクティブ化失敗時 (active=false) でも回す。
        # 退出時は deactivate が再試行待ちを破棄済み
        self._process_pending("utterance")
        if self.active:
            # 退出済みなら発話待ちに入る前にアイドルへ戻す
            last_event, last_utterance = self._poll_events(
                last_event, last_utterance, wait=None)
        if self.active:
            wait = self._active_utterance_wait()
            if self._ws_server is not None:
                # WS受信 (partial/final等) を長く待たせない
                wait = min(wait, 1.0)
            retry_wait = self._next_retry_wait()
            if retry_wait is not None:
                wait = min(wait, float(retry_wait))
            fetched = self._fetch_list_safe(
                "utterance", last_utterance, wait)
            if fetched is not None:
                items, latest = fetched
                last_utterance = self._handle_items(
                    "utterance", items, last_utterance, latest)
        if self.active:
            event_wait = None
        elif self.engine_hold_until is not None:
            remaining = self.engine_hold_until - time.monotonic()
            event_wait = max(1, min(LONG_POLL_WAIT_SECONDS,
                                    math.ceil(remaining)))
        else:
            event_wait = LONG_POLL_WAIT_SECONDS
        if event_wait is not None and self._ws_server is not None:
            # WS受信 (joined等) をロングポーリングで待たせない
            event_wait = min(event_wait, 1)
        if event_wait is not None:
            retry_wait = self._next_retry_wait()
            if retry_wait is not None:
                event_wait = min(event_wait, retry_wait)
        last_event, last_utterance = self._poll_events(
            last_event, last_utterance, wait=event_wait)
        # HTTP待ちの間に届いたWSフレームも同じpollで処理する
        if self._ws_server is not None or not self._ws_inbound.empty():
            self._drain_ws_inbound()
        self.processed_utterances = self._trim(self.processed_utterances)
        self.processed_events = self._trim(self.processed_events)
        self._expire_held_engines()
        return last_utterance, last_event

    def _poll_utterances(self, last_utterance):
        fetched = self._fetch_list_safe("utterance", last_utterance, None)
        if fetched is None:
            return last_utterance
        items, latest = fetched
        return self._handle_items(
            "utterance", items, last_utterance, latest)

    def _fetch_initial_state(self, sleep_seconds: float = 5.0):
        """起動時の最新ID・直近一覧を取得する。失敗しても落ちず再試行。

        (utterances, last_utterance, events, last_event) を返す。
        片方だけ成功した状態で進めると古い発話/イベントを再処理する
        恐れがあるため、両方取れるまでまとめてやり直す。
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                utterances, last_utterance = \
                    self.client.fetch_utterances(after=0)
                events, last_event = self.client.fetch_events(after=0)
            except Exception as e:  # noqa: BLE001 - 落ちずに再試行
                if attempt == 1 or attempt % 12 == 0:
                    log(f"起動時初期取得に失敗しました ({attempt}回目、"
                        f"{sleep_seconds:.0f}秒後に再試行): {e!r}")
                self._heartbeat_state()
                time.sleep(sleep_seconds)
                continue
            return (utterances,
                    0 if last_utterance is None else last_utterance,
                    events,
                    0 if last_event is None else last_event)

    def run(self) -> int:
        cfg = self.cfg
        try:
            self.muse_queue.cleanup_old()
        except Exception as e:  # noqa: BLE001 - 掃除失敗で止めない
            log(f"muse_queue掃除エラー: {e!r}")
        self.active = False
        self.write_state()
        log(f"返答生成: reply_provider={cfg.reply_provider}"
            + (f" (Muse返答待ち上限 {cfg.muse_reply_timeout:.0f}秒)"
               if cfg.reply_provider == "muse" else ""))
        log("アイドル待機: エンジン未ロード、eventsのみ"
            f"ロングポーリング(wait={LONG_POLL_WAIT_SECONDS})で確認します")
        # WS経路 (任意・既定無効)。HTTP接続待ちの間も受け付け、
        # 受信フレームはキューに溜めて poll_once で処理する
        self._start_ws_server()
        # 受け渡し先 (HA統合 / 中継アプリ) が応答するまで静かに待つ
        # (先に起動しておける)。最大2時間待って駄目なら終了する。
        bridge_label = (
            f"{cfg.relay_base_url}/api/voice_bridge (中継)"
            if getattr(cfg, "bridge_mode", "ha") == "relay"
            else f"{cfg.ha_base_url}/api/voice_bridge (HA)")
        if hasattr(self.client, "health_ok") and not self.client.health_ok():
            log(f"voice_bridge接続待ち: {bridge_label} "
                "(5秒間隔で確認、最大2時間)")
            deadline = time.time() + 2 * 60 * 60
            while time.time() < deadline:
                time.sleep(5)
                self._heartbeat_state()
                if self.client.health_ok():
                    break
            else:
                log("voice_bridgeが確認できないため終了します")
                self._stop_ws_server()
                return 2
            log("voice_bridge接続を確認しました")
        # 起動時点の最新IDから開始し、古い発話には反応しない。
        # ただし再起動時に既にVC参加中だと、joinedが古いイベントとして
        # 無視されアイドルのまま反応しなくなるため、最後のイベントが
        # 鮮度内のjoinedなら参加中としてアクティブ化する (挨拶あり)。
        # 初期取得に失敗しても落ちず、取れるまで再試行する
        utterances, last_utterance, events, last_event = \
            self._fetch_initial_state()
        log(f"監視開始: {bridge_label} "
            f"アイドルwait={LONG_POLL_WAIT_SECONDS}秒/"
            f"アクティブ発話wait={self._active_utterance_wait():.0f}秒 "
            f"(utterances after={last_utterance}, events after={last_event})")
        joined = startup_joined_event(
            events, utterances,
            getattr(cfg, "startup_joined_max_age_seconds", 600.0))
        if joined is not None:
            log("起動時に参加中と判定しました "
                f"(joined id={joined.get('id')})。アクティブ化します")
            try:
                if not self.handle_event(joined):
                    self._schedule_retry("event", joined)
            except Exception as e:  # noqa: BLE001 - 再試行に回して監視継続
                log(f"起動時アクティブ化エラー: {e!r}")
                self._schedule_retry("event", joined, e)
        try:
            while True:
                started = time.monotonic()
                try:
                    last_utterance, last_event = self.poll_once(
                        last_utterance, last_event)
                except Exception as e:  # noqa: BLE001 - エラー時はログして継続
                    log(f"ポーリングエラー: {e!r}")
                # ロングポーリングで既に待った分は追加で寝ない (検知の
                # 空白を作らない)。速く返った場合は間隔分だけ寝て
                # リクエスト頻度に上限を付ける
                elapsed = time.monotonic() - started
                time.sleep(max(0.05, self.current_poll_interval() - elapsed))
        finally:
            self._stop_ws_server()


def self_test() -> int:
    """オフライン単体確認 (HA APIモック。実HA・実Discordへ接続しない)。"""
    import tempfile

    # テスト中の会話履歴は実ファイルに書かない
    os.environ["HYBRID_HISTORY_PATH"] = str(
        Path(tempfile.mkdtemp()) / "history.jsonl")
    assert tts.self_test() == 0
    assert stt.self_test() == 0

    # 一覧応答の正規化 (list形 / dict形 / 空+latest_id)
    items, latest = parse_list_response(
        [{"id": 2}, {"id": 1}], ("utterances", "items"))
    assert [i["id"] for i in items] == [1, 2] and latest == 2
    items, latest = parse_list_response(
        {"utterances": [], "latest_id": 42}, ("utterances", "items"))
    assert items == [] and latest == 42
    items, latest = parse_list_response(
        {"events": [{"id": 5, "type": "joined"}]}, ("events", "items"))
    assert items[0]["type"] == "joined" and latest == 5
    assert parse_list_response(None, ("items",)) == ([], None)
    # 壊れた latest_id でカーソルが固まらない (巨大値・型違い・負数)
    for bad_latest in (10**30, "9" * 40, -1, True, 1.5, {"id": 1},
                       [1], "", "  ", "1e9"):
        items, latest = parse_list_response(
            {"utterances": [], "latest_id": bad_latest},
            ("utterances", "items"))
        assert items == [] and latest is None, bad_latest
    # 先行ゼロ・整数floatは正規化、一覧より小さいlatestは最大IDへ
    assert parse_list_response(
        {"utterances": [], "latest_id": "00042"},
        ("utterances",))[1] == 42
    assert parse_list_response(
        {"utterances": [{"id": 5}], "latest_id": 3},
        ("utterances",))[1] == 5
    # 壊れた item id は捨て、正常なものだけ残る
    items, latest = parse_list_response(
        [{"id": 10**30}, {"id": "x" * 101}, {"id": 7}, {"id": None}],
        ("items",))
    assert [i["id"] for i in items] == [7] and latest == 7
    # config / トークンファイルの読み取り上限
    cap_dir = Path(tempfile.mkdtemp())
    big_config = cap_dir / "config.json"
    big_config.write_bytes(b"x" * (MAX_CONFIG_BYTES + 1))
    try:
        _read_text_capped(big_config, MAX_CONFIG_BYTES)
        raise AssertionError("config上限が効いていない")
    except ValueError:
        pass
    big_token = cap_dir / "token.txt"
    big_token.write_bytes(b"x" * (MAX_TOKEN_FILE_BYTES + 1))
    assert _read_token_file(str(big_token), "test_token_file") == ""
    ok_token = cap_dir / "ok.txt"
    ok_token.write_text("  abc123\n", encoding="utf-8")
    assert _read_token_file(str(ok_token), "test_token_file") == "abc123"

    # 起動時の参加中判定: 最後が鮮度内のjoinedならアクティブ化対象、
    # left・イベント無し・古いjoinedはアイドル。古いjoinedでも
    # 直近の発話があれば参加中とみなす
    now_ts = 1_800_000_000.0

    def iso(age):
        return datetime.datetime.fromtimestamp(
            now_ts - age, datetime.timezone.utc).isoformat()

    fresh = {"id": 10, "type": "joined", "created_at": iso(60)}
    assert startup_joined_event([fresh], [], 600, now=now_ts) is fresh
    assert startup_joined_event(
        [{"id": 9, "type": "joined", "created_at": iso(60)},
         {"id": 10, "type": "left", "created_at": iso(30)}],
        [], 600, now=now_ts) is None
    assert startup_joined_event([], [], 600, now=now_ts) is None
    stale = {"id": 10, "type": "joined", "created_at": iso(3600)}
    assert startup_joined_event([stale], [], 600, now=now_ts) is None
    assert startup_joined_event(
        [stale], [{"id": 11, "created_at": iso(120)}],
        600, now=now_ts) is stale
    # joinedより前の発話や古い発話では参加中とみなさない
    assert startup_joined_event(
        [stale], [{"id": 9, "created_at": iso(120)}],
        600, now=now_ts) is None
    assert startup_joined_event(
        [stale], [{"id": 11, "created_at": iso(3600)}],
        600, now=now_ts) is None
    # 時刻不明はアイドル、ts (epoch) 形式も読める
    assert startup_joined_event(
        [{"id": 10, "type": "joined"}], [], 600, now=now_ts) is None
    assert startup_joined_event(
        [{"id": 10, "type": "joined", "ts": now_ts - 60}],
        [], 600, now=now_ts) is not None

    # ポーリング間隔の既定値は0.5秒 (config/env未設定時)
    saved_env = os.environ.pop("HYBRID_POLL_INTERVAL", None)
    saved_loader = globals()["load_config_file"]
    globals()["load_config_file"] = lambda: {}
    try:
        assert Config().poll_interval == 0.5
        assert Config().idle_poll_interval == 5.0
        # アクティブ時発話wait既定5秒 (退出検知を25秒遅らせない)
        assert Config().utterance_long_poll_wait_seconds == 5.0
        globals()["load_config_file"] = lambda: {
            "utterance_long_poll_wait_seconds": 99}
        assert Config().utterance_long_poll_wait_seconds == 25.0
        globals()["load_config_file"] = lambda: {}
        # TTSの既定はchibi、声はmio
        assert Config().tts_engine == "chibi"
        assert Config().chibi_voice == "mio"
        globals()["load_config_file"] = lambda: {
            "tts_engine": "irodori", "chibi_voice": "yamato"}
        assert Config().tts_engine == "irodori"
        assert Config().chibi_voice == "yamato"
        globals()["load_config_file"] = lambda: {"tts_engine": "bogus"}
        assert Config().tts_engine == "chibi"
        globals()["load_config_file"] = lambda: {}
        # 返答生成の既定はmuse、待ち上限30秒
        assert Config().reply_provider == "muse"
        assert Config().muse_reply_timeout == 30.0
        assert Config().respawn_request_after == 10.0
        assert Config().battery_capacity_kwh == 0.0  # 未設定は即答しない
        assert Config().battery_floor_percent == 15.0
        # 相槌は既定有効、待ち1.0秒で先行再生
        assert Config().filler_enabled is True
        assert Config().filler_delay == 1.0
        # 返答形式の既定はauto、配送の既定はtext
        assert Config().reply_format == "auto"
        assert Config().reply_delivery == "text"
        globals()["load_config_file"] = lambda: {"reply_delivery": "audio"}
        assert Config().reply_delivery == "audio"
        globals()["load_config_file"] = lambda: {"reply_delivery": "bogus"}
        assert Config().reply_delivery == "text"
        globals()["load_config_file"] = lambda: {}
        # エンジン保持の既定は1800秒、configで変更・0で即解放
        assert Config().engine_hold_seconds == 1800.0
        globals()["load_config_file"] = lambda: {"engine_hold_seconds": 0}
        assert Config().engine_hold_seconds == 0.0
        globals()["load_config_file"] = lambda: {"engine_hold_seconds": -5}
        assert Config().engine_hold_seconds == 0.0
        # 誤認識補正の既定は最小限
        assert Config().corrections == {"天キ": "天気"}
        # configで辞書を編集・無効化できる。不正な項目は除かれる
        globals()["load_config_file"] = lambda: {
            "corrections": {"勉強": "天気", "": "x", "同": "同"}}
        assert Config().corrections == {"勉強": "天気"}
        globals()["load_config_file"] = lambda: {"corrections": {}}
        assert Config().corrections == {}
        globals()["load_config_file"] = lambda: {"corrections": "bad"}
        assert Config().corrections == {"天キ": "天気"}
        # HA即答は既定有効、センサー既定値は実機確認したもの
        assert Config().ha_quick_answers_enabled is True
        assert Config().ha_entities == DEFAULT_HA_ENTITIES
        globals()["load_config_file"] = lambda: {
            "ha_quick_answers_enabled": False,
            "ha_entities": {"battery_soc": "sensor.custom_soc",
                            "unknown_key": "sensor.x",
                            "grid_power": "  "}}
        cfg_q = Config()
        assert cfg_q.ha_quick_answers_enabled is False
        assert cfg_q.ha_entities["battery_soc"] == "sensor.custom_soc"
        assert "unknown_key" not in cfg_q.ha_entities
        assert cfg_q.ha_entities["grid_power"] == \
            DEFAULT_HA_ENTITIES["grid_power"]
    finally:
        globals()["load_config_file"] = saved_loader
        if saved_env is not None:
            os.environ["HYBRID_POLL_INTERVAL"] = saved_env

    # wav変換: 16kHzモノラル → 48kHzステレオ (長さ約3倍x2ch)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x10" * 16000)
    pcm = wav_bytes_to_pcm48k_stereo(buf.getvalue())
    assert abs(len(pcm) - 48000 * 2 * 2) < 4800, len(pcm)
    assert any(pcm)  # 無音化していないこと
    # 形式保持: 16kHzモノラルはそのまま取り出せる (往復変換省略用)
    raw_pcm, rate, channels = wav_bytes_to_pcm(buf.getvalue())
    assert (rate, channels) == (16000, 1)
    assert raw_pcm == b"\x00\x10" * 16000
    # 直接経路のサンプル値は int16/32768 そのもの
    samples = stt.pcm16k_mono_to_float(b"\x00\x40\x00\xc0\x00\x00")
    assert list(samples) == [0.5, -0.5, 0.0]

    assert generate_reply("join", "", "") == GREETING
    assert generate_reply("utterance", "a", "もしもし？") == \
        "「もしもし？」と聞こえました。"

    # HA読み取り即答: 定型質問だけマッチし、操作系・長文・取得失敗はNone
    fake_states = {
        DEFAULT_HA_ENTITIES["battery_soc"]: {"state": "25.0"},
        DEFAULT_HA_ENTITIES["generation_power"]: {"state": "1234.5"},
        DEFAULT_HA_ENTITIES["consumption_power"]: {"state": "182"},
        DEFAULT_HA_ENTITIES["grid_power"]: {"state": "-300"},
        DEFAULT_HA_ENTITIES["living_room_temperature"]:
            {"state": "16.18"},
        DEFAULT_HA_ENTITIES["bedroom_temperature"]: {"state": "19.5"},
    }
    get_fake = lambda eid: fake_states.get(eid)  # noqa: E731
    assert quick_answer("蓄電池の残量は？", DEFAULT_HA_ENTITIES,
                        get_fake) == "蓄電池の残量は25パーセントです。"
    assert quick_answer("今の発電量はどれくらい？",
                        DEFAULT_HA_ENTITIES, get_fake) == \
        "今の発電量は1234.5ワットです。"
    assert quick_answer("消費電力は？", DEFAULT_HA_ENTITIES,
                        get_fake) == "今の消費電力は182ワットです。"
    assert quick_answer("消費電力の話をしよう", DEFAULT_HA_ENTITIES,
                        get_fake) is None  # 疑問の形が無いものは対象外
    assert quick_answer("今の消費電力はどれくらい？",
                        DEFAULT_HA_ENTITIES, get_fake) == \
        "今の消費電力は182ワットです。"
    assert quick_answer("今売電してる？", DEFAULT_HA_ENTITIES,
                        get_fake) == "今は300ワット売電しています。"
    assert quick_answer("室温はどれくらい？", DEFAULT_HA_ENTITIES,
                        get_fake) == "リビングの温度は16.2度です。"
    assert quick_answer("寝室の温度は？", DEFAULT_HA_ENTITIES,
                        get_fake) == "寝室の温度は19.5度です。"
    # 操作系・無関係・長文はマッチしない
    assert quick_answer("蓄電池の残量を見て充電を開始して",
                        DEFAULT_HA_ENTITIES, get_fake) is None
    assert quick_answer("明日の天気は？", DEFAULT_HA_ENTITIES,
                        get_fake) is None
    assert quick_answer("蓄電池の残量について詳しく教えてほしいんだけど"
                        "ついでに明日の予定も確認したいな",
                        DEFAULT_HA_ENTITIES, get_fake) is None
    # 取得失敗 (None / unknown / 例外) はClaude返答へフォールバック
    assert quick_answer("蓄電池の残量は？", DEFAULT_HA_ENTITIES,
                        lambda eid: None) is None
    assert quick_answer("蓄電池の残量は？", DEFAULT_HA_ENTITIES,
                        lambda eid: {"state": "unknown"}) is None
    def raising_get(eid):
        raise RuntimeError("boom")
    assert quick_answer("蓄電池の残量は？", DEFAULT_HA_ENTITIES,
                        raising_get) is None

    # 定型即答: 時刻・曜日・挨拶・聞こえてる・現在の天気 (予報は対象外)
    fixed_now = datetime.datetime(2026, 12, 19, 7, 5, tzinfo=_JST)  # 土曜
    assert fixed_answer("今何時？", now=fixed_now) == "今は7時5分です。"
    assert fixed_answer("今日は何曜日？", now=fixed_now) == \
        "今日は12月19日、土曜日です。"
    assert fixed_answer("明日は何曜日？", now=fixed_now) == \
        "明日は12月20日、日曜日です。"
    assert fixed_answer("もしもし？") == "はい、聞こえていますよ。"
    assert fixed_answer("聞こえてる？") == "はい、聞こえていますよ。"
    assert fixed_answer("おはようございます") == "おはようございます。"
    assert fixed_answer("ありがとう") == "どういたしまして。"
    weather_state = {DEFAULT_HA_ENTITIES["weather"]: {
        "state": "partlycloudy", "attributes": {"temperature": 6.8}}}
    assert fixed_answer("今日の天気は？", DEFAULT_HA_ENTITIES,
                        lambda eid: weather_state.get(eid)) == \
        "今の天気は晴れ時々曇りで、気温は6.8度です。"
    assert fixed_answer("明日の天気は？", DEFAULT_HA_ENTITIES,
                        lambda eid: weather_state.get(eid)) is None
    # 明日の天気: 予報が取れれば即答、取れなければNone
    forecast = [{"condition": "rainy",
                 "datetime": "2026-12-20T03:00:00+00:00",
                 "temperature": 8.7, "templow": 1.9}]
    assert fixed_answer("明日の天気は？", DEFAULT_HA_ENTITIES,
                        lambda eid: None, now=fixed_now,
                        get_forecast=lambda eid: forecast) == \
        "明日の天気は雨で、最高8.7度、最低1.9度です。"
    assert fixed_answer("明日の天気は？", DEFAULT_HA_ENTITIES,
                        lambda eid: None, now=fixed_now,
                        get_forecast=lambda eid: None) is None
    # 直近処理時間の即答 (記録が無ければNone)
    assert fixed_answer("何秒かかった？",
                        last_processing_seconds=8.74) == \
        "直近の返答は約8.7秒でした。"
    assert fixed_answer("何秒かかった？") is None
    # 蓄電池の持続時間: (49-15)% x 5kWh / 249W = 約6.8時間
    duration_states = {
        DEFAULT_HA_ENTITIES["battery_soc"]: {"state": "49"},
        DEFAULT_HA_ENTITIES["consumption_power"]: {"state": "249"},
    }
    assert quick_answer("蓄電池いつまで持つ？", DEFAULT_HA_ENTITIES,
                        lambda eid: duration_states.get(eid),
                        battery_capacity_kwh=5.0) == \
        "今の消費電力249ワットなら、蓄電池は約6.8時間持ちます。"
    # 容量未設定なら即答しない
    assert quick_answer("蓄電池いつまで持つ？", DEFAULT_HA_ENTITIES,
                        lambda eid: duration_states.get(eid)) is None
    assert fixed_answer("天気の話をしよう", DEFAULT_HA_ENTITIES,
                        lambda eid: weather_state.get(eid)) is None
    assert fixed_answer("今何時に出発する？", now=fixed_now) is None
    assert fixed_answer("おはよう、今日の予定を全部教えてほしいんだけど"
                        "ついでに明日の分もお願い") is None

    # multipart組み立て
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "reply.wav"
        wav_path.write_bytes(b"RIFFfake")
        body, ctype = build_reply_multipart(wav_path, "こんにちは", 7)
        assert ctype.startswith("multipart/form-data; boundary=")
        assert b'name="file"; filename="reply.wav"' in body
        assert b'name="text"' in body and "こんにちは".encode() in body
        assert b'name="in_reply_to"' in body and b"\r\n7\r\n" in body
        assert b"RIFFfake" in body
        # opusはfilename=reply.opus / audio/ogg で送る
        opus_path = Path(td) / "tts-xyz.opus"
        opus_path.write_bytes(b"OggSfake")
        body, _ = build_reply_multipart(opus_path, "こんにちは", 7)
        assert b'name="file"; filename="reply.opus"' in body
        assert b"Content-Type: audio/ogg" in body
        assert b"OggSfake" in body
        # text配送: fileなし、delivery=text
        body, _ = build_reply_text_multipart("こんにちは", 7)
        assert b'name="file"' not in body
        assert b'name="delivery"' in body and b"\r\ntext\r\n" in body
        assert "こんにちは".encode() in body

        # opus変換: 48kHzモノラルwav 1秒 → 大幅に小さくなる
        real_wav = Path(td) / "reply.wav"
        with wave.open(str(real_wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"\x00\x10\x00\xf0" * 24000)
        converted = convert_to_opus(real_wav)
        if shutil.which("ffmpeg"):
            assert converted is not None and converted.suffix == ".opus"
            assert converted.read_bytes()[:4] == b"OggS"
            assert converted.stat().st_size < real_wav.stat().st_size // 4
            converted.unlink()
        # 変換失敗時はNone (呼び出し側がwavのまま送る)
        fake_wav = Path(td) / "fake.wav"
        fake_wav.write_bytes(b"RIFFfake")
        assert convert_to_opus(fake_wav) is None  # 中身がwavでない
        assert convert_to_opus(real_wav, ffmpeg_bin="/nonexistent") is None

        # reply_format判定: autoは150KB以下を変換・超はwavのまま
        # (2026-12-20実測で短い返答はopus、長い返答はwavが速かった)。
        # wav/opusは固定、wav以外は変換しない
        small_wav = Path(td) / "small.wav"
        small_wav.write_bytes(b"RIFF" + b"\x00" * 1000)
        assert should_convert_to_opus(small_wav, "auto") is True
        assert should_convert_to_opus(real_wav, "auto") is True  # 96KB
        large_wav = Path(td) / "large.wav"
        large_wav.write_bytes(b"RIFF" + b"\x00" * (151 * 1024))
        assert should_convert_to_opus(large_wav, "auto") is False
        assert should_convert_to_opus(large_wav, "opus") is True
        assert should_convert_to_opus(small_wav, "wav") is False
        assert should_convert_to_opus(real_wav, "wav") is False
        assert should_convert_to_opus(small_wav, "opus") is True
        assert should_convert_to_opus(opus_path, "opus") is False

        # 発話形式判定: wav / Ogg Opus / それ以外
        assert detect_utterance_format(real_wav.read_bytes()) == "wav"
        assert detect_utterance_format(b"OggS" + b"\x00" * 23
                                       + b"OpusHead" + b"\x00" * 10) == "opus"
        assert detect_utterance_format(b"OggS" + b"\x00" * 40) == "unknown"
        assert detect_utterance_format(b"not audio") == "unknown"
        assert detect_utterance_format(b"") == "unknown"
        # opus発話デコード: 変換したopusが16kHzモノラルwavへ戻る
        if shutil.which("ffmpeg"):
            opus16 = convert_to_opus(real_wav)
            assert opus16 is not None
            decoded = decode_opus_utterance(opus16.read_bytes())
            assert decoded is not None
            _pcm, _rate, _ch = wav_bytes_to_pcm(decoded)
            assert _rate == 16000 and _ch == 1
            opus16.unlink()
        # Android MediaCodec由来AOPUSHDR先頭ページの正規化:
        # 素のopusは素通し、AOPUSHDR形式はOpusHeadへ置き換えて
        # デコードできる。壊れた入力はNone。
        if shutil.which("ffmpeg"):
            opus_src = convert_to_opus(real_wav)
            assert opus_src is not None
            plain = opus_src.read_bytes()
            assert _normalize_android_opus_ogg(plain) == plain
            pages = _parse_ogg_pages(plain)
            assert pages is not None and len(pages) >= 3
            head = pages[0][3]
            android_head = (b"AOPUSHDR"
                            + (len(head) + 3).to_bytes(8, "little")
                            + head + b"\x01\x00\x00"
                            + b"AOPUSDLY" + (8).to_bytes(8, "little")
                            + (312 * 1_000_000_000 // 48000).to_bytes(
                                8, "little")
                            + b"AOPUSPRL" + (8).to_bytes(8, "little")
                            + (80_000_000).to_bytes(8, "little"))
            android_ogg = b"".join(
                _ogg_page(pages[0][2], seq,
                          0x02 if seq == 0 else ht & ~0x02, granule,
                          android_head if seq == 0 else payload,
                          None if seq == 0 else segments)
                for seq, (ht, granule, _serial, payload, segments)
                in enumerate(pages))
            assert detect_utterance_format(android_ogg) == "opus"
            normalized = _normalize_android_opus_ogg(android_ogg)
            assert normalized is not None
            norm_pages = _parse_ogg_pages(normalized)
            assert norm_pages is not None
            assert norm_pages[0][3] == head
            assert len(norm_pages) == len(pages)
            decoded_android = decode_opus_utterance(android_ogg)
            assert decoded_android is not None
            _pcm2, _rate2, _ch2 = wav_bytes_to_pcm(decoded_android)
            assert _rate2 == 16000 and _ch2 == 1
            # 長さが元のopusデコードとほぼ一致する
            decoded_plain = decode_opus_utterance(plain)
            assert decoded_plain is not None
            assert abs(len(decoded_android)
                       - len(decoded_plain)) <= 16000 * 2 // 10
            opus_src.unlink()
        assert _normalize_android_opus_ogg(b"OggSfake") == b"OggSfake"
        assert _normalize_android_opus_ogg(b"") == b""
        assert decode_opus_utterance(
            b"OggS" + b"\x00" * 23 + b"AOPUSHDR" + b"\xff" * 64) is None
        # 壊れたopus・ffmpeg無しはNone (発話を捨てる経路)
        assert decode_opus_utterance(b"OggS" + b"\x00" * 23
                                     + b"OpusHead" + b"\xff" * 64) is None
        assert decode_opus_utterance(b"OggSfake",
                                     ffmpeg_bin="/nonexistent") is None

    # HA APIモックで一連の流れ (発話→返答、joined→挨拶、空→無返答、重複防止)
    class FakeClient:
        def __init__(self):
            self.replies = []
            self.downloads = []
            self.sent_files = []
            self.idempotency_keys = []

        def download_utterance(self, uid):
            # 宅内側の新形式: 16kHzモノラルwav
            self.downloads.append(uid)
            b = io.BytesIO()
            with wave.open(b, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
                w.writeframes(b"\x00\x10" * 16000)
            return b.getvalue()

        def post_reply(self, wav_path, text, in_reply_to,
                       idempotency_key=None):
            assert wav_path.is_file()
            self.idempotency_keys.append(idempotency_key)
            self.replies.append((text, in_reply_to))
            self.sent_files.append(
                (wav_path.suffix, wav_path.stat().st_size))
            return True

    class FakeStt:
        def __init__(self, text):
            self.text = text

        def transcribe(self, pcm):
            return self.text

    class FakeTts:
        def synthesize(self, text):
            # irodoriと同じ48kHzモノラルwav
            fd, name = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            with wave.open(name, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
                w.writeframes(b"\x00\x10\x00\xf0" * 24000)
            return Path(name)

    cfg = Config.__new__(Config)
    cfg.ha_base_url = HA_BASE_URL
    cfg.reply_provider = "echo"
    cfg.muse_reply_timeout = 90.0
    cfg.poll_interval = 0.5
    cfg.idle_poll_interval = 5.0
    cfg.engine_hold_seconds = 0  # このテストは即解放で確認する
    with tempfile.TemporaryDirectory() as state_td:
        state_path = Path(state_td) / "voice_state.json"
        worker = HybridWorker(cfg, client=FakeClient(),
                              state_path=state_path)
        # 起動時はアイドル (エンジン未ロード、状態ファイルactive=false)
        worker.write_state()
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["active"] is False and state["updated_at"]
        assert worker.current_poll_interval() == 5.0
        assert worker.stt_engine is None and worker.tts_engine is None
    worker = HybridWorker(cfg, client=FakeClient(),
                          state_path=Path(tempfile.mkdtemp())
                          / "voice_state.json")
    worker.filler_dir = Path(tempfile.mkdtemp()) / "fillers"
    worker.tts_engine = FakeTts()
    worker.stt_engine = FakeStt("もしもし？")
    worker.active = True
    assert worker.current_poll_interval() == 0.5
    worker.handle_utterance({"id": 1, "name": "tester", "seconds": 1.0})
    worker.handle_utterance({"id": 1, "name": "tester", "seconds": 1.0})
    assert worker.client.replies == [("「もしもし？」と聞こえました。", 1)]
    assert worker.client.downloads == [1]  # 重複は再ダウンロードしない
    worker.handle_event({"id": 10, "type": "joined"})
    worker.handle_event({"id": 10, "type": "joined"})
    worker.handle_event({"id": 11, "type": "left"})
    assert worker.client.replies[-1] == (GREETING, 10)
    assert len(worker.client.replies) == 2
    # leftでエンジンが解放されアイドルに戻っている
    assert worker.active is False
    assert worker.stt_engine is None and worker.tts_engine is None
    assert worker.current_poll_interval() == 5.0
    state = json.loads(worker.state_path.read_text(encoding="utf-8"))
    assert state["active"] is False
    worker.tts_engine = FakeTts()
    worker.stt_engine = FakeStt("  ")
    worker.active = True
    worker.handle_utterance({"id": 2, "name": "tester", "seconds": 0.5})
    assert len(worker.client.replies) == 2  # 空文字起こしは返答なし
    # transcript発話 (HA側文字起こし): ダウンロードもSTTもしない
    worker.stt_engine = None
    downloads_before = list(worker.client.downloads)
    worker.handle_utterance({
        "id": 3, "name": "tester", "seconds": 1.0,
        "delivery": "text", "text": "宅内で起こしました。",
        "stt_engine": "haas-q8_0-intended"})
    assert worker.client.downloads == downloads_before
    assert worker.client.replies[-1] == (
        "「宅内で起こしました。」と聞こえました。", 3)
    if shutil.which("ffmpeg"):
        # 返答はopus化されて送られている (wav 96KB弱 → 数KB)
        assert all(suffix == ".opus" for suffix, _
                   in worker.client.sent_files)
        assert all(size < 16384 for _, size in worker.client.sent_files)
    # HA即答: museモードでも定型質問はキューを介さず即答する
    class QuickClient(FakeClient):
        def get_state(self, entity_id):
            return {DEFAULT_HA_ENTITIES["battery_soc"]:
                    {"state": "80"}}.get(entity_id)
    cfg_q2 = Config.__new__(Config)
    cfg_q2.ha_base_url = HA_BASE_URL
    cfg_q2.reply_provider = "muse"
    cfg_q2.muse_reply_timeout = 0.4
    cfg_q2.poll_interval = 0.5
    cfg_q2.idle_poll_interval = 5.0
    cfg_q2.ha_quick_answers_enabled = True
    cfg_q2.ha_entities = dict(DEFAULT_HA_ENTITIES)
    worker_q = HybridWorker(
        cfg_q2, client=QuickClient(),
        muse_queue=MuseQueue(Path(tempfile.mkdtemp()) / "muse_queue"),
        state_path=Path(tempfile.mkdtemp()) / "voice_state.json")
    worker_q.tts_engine = FakeTts()
    worker_q.stt_engine = FakeStt("蓄電池の残量は？")
    worker_q.active = True
    worker_q.handle_utterance({"id": 50, "name": "tester",
                               "seconds": 1.0})
    assert worker_q.client.replies == [
        ("蓄電池の残量は80パーセントです。", 50)]
    # 無効化すると定型質問でもClaude待ち (タイムアウト定型文) になる
    cfg_q2.ha_quick_answers_enabled = False
    worker_q.handle_utterance({"id": 51, "name": "tester",
                               "seconds": 1.0})
    assert worker_q.client.replies[-1][0] == "もう一度お願いします。"

    # Muse返答連携: キュー往復 (request JSON → reply txt) とタイムアウト
    import threading

    with tempfile.TemporaryDirectory() as td:
        queue = MuseQueue(Path(td) / "muse_queue")
        # 古いキューの掃除
        queue.requests_dir.mkdir(parents=True)
        queue.replies_dir.mkdir(parents=True)
        (queue.requests_dir / "old.json").write_text("{}")
        (queue.replies_dir / "old.txt").write_text("old")
        (queue.replies_dir / "old.seen").write_text("")
        # 起動時掃除は古いものだけ (新しいものは処理中の可能性があり残す)
        queue.cleanup_old()
        assert list(queue.requests_dir.glob("*"))
        old_time = time.time() - MUSE_QUEUE_STALE_SECONDS - 60
        for path in list(queue.requests_dir.glob("*")) + \
                list(queue.replies_dir.glob("*")):
            os.utime(path, (old_time, old_time))
        queue.cleanup_old()
        assert not list(queue.requests_dir.glob("*"))
        assert not list(queue.replies_dir.glob("*"))

        cfg2 = Config.__new__(Config)
        cfg2.ha_base_url = HA_BASE_URL
        cfg2.reply_provider = "muse"
        cfg2.muse_reply_timeout = 5.0
        cfg2.poll_interval = 0.5
        cfg2.idle_poll_interval = 5.0
        worker2 = HybridWorker(cfg2, client=FakeClient(),
                               muse_queue=queue,
                               state_path=Path(td) / "voice_state.json")
        worker2.tts_engine = FakeTts()
        worker2.stt_engine = FakeStt("今日の天気は？")
        worker2.active = True

        def claude_side():
            # requestが現れたら内容を確認して返答を書く
            for _ in range(100):
                reqs = list(queue.requests_dir.glob("*.json"))
                if reqs:
                    payload = json.loads(
                        reqs[0].read_text(encoding="utf-8"))
                    assert payload["id"] == 3
                    assert payload["speaker"] == "tester"
                    assert payload["text"] == "今日の天気は？"
                    assert payload["created_at"]
                    (queue.replies_dir / "3.seen").write_text("")
                    (queue.replies_dir / "3.txt").write_text(
                        "晴れの予報です。", encoding="utf-8")
                    return
                time.sleep(0.05)
            raise AssertionError("requestが現れませんでした")

        thread = threading.Thread(target=claude_side)
        thread.start()
        worker2.handle_utterance({"id": 3, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker2.client.replies == [("晴れの予報です。", 3)]
        # 処理済みrequest/replyは削除されている
        assert not list(queue.requests_dir.glob("*"))
        assert not list(queue.replies_dir.glob("*"))

        # タイムアウト時は定型文 (復唱に戻さない)
        cfg2.muse_reply_timeout = 0.4
        worker2.stt_engine = FakeStt("聞こえますか？")
        worker2.handle_utterance({"id": 4, "name": "tester",
                                  "seconds": 1.0})
        assert worker2.client.replies[-2:] == [
            ("すみません、少し考え込んでしまいました。", 4),
            ("もう一度お願いします。", 4)]
        assert not list(queue.requests_dir.glob("*"))
        assert not list(queue.replies_dir.glob("*"))

    # ライフサイクル: joined→遅延ロード+挨拶、left→解放、アイドルは
    # eventsだけ確認 (utterancesをfetchしない)
    with tempfile.TemporaryDirectory() as td:
        loads = {"stt": 0, "tts": 0}
        closes = {"tts": 0}

        class FakeTtsClosable(FakeTts):
            def close(self):
                closes["tts"] += 1

        class LifecycleClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.utterance_fetches = 0
                self.event_queue = []
                self.utterance_queue = []

            def fetch_events(self, after=None, wait=None):
                items, self.event_queue = self.event_queue, []
                return items, (items[-1]["id"] if items else after)

            def fetch_utterances(self, after=None, wait=None):
                self.utterance_fetches += 1
                items, self.utterance_queue = self.utterance_queue, []
                return items, (items[-1]["id"] if items else after)

        cfg3 = Config.__new__(Config)
        cfg3.ha_base_url = HA_BASE_URL
        cfg3.reply_provider = "echo"
        cfg3.muse_reply_timeout = 90.0
        cfg3.poll_interval = 0.5
        cfg3.idle_poll_interval = 5.0
        cfg3.engine_hold_seconds = 0  # 即解放 (従来動作)
        cfg3.stt_engine = "sensevoice"
        cfg3.whisper_model = "small"
        cfg3.whisper_dir = ""
        cfg3.sensevoice_dir = ""
        cfg3.tts_engine = "irodori"
        cfg3.tts_voice = ""
        cfg3.irodori_model = "irodori-tts-v5-mf"
        cfg3.irodori_voice_file = ""
        cfg3.irodori_threads = 0
        cfg3.irodori_precision = "int8"
        state_path = Path(td) / "voice_state.json"
        worker3 = HybridWorker(cfg3, client=LifecycleClient(),
                               state_path=state_path)

        def fake_stt_loader(*args):
            loads["stt"] += 1
            return FakeStt("こんにちは")

        def fake_tts_loader(*args):
            loads["tts"] += 1
            return FakeTtsClosable()

        worker3.stt_loader = fake_stt_loader
        worker3.tts_loader = fake_tts_loader
        worker3.filler_dir = Path(td) / "fillers"
        worker3.write_state()
        assert json.loads(state_path.read_text())["active"] is False

        # アイドル: eventsだけ確認し、utterancesはfetchしない
        last_u, last_e = worker3.poll_once(0, 0)
        assert worker3.client.utterance_fetches == 0
        assert loads == {"stt": 0, "tts": 0}
        assert worker3.current_poll_interval() == 5.0

        # joined: ロード→挨拶→active、状態ファイル更新
        worker3.client.event_queue = [{"id": 1, "type": "joined"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert loads == {"stt": 1, "tts": 1}
        assert worker3.active is True
        assert worker3.current_poll_interval() == 0.5
        assert json.loads(state_path.read_text())["active"] is True
        assert worker3.client.replies[-1] == (GREETING, 1)

        # アクティブ中はutterancesも監視する
        worker3.client.utterance_queue = [
            {"id": 1, "name": "tester", "seconds": 1.0}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert worker3.client.replies[-1] == \
            ("「こんにちは」と聞こえました。", 1)

        # left: 解放 (close呼び出し・参照破棄) してアイドルへ
        worker3.client.event_queue = [{"id": 2, "type": "left"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert worker3.active is False
        assert worker3.stt_engine is None and worker3.tts_engine is None
        assert closes["tts"] == 1
        assert worker3.current_poll_interval() == 5.0
        assert json.loads(state_path.read_text())["active"] is False

        # 再参加で再ロードされ挨拶が返る。挨拶は事前合成キャッシュから
        # ロード前に投稿される (投稿時点でloadsはまだ1回分のまま)
        loads_at_greeting = []
        orig_post = worker3.client.post_reply
        def recording_post(wav_path, text, in_reply_to, **kwargs):
            loads_at_greeting.append((text, dict(loads)))
            return orig_post(wav_path, text, in_reply_to, **kwargs)
        worker3.client.post_reply = recording_post
        worker3.client.event_queue = [{"id": 3, "type": "joined"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert loads == {"stt": 2, "tts": 2}
        assert worker3.client.replies[-1] == (GREETING, 3)
        assert loads_at_greeting[-1] == (GREETING, {"stt": 1, "tts": 1})
        worker3.client.post_reply = orig_post
        # 挨拶キャッシュがfillers/に設定ハッシュ付きで残っている
        assert worker3._find_cached_greeting(GREETING) is not None

        # エンジン保持: left後も保持され、保持中の再入室はロード省略。
        # 保持中もvoice_stateはactive=false (返答担当は止まる)
        cfg3.engine_hold_seconds = 60
        worker3.client.event_queue = [{"id": 4, "type": "left"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert worker3.active is False
        assert worker3.stt_engine is not None
        assert worker3.tts_engine is not None
        assert closes["tts"] == 1  # まだ解放されていない
        assert json.loads(state_path.read_text())["active"] is False
        worker3.client.event_queue = [{"id": 5, "type": "joined"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert loads == {"stt": 2, "tts": 2}  # ロード省略
        assert worker3.active is True
        assert worker3.client.replies[-1] == (GREETING, 5)

        # 保持期限切れで解放される
        worker3.client.event_queue = [{"id": 6, "type": "left"}]
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert worker3.tts_engine is not None
        worker3.engine_hold_until = time.monotonic() - 1
        last_u, last_e = worker3.poll_once(last_u, last_e)
        assert worker3.stt_engine is None and worker3.tts_engine is None
        assert closes["tts"] == 2

        # 並行ロード: STT/TTS各0.3秒でも合計は逐次 (0.6秒) より短い
        def slow_stt_loader(*args):
            time.sleep(0.3)
            return FakeStt("こんにちは")

        def slow_tts_loader(*args):
            time.sleep(0.3)
            return FakeTtsClosable()

        worker3.stt_loader = slow_stt_loader
        worker3.tts_loader = slow_tts_loader
        t_start = time.monotonic()
        stages = worker3.activate()
        assert time.monotonic() - t_start < 0.55
        assert stages["stt_load_sec"] >= 0.3
        assert stages["tts_load_sec"] >= 0.3
        assert stages["reused"] is False
        cfg3.engine_hold_seconds = 0
        worker3.deactivate()

        # 16kHzモノラル直接経路: 48kHz変換経路 (transcribe) を通らない
        class DirectStt:
            def __init__(self):
                self.direct_pcm = None

            def transcribe(self, pcm):
                raise AssertionError("48kHz経路を通ってはいけない")

            def transcribe_16k_mono(self, pcm):
                self.direct_pcm = pcm
                return "直接経路です"

        worker3.stt_engine = DirectStt()
        worker3.tts_engine = FakeTts()
        worker3.active = True
        worker3.handle_utterance({"id": 7, "name": "tester",
                                  "seconds": 1.0})
        assert worker3.stt_engine.direct_pcm == b"\x00\x10" * 16000
        assert worker3.client.replies[-1] == \
            ("「直接経路です」と聞こえました。", 7)

    # .part差分読み: マルチバイト文字の途中で切れた追記でも壊れず、
    # 完結文が重複なく順に渡る
    with tempfile.TemporaryDirectory() as td:
        queue_diff = MuseQueue(Path(td) / "muse_queue")
        emitted_diff = []

        def diff_side():
            # request が現れてから書く (開始前の古い返答は掃除される)
            for _ in range(100):
                if (queue_diff.requests_dir / "30.json").is_file():
                    break
                time.sleep(0.05)
            queue_diff.replies_dir.mkdir(parents=True, exist_ok=True)
            part = queue_diff.replies_dir / "30.part"
            data = "一文目です。二文目です。".encode("utf-8")
            with part.open("wb") as f:
                f.write(data[:10])  # 文字の途中で切る
                f.flush()
                time.sleep(0.15)
                f.write(data[10:20])
                f.flush()
                time.sleep(0.15)
                f.write(data[20:])
            time.sleep(0.15)
            (queue_diff.replies_dir / "30.txt").write_text(
                "一文目です。二文目です。", encoding="utf-8")

        import threading
        threading.Thread(target=diff_side, daemon=True).start()
        reply_diff, _wait, emitted_n = queue_diff.request_reply(
            30, "tester", "質問", 5.0,
            on_sentence=emitted_diff.append)
        assert reply_diff == "一文目です。二文目です。"
        assert emitted_diff == ["一文目です。", "二文目です。"], emitted_diff
        assert emitted_n == 2

    # 文分割: 。！？区切り、短い文は結合
    assert split_sentences("晴れです。洗濯物がよく乾きますよ。") == \
        ["晴れです。", "洗濯物がよく乾きますよ。"]
    assert split_sentences("はい。分かりました。") == ["はい。分かりました。"]
    assert split_sentences("本当ですか？すごいですね！") == \
        ["本当ですか？", "すごいですね！"]
    assert split_sentences("区切りなしの文") == ["区切りなしの文"]
    assert split_sentences("  ") == []

    # 文単位投稿: 2文の返答は2回に分けて順次POSTされる
    cfg4 = Config.__new__(Config)
    cfg4.ha_base_url = HA_BASE_URL
    cfg4.reply_provider = "muse"
    cfg4.muse_reply_timeout = 5.0
    cfg4.poll_interval = 0.5
    cfg4.idle_poll_interval = 5.0
    with tempfile.TemporaryDirectory() as td:
        queue4 = MuseQueue(Path(td) / "muse_queue")
        worker4 = HybridWorker(cfg4, client=FakeClient(),
                               muse_queue=queue4,
                               state_path=Path(td) / "voice_state.json")
        worker4.tts_engine = FakeTts()
        worker4.stt_engine = FakeStt("天気は？")
        worker4.active = True
        (queue4.replies_dir).mkdir(parents=True, exist_ok=True)
        # 開始前からある古い返答は採用されない
        (queue4.replies_dir / "9.txt").write_text(
            "古い返答です。", encoding="utf-8")
        (queue4.replies_dir / "9.part").write_text(
            "古い途中返答です。", encoding="utf-8")
        (queue4.replies_dir / "9.seen").write_text("")
        def reply4_side():
            for _ in range(100):
                if (queue4.requests_dir / "9.json").is_file():
                    break
                time.sleep(0.05)
            tmp = queue4.replies_dir / "9.tmp"
            tmp.write_text(
                "晴れの予報です。洗濯物がよく乾きますよ。",
                encoding="utf-8")
            tmp.replace(queue4.replies_dir / "9.txt")  # 原子的rename
        import threading as _threading4
        _t4 = _threading4.Thread(target=reply4_side, daemon=True)
        _t4.start()
        worker4.handle_utterance({"id": 9, "name": "tester",
                                  "seconds": 1.0})
        _t4.join(timeout=5)
        assert worker4.client.replies == [
            ("晴れの予報です。", 9),
            ("洗濯物がよく乾きますよ。", 9),
        ], worker4.client.replies

    # ストリーミング返答: .part追記で完結文から順次投稿、書きかけは保留
    assert extract_complete_sentences("晴れです。洗濯") == \
        (["晴れです。"], 5)
    assert extract_complete_sentences("書きかけ") == ([], 0)
    assert extract_complete_sentences("彼は「行く。」") == ([], 0)
    assert extract_complete_sentences("彼は「行く。」と言いました。次") == \
        (["彼は「行く。」と言いました。"], 14)

    def wait_until(predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def make_muse_worker(td, timeout=5.0, filler_delay=1.0):
        queue = MuseQueue(Path(td) / "muse_queue")
        cfg = Config.__new__(Config)
        cfg.ha_base_url = HA_BASE_URL
        cfg.reply_provider = "muse"
        cfg.muse_reply_timeout = timeout
        cfg.poll_interval = 0.5
        cfg.idle_poll_interval = 5.0
        cfg.filler_enabled = True
        cfg.filler_delay = filler_delay
        cfg.reply_delivery = "audio"  # 音声配送経路のテスト
        worker = HybridWorker(cfg, client=FakeClient(), muse_queue=queue,
                              state_path=Path(td) / "voice_state.json")
        worker.tts_engine = FakeTts()
        worker.stt_engine = FakeStt("天気は？")
        worker.active = True
        worker.filler_dir = Path(td) / "fillers"
        return worker, queue

    with tempfile.TemporaryDirectory() as td:
        worker5, queue5 = make_muse_worker(td)
        # 古い.partも掃除される
        queue5.replies_dir.mkdir(parents=True)
        (queue5.replies_dir / "old.part").write_text("old")
        old_time = time.time() - MUSE_QUEUE_STALE_SECONDS - 60
        os.utime(queue5.replies_dir / "old.part", (old_time, old_time))
        queue5.cleanup_old()
        assert not list(queue5.replies_dir.glob("*"))

        def streaming_side():
            assert wait_until(
                lambda: (queue5.requests_dir / "20.json").is_file())
            part = queue5.replies_dir / "20.part"
            part.write_text("晴れの予報です。", encoding="utf-8")
            # 1文目が.txt完成前に投稿される
            assert wait_until(
                lambda: len(worker5.client.replies) == 1)
            with part.open("a", encoding="utf-8") as f:
                f.write("洗濯物が")
            time.sleep(0.3)
            # 書きかけ文は投稿されない
            assert len(worker5.client.replies) == 1
            with part.open("a", encoding="utf-8") as f:
                f.write("よく乾きますよ。")
            part.replace(queue5.replies_dir / "20.txt")

        thread = threading.Thread(target=streaming_side)
        thread.start()
        worker5.handle_utterance({"id": 20, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker5.client.replies == [
            ("晴れの予報です。", 20),
            ("洗濯物がよく乾きますよ。", 20),
        ], worker5.client.replies
        assert not list(queue5.requests_dir.glob("*"))
        assert not list(queue5.replies_dir.glob("*"))

    # 相槌: 待ちが閾値を超えたら1回だけ、即返答・1文目先行時は出ない
    with tempfile.TemporaryDirectory() as td:
        worker6, queue6 = make_muse_worker(td, filler_delay=0.3)
        worker6.prepare_fillers()
        assert len(worker6.fillers) == len(FILLER_TEXTS)
        assert all(path.is_file() for _, path in worker6.fillers)
        # キャッシュ再利用 (再合成しない)
        cached = list(worker6.fillers)
        worker6.fillers = []
        worker6.prepare_fillers()
        assert worker6.fillers == cached

        def slow_side():
            assert wait_until(
                lambda: (queue6.requests_dir / "21.json").is_file())
            time.sleep(0.9)
            (queue6.replies_dir / "21.txt").write_text(
                "遅くなりました。", encoding="utf-8")

        thread = threading.Thread(target=slow_side)
        thread.start()
        worker6.handle_utterance({"id": 21, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(worker6.client.replies) == 2, worker6.client.replies
        assert worker6.client.replies[0][0] in FILLER_TEXTS
        assert worker6.client.replies[1] == ("遅くなりました。", 21)

        # 即返答では相槌が出ない
        def fast_side():
            assert wait_until(
                lambda: (queue6.requests_dir / "22.json").is_file())
            (queue6.replies_dir / "22.txt").write_text(
                "すぐ答えます。", encoding="utf-8")

        thread = threading.Thread(target=fast_side)
        thread.start()
        worker6.handle_utterance({"id": 22, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker6.client.replies[2:] == [("すぐ答えます。", 22)]

        # 1文目が早く届けば、全文が遅くても相槌は出ない
        def early_sentence_side():
            assert wait_until(
                lambda: (queue6.requests_dir / "23.json").is_file())
            part = queue6.replies_dir / "23.part"
            part.write_text("まず結論です。", encoding="utf-8")
            time.sleep(0.8)
            with part.open("a", encoding="utf-8") as f:
                f.write("理由は後ほど。")
            part.replace(queue6.replies_dir / "23.txt")

        thread = threading.Thread(target=early_sentence_side)
        thread.start()
        worker6.handle_utterance({"id": 23, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker6.client.replies[3:] == [
            ("まず結論です。", 23), ("理由は後ほど。", 23)]

        # 途中まで投稿済みのタイムアウトでは定型文を重ねない
        worker6.cfg.muse_reply_timeout = 0.6

        def partial_side():
            assert wait_until(
                lambda: (queue6.requests_dir / "24.json").is_file())
            (queue6.replies_dir / "24.part").write_text(
                "途中まで話します。", encoding="utf-8")

        thread = threading.Thread(target=partial_side)
        thread.start()
        worker6.handle_utterance({"id": 24, "name": "tester",
                                  "seconds": 1.0})
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker6.client.replies[5:] == [("途中まで話します。", 24)]
        assert not list(queue6.requests_dir.glob("*"))
        assert not list(queue6.replies_dir.glob("*"))

    # chibi: 挨拶はSTTロード前に投稿され、相槌・挨拶の事前合成はしない
    with tempfile.TemporaryDirectory() as td:
        cfg_c = Config.__new__(Config)
        cfg_c.ha_base_url = HA_BASE_URL
        cfg_c.reply_provider = "echo"
        cfg_c.muse_reply_timeout = 90.0
        cfg_c.poll_interval = 0.5
        cfg_c.idle_poll_interval = 5.0
        cfg_c.engine_hold_seconds = 0
        cfg_c.stt_engine = "sensevoice"
        cfg_c.whisper_model = "small"
        cfg_c.whisper_dir = ""
        cfg_c.sensevoice_dir = ""
        cfg_c.tts_engine = "chibi"
        cfg_c.tts_voice = ""
        cfg_c.chibi_voice = "mio"
        cfg_c.chibi_model_dir = ""
        cfg_c.irodori_model = ""
        cfg_c.irodori_voice_file = ""
        cfg_c.irodori_threads = 0
        cfg_c.irodori_precision = "int8"
        cfg_c.filler_enabled = True
        loads_c = {"stt": 0, "tts": 0}
        worker_c = HybridWorker(cfg_c, client=FakeClient(),
                                state_path=Path(td) / "voice_state.json")
        worker_c.filler_dir = Path(td) / "fillers"
        def fake_stt_loader_c(*args):
            loads_c["stt"] += 1
            return FakeStt("こんにちは")
        def fake_tts_loader_c(*args):
            loads_c["tts"] += 1
            assert args[6] == "mio"  # chibi_voiceが渡る
            return FakeTts()
        worker_c.stt_loader = fake_stt_loader_c
        worker_c.tts_loader = fake_tts_loader_c
        loads_at_greeting_c = []
        orig_post_c = worker_c.client.post_reply
        def recording_post_c(wav_path, text, in_reply_to, **kwargs):
            loads_at_greeting_c.append((text, dict(loads_c)))
            return orig_post_c(wav_path, text, in_reply_to, **kwargs)
        worker_c.client.post_reply = recording_post_c
        worker_c.handle_event({"id": 1, "type": "joined"})
        # 挨拶投稿時点ではTTSのみロード済みでSTTは未ロード
        assert loads_at_greeting_c[-1] == (GREETING, {"stt": 0, "tts": 1})
        assert loads_c == {"stt": 1, "tts": 1}
        assert worker_c.active is True
        # 事前合成キャッシュは作らない
        assert worker_c.prepare_fillers() == 0.0
        assert worker_c.prepare_greetings() == 0.0
        assert worker_c.fillers == []
        assert not worker_c.filler_dir.exists()
        # 相槌はその場で合成して投稿する
        assert worker_c._post_filler(1) is True
        assert worker_c.client.replies[-1][0] in FILLER_TEXTS

    # デバイス跨ぎ移動: /tmp (tmpfs) から別ディレクトリへ移せる
    # dstはworkspace配下 (/tmp=tmpfsとは別デバイスの実環境を再現)
    move_test_dir = BASE_DIR / ".selftest-move"
    try:
        src = Path(tempfile.mkstemp(suffix=".opus")[1])
        src.write_bytes(b"OggSfake")
        dst = move_test_dir / "sub" / "filler.opus"
        move_file_into_place(src, dst)
        assert dst.read_bytes() == b"OggSfake"
        assert not src.exists()
        assert not list(dst.parent.glob("*.tmp"))
    finally:
        shutil.rmtree(move_test_dir, ignore_errors=True)

    # keep-alive: 同じ接続を再利用し、切断時は再接続してリトライする
    class FakeResponse:
        def __init__(self, status=200, body=b"{}"):
            self.status = status
            self._body = body
            self.will_close = False

        def read(self, amt=None):
            if amt is None:
                body, self._body = self._body, b""
                return body
            body, self._body = self._body[:amt], self._body[amt:]
            return body

        def getheader(self, name):
            return None

    class FakeConn:
        def __init__(self, fail_first=False):
            self.requests = []
            self.timeout = None
            self.sock = None
            self.fail_first = fail_first

        def request(self, method, path, body=None, headers=None):
            if self.fail_first:
                self.fail_first = False
                raise http.client.RemoteDisconnected("closed")
            self.requests.append((method, path, headers))

        def getresponse(self):
            return FakeResponse(200, b'{"status": "ok"}')

        def close(self):
            pass

    # HAトークン方式は dynamic_credentials 無しで構築できる
    client = HaVoiceBridge("https://ha.example.invalid",
                           token="ha-test-token-0123456789abcdef")
    client._conn = FakeConn()
    connects = {"n": 0}

    def fake_connect():
        connects["n"] += 1
        return FakeConn()

    client._connect = fake_connect
    assert client._request("GET", "/api/voice_bridge/health")[0] == 200
    assert client._request("GET", "/api/voice_bridge/health")[0] == 200
    assert connects["n"] == 0  # 接続を再利用 (張り直さない)
    assert len(client._conn.requests) == 2
    client._conn = FakeConn(fail_first=True)
    assert client._request("GET", "/api/voice_bridge/health")[0] == 200
    assert connects["n"] == 1  # 切断時は再接続して1回リトライ

    # ロングポーリング: wait付きで取得し、旧統合の400ではフォールバック
    class LongPollConn(FakeConn):
        def __init__(self):
            super().__init__()
            self.paths = []

        def request(self, method, path, body=None, headers=None):
            self.paths.append(path)

        def getresponse(self):
            if "wait=" in self.paths[-1]:
                return FakeResponse(400, b"bad request")
            return FakeResponse(
                200, b'{"utterances": [], "latest_id": 7}')

    client._conn = LongPollConn()
    items, latest = client.fetch_utterances(after=3, wait=25)
    assert items == [] and latest == 7
    assert client.long_poll_retry_at > time.monotonic()  # 60秒間waitなし
    assert "wait=25" in client._conn.paths[0]
    assert "wait=" not in client._conn.paths[1]

    # bridge_mode: 既定ha / relay切替 / 不正値はha。relayではHA即答無効
    saved_loader = globals()["load_config_file"]
    saved_env = {k: os.environ.pop(k, None) for k in (
        "BRIDGE_MODE", "RELAY_BASE_URL", "RELAY_BRIDGE_TOKEN", "RELAY_TOKEN")}
    try:
        globals()["load_config_file"] = lambda: {}
        assert Config().bridge_mode == "ha"
        globals()["load_config_file"] = lambda: {
            "bridge_mode": "relay",
            "relay_base_url": "http://127.0.0.1:8765",
            "relay_token": "relay-test-token-0123456789",
            "ha_quick_answers_enabled": True,
        }
        cfg_relay = Config()
        assert cfg_relay.bridge_mode == "relay"
        assert cfg_relay.ha_quick_answers_enabled is False
        relay_client = make_bridge_client(cfg_relay)
        assert isinstance(relay_client, RelayVoiceBridge)
        assert not hasattr(relay_client, "get_state")
        globals()["load_config_file"] = lambda: {"bridge_mode": "bogus"}
        assert Config().bridge_mode == "ha"
        # トークン無し・URL不正は生成時に明示エラー (ログに秘密は出ない)
        for bad_url, bad_token in (("http://127.0.0.1:8765", ""),
                                   ("not-a-url", "x" * 20)):
            try:
                RelayVoiceBridge(bad_url, bad_token)
                raise AssertionError("不正なrelay設定が通ってしまった")
            except ValueError:
                pass
        # relayクライアントの認証ヘッダーと一覧取得 (フェイク接続)
        class RelayConn(FakeConn):
            def request(self, method, path, body=None, headers=None):
                self.requests.append((method, path, headers))

            def getresponse(self):
                return FakeResponse(
                    200, b'{"events": [{"id": 8, "type": "joined"}],'
                    b' "latest_id": 8}')

        relay_client._conn = RelayConn()
        items, latest = relay_client.fetch_events(after=3)
        assert [i["id"] for i in items] == [8] and latest == 8
        _method, _path, _headers = relay_client._conn.requests[0]
        assert _path == "/api/voice_bridge/events?after=3"
        assert _headers["Authorization"] == \
            "Bearer relay-test-token-0123456789"
    finally:
        globals()["load_config_file"] = saved_loader
        for key, value in saved_env.items():
            if value is not None:
                os.environ[key] = value

    # 誤認識補正: 辞書置換のみ。長いキー優先、文脈依存は置換しない
    assert apply_corrections("明日の天キは？", {"天キ": "天気"}) == \
        "明日の天気は？"
    assert apply_corrections("明日の勉強は？", {"天キ": "天気"}) == \
        "明日の勉強は？"
    assert apply_corrections("天キ予報", {"天": "空", "天キ": "天気"}) == \
        "天気予報"
    assert apply_corrections("そのまま", {}) == "そのまま"

    # 会話履歴: 追記・直近20往復への切り詰め・記録失敗でも例外なし
    with tempfile.TemporaryDirectory() as td:
        history_path = Path(td) / "history.jsonl"
        for i in range(25):
            append_history(history_path, "tester", f"発話{i}", f"返答{i}")
        lines = history_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == HISTORY_MAX_TURNS == 20
        first = json.loads(lines[0])
        assert first["text"] == "発話5" and first["reply"] == "返答5"
        assert first["speaker"] == "tester" and first["ts"]
        assert "text_raw" not in first
        append_history(history_path, "tester", "明日の天気は？",
                       "晴れです。", text_raw="明日の天キは？")
        last = json.loads(
            history_path.read_text(encoding="utf-8").splitlines()[-1])
        assert last["text_raw"] == "明日の天キは？"
        # 記録先がディレクトリでも例外を出さない (会話を止めない)
        append_history(Path(td), "tester", "発話", "返答")

        # echoモードでも補正後の発話と返答が履歴に残る
        cfg5 = Config.__new__(Config)
        cfg5.ha_base_url = HA_BASE_URL
        cfg5.reply_provider = "echo"
        cfg5.muse_reply_timeout = 90.0
        cfg5.poll_interval = 0.5
        cfg5.idle_poll_interval = 5.0
        cfg5.corrections = {"天キ": "天気"}
        worker7 = HybridWorker(cfg5, client=FakeClient(),
                               state_path=Path(td) / "voice_state.json",
                               history_path=history_path)
        worker7.tts_engine = FakeTts()
        worker7.stt_engine = FakeStt("明日の天キは？")
        worker7.active = True
        worker7.handle_utterance({"id": 30, "name": "tester",
                                  "seconds": 1.0})
        assert worker7.client.replies == [
            ("「明日の天気は？」と聞こえました。", 30)]
        last = json.loads(
            history_path.read_text(encoding="utf-8").splitlines()[-1])
        assert last["text"] == "明日の天気は？"
        assert last["text_raw"] == "明日の天キは？"
        assert last["reply"] == "「明日の天気は？」と聞こえました。"

    # 音量正規化: 小さい音は目標RMSへ、大きい音はピーク天井で制限、
    # 無音・wav以外は対象外
    with tempfile.TemporaryDirectory() as td:
        def make_wav(name, amplitude, rate=48000):
            path = Path(td) / name
            frames = b"".join(
                int(amplitude).to_bytes(2, "little", signed=True)
                + int(-amplitude).to_bytes(2, "little", signed=True)
                for _ in range(rate // 2))
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
                w.writeframes(frames)
            return path

        def wav_rms_peak(path):
            with wave.open(str(path), "rb") as w:
                frames = w.readframes(w.getnframes())
            return audioop.rms(frames, 2), audioop.max(frames, 2)

        quiet = make_wav("quiet.wav", 1000)
        gain = normalize_wav_volume(quiet, -18.0)
        assert gain is not None and gain > 3.0
        rms, peak = wav_rms_peak(quiet)
        target = 32767 * 10 ** (-18 / 20)
        assert abs(rms - target) / target < 0.05, (rms, target)
        assert peak <= VOLUME_PEAK_CEILING * 32767 + 1
        loud = make_wav("loud.wav", 32000)
        gain = normalize_wav_volume(loud, -18.0)
        assert gain is not None and gain < 0.2
        rms, peak = wav_rms_peak(loud)
        assert abs(rms - target) / target < 0.05, (rms, target)
        assert peak <= VOLUME_PEAK_CEILING * 32767 + 1
        # ピークが天井に近い波形はRMS目標より天井が優先 (クリッピング防止)
        spiky = Path(td) / "spiky.wav"
        frames = (30000).to_bytes(2, "little", signed=True) * 100 \
            + (500).to_bytes(2, "little", signed=True) * 47900
        with wave.open(str(spiky), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(frames)
        normalize_wav_volume(spiky, -6.0)
        _, peak = wav_rms_peak(spiky)
        assert peak <= VOLUME_PEAK_CEILING * 32767 + 1, peak
        silent = make_wav("silent.wav", 0)
        assert normalize_wav_volume(silent, -18.0) is None
        mp3 = Path(td) / "reply.mp3"
        mp3.write_bytes(b"ID3fake")
        assert normalize_wav_volume(mp3, -18.0) is None
        # 既定設定: 有効・目標-18dBFS、configで無効化・変更できる
        globals()["load_config_file"] = lambda: {}
        assert Config().volume_normalize_enabled is True
        assert Config().volume_target_rms_dbfs == -18.0
        globals()["load_config_file"] = lambda: {
            "volume_normalize_enabled": False,
            "volume_target_rms_dbfs": -12}
        assert Config().volume_normalize_enabled is False
        assert Config().volume_target_rms_dbfs == -12.0
        globals()["load_config_file"] = saved_loader

    # 再再生判定: 定型のみ。長い文・別の依頼は対象外
    for phrase in ("もう一度言って", "もう一回", "もう一度お願いします。",
                   "すみません、もう一度言ってください",
                   "聞き取れなかったのでもう一度言って", "リピートして"):
        assert is_replay_request(phrase), phrase
    for phrase in ("もう一度天気を調べて", "もう一回旅行に行きたい",
                   "言って", ""):
        assert not is_replay_request(phrase), phrase

    # 話者別挨拶: 名前があれば呼びかけ、無ければ従来どおり
    assert generate_reply("join", "太郎", "") == \
        "太郎さん、聞こえています。話しかけてください。"
    assert generate_reply("join", "太郎、花子", "") == \
        "太郎さん、花子さん、聞こえています。話しかけてください。"
    assert generate_reply("join", "", "") == GREETING
    assert event_speaker_names(
        {"payload": {"names": ["太郎", "花子", "太郎"]}}) == \
        ["太郎", "花子"]
    assert event_speaker_names({"payload": {"name": "太郎"}}) == ["太郎"]
    assert event_speaker_names({"type": "joined"}) == []
    assert event_speaker_names({"payload": "bad"}) == []

    # 再再生: 直前返答を再合成せず再投稿。直前が無ければ通常返答。
    # joinedの名前付き挨拶も再再生対象になる
    with tempfile.TemporaryDirectory() as td:
        cfg6 = Config.__new__(Config)
        cfg6.ha_base_url = HA_BASE_URL
        cfg6.reply_provider = "echo"
        cfg6.muse_reply_timeout = 90.0
        cfg6.poll_interval = 0.5
        cfg6.idle_poll_interval = 5.0
        synth_calls = {"n": 0}

        class CountingTts(FakeTts):
            def synthesize(self, text):
                synth_calls["n"] += 1
                return super().synthesize(text)

        worker8 = HybridWorker(cfg6, client=FakeClient(),
                               state_path=Path(td) / "voice_state.json",
                               history_path=Path(td) / "history.jsonl")
        worker8.filler_dir = Path(td) / "fillers"
        worker8.tts_engine = CountingTts()
        worker8.stt_engine = FakeStt("もう一度言って")
        worker8.active = True
        # 直前返答が無い間は通常の復唱返答になる
        worker8.handle_utterance({"id": 40, "name": "tester",
                                  "seconds": 1.0})
        assert worker8.client.replies == [
            ("「もう一度言って」と聞こえました。", 40)]
        assert synth_calls["n"] == 1
        # 次の「もう一度言って」で直前返答が再合成なしで再投稿される
        worker8.handle_utterance({"id": 41, "name": "tester",
                                  "seconds": 1.0})
        assert worker8.client.replies[-1] == (
            "「もう一度言って」と聞こえました。", 41)
        assert synth_calls["n"] == 1  # 再合成していない
        # 名前付きjoined挨拶
        worker8.handle_event({"id": 42, "type": "joined",
                              "payload": {"names": ["太郎"]}})
        assert worker8.client.replies[-1] == (
            "太郎さん、聞こえています。話しかけてください。", 42)
        # 挨拶も再再生できる
        worker8.handle_utterance({"id": 43, "name": "tester",
                                  "seconds": 1.0})
        assert worker8.client.replies[-1] == (
            "太郎さん、聞こえています。話しかけてください。", 43)
        assert synth_calls["n"] == 2

    # --- レビュー修正分の確認 ---
    # 設定値検証: nan/inf/範囲外は既定・clamp、許可リスト・認証設定
    saved_loader = globals()["load_config_file"]
    saved_env2 = {k: os.environ.pop(k, None) for k in (
        "HA_BASE_URL", "HA_TOKEN", "HOME_ASSISTANT_TOKEN", "HA_AUTH_MODE",
        "ALLOWED_SPEAKERS", "ALLOW_BOTS", "BRIDGE_MODE")}
    try:
        globals()["load_config_file"] = lambda: {
            "hybrid_poll_interval_seconds": "nan",
            "muse_reply_timeout_seconds": "inf",
            "engine_hold_seconds": 999999,
            "irodori_threads": 999,
            "max_reply_chars": 5,
            "allowed_speakers": ["alice", "12345"],
            "ha_base_url": "https://ha.example.invalid",
            "ha_token": "ha-test-token-0123456789abcdef",
        }
        cfg_v = Config()
        assert cfg_v.poll_interval == 0.5
        assert cfg_v.muse_reply_timeout == 30.0
        assert cfg_v.engine_hold_seconds == 86400.0
        assert cfg_v.irodori_threads == 64
        assert cfg_v.max_reply_chars == 100
        assert cfg_v.allowed_speakers == ["alice", "12345"]
        assert cfg_v.allow_bots is False
        assert isinstance(make_bridge_client(cfg_v), HaVoiceBridge)
        globals()["load_config_file"] = lambda: {}
        assert Config().ha_base_url == ""  # 特定環境の既定値なし
        assert Config().allowed_speakers == []
    finally:
        globals()["load_config_file"] = saved_loader
        for key, value in saved_env2.items():
            if value is not None:
                os.environ[key] = value

    # 発話者許可リストとBot除外
    class _CfgAllow:
        allowed_speakers = ["alice", "12345"]
        allow_bots = False
    assert speaker_allowed(_CfgAllow, {"name": "alice"})[0]
    assert speaker_allowed(_CfgAllow, {"name": "bob", "user_id": 12345})[0]
    assert not speaker_allowed(_CfgAllow, {"name": "bob"})[0]
    assert not speaker_allowed(_CfgAllow, {"name": "alice", "bot": True})[0]
    assert not speaker_allowed(_CfgAllow, {})[0]  # 不明は拒否
    class _CfgOpen:
        allowed_speakers = []
        allow_bots = False
    assert speaker_allowed(_CfgOpen, {"name": "anyone"})[0]
    assert not speaker_allowed(_CfgOpen, {"name": "x", "is_bot": True})[0]

    # ログの内容抑制: 既定はメタ情報のみ、debug_log_content で全文
    import contextlib
    import io as _io
    saved_debug = globals()["DEBUG_LOG_CONTENT"]
    try:
        globals()["DEBUG_LOG_CONTENT"] = False
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            content_log("話者名と文字起こし全文")
            log("メタ情報のみ")
        assert "話者名と文字起こし全文" not in buf.getvalue()
        assert "メタ情報のみ" in buf.getvalue()
        globals()["DEBUG_LOG_CONTENT"] = True
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            content_log("話者名と文字起こし全文")
        assert "話者名と文字起こし全文" in buf.getvalue()
        # 定型即答のログにも既定で発話・返答全文が出ない
        globals()["DEBUG_LOG_CONTENT"] = False
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert fixed_answer("もしもし") is not None
        assert "もしもし" not in buf.getvalue()
        assert "聞こえています" not in buf.getvalue()
    finally:
        globals()["DEBUG_LOG_CONTENT"] = saved_debug
    # Config の既定は debug_log_content=False
    saved_loader2 = globals()["load_config_file"]
    saved_env3 = os.environ.pop("DEBUG_LOG_CONTENT", None)
    try:
        globals()["load_config_file"] = lambda: {}
        assert Config().debug_log_content is False
        globals()["load_config_file"] = lambda: {"debug_log_content": True}
        assert Config().debug_log_content is True
    finally:
        globals()["load_config_file"] = saved_loader2
        globals()["DEBUG_LOG_CONTENT"] = saved_debug
        if saved_env3 is not None:
            os.environ["DEBUG_LOG_CONTENT"] = saved_env3

    # Museキュー定期掃除: 古い遅延返答だけ消し、新しいものは残す
    with tempfile.TemporaryDirectory() as td:
        queue_s = MuseQueue(Path(td) / "muse_queue")
        queue_s.requests_dir.mkdir(parents=True)
        queue_s.replies_dir.mkdir(parents=True)
        old_reply = queue_s.replies_dir / "1.txt"
        old_reply.write_text("遅延返答", encoding="utf-8")
        new_reply = queue_s.replies_dir / "2.txt"
        new_reply.write_text("処理中かも", encoding="utf-8")
        old_req = queue_s.requests_dir / "1.json"
        old_req.write_text("{}", encoding="utf-8")
        claim = queue_s.requests_dir / "1.json.claim"
        claim.mkdir()
        past = time.time() - 7200
        for path in (old_reply, old_req, claim):
            os.utime(path, (past, past))
        assert queue_s.cleanup_stale(max_age_seconds=3600) == 3
        assert not old_reply.exists() and not old_req.exists()
        assert not claim.exists()
        assert new_reply.exists()
        assert queue_s.cleanup_stale(max_age_seconds=3600) == 0

    # relayトークン強度・URL検証
    for bad in ("", "short", "change-me-please-123456", "has space in token!!",
                "日本語トークンですこれは長いです"):
        try:
            validate_relay_token(bad)
            raise AssertionError(f"弱いrelayトークンが通った: {bad!r}")
        except ValueError:
            pass
    assert validate_relay_token("a" * 32) == "a" * 32
    for bad_url in ("", "not-a-url", "ftp://example.com",
                    "https://user:pass@example.com", "https://example.com/?x=1"):
        try:
            validate_bridge_url(bad_url, "test_url")
            raise AssertionError(f"不正URLが通った: {bad_url!r}")
        except ValueError:
            pass

    # HTTP応答サイズ上限と冪等キー付きPOSTの切断リトライ
    class BigResponse(FakeResponse):
        def getheader(self, name):
            return str(MAX_HTTP_RESPONSE_BYTES + 1)
    try:
        read_response_body(BigResponse(200, b"x"))
        raise AssertionError("上限超過応答が通った")
    except ValueError:
        pass
    assert read_response_body(FakeResponse(200, b"hello")) == b"hello"
    # slow drip: read1 で1バイトずつ返る相手でも全体期限で止まる。
    # read() (全部揃うまでブロック) を使っていないことと、
    # ソケットタイムアウトが残り時間以下に縮むことも確認する。
    class DripResponse(FakeResponse):
        def read(self, amt=None):
            raise AssertionError("read() は使わない (slow drip で固まる)")
        def read1(self, amt=None):
            time.sleep(0.02)
            return b"x"
    class FakeSock:
        def __init__(self):
            self.timeouts = []
        def settimeout(self, value):
            self.timeouts.append(value)
    drip_sock = FakeSock()
    drip_started = time.monotonic()
    try:
        read_response_body(DripResponse(200, b""),
                           deadline_seconds=0.1, sock=drip_sock,
                           read_timeout=30)
        raise AssertionError("slow drip が期限で止まらなかった")
    except ValueError:
        pass
    assert time.monotonic() - drip_started < 1.0
    assert drip_sock.timeouts and max(drip_sock.timeouts) <= 0.1
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "r.wav"
        wav_path.write_bytes(b"RIFFfake")
        body, _ctype = build_reply_multipart(
            wav_path, "こんにちは", 7, idempotency_key="key-123")
        assert b'idempotency_key' in body and b"key-123" in body
        relay_c = RelayVoiceBridge(
            "http://127.0.0.1:8765", "relay-test-token-0123456789")
        class FlakyConn(FakeConn):
            def __init__(self):
                super().__init__(fail_first=True)
        relay_c._conn = FlakyConn()
        relay_connects = {"n": 0}
        def relay_fake_connect():
            relay_connects["n"] += 1
            return FakeConn()
        relay_c._connect = relay_fake_connect
        assert relay_c.post_reply(wav_path, "こんにちは", 7) is True
        assert relay_connects["n"] == 1  # 冪等キー付きなので再送可
        _m, _p, _h = relay_c._conn.requests[0]
        assert _h.get("Idempotency-Key")
        # 冪等でないPOSTは切断時に再送しない
        relay_c._conn = FlakyConn()
        try:
            relay_c._request("POST", "/api/voice_bridge/reply", data=b"x")
            raise AssertionError("非冪等POSTが再送された")
        except http.client.HTTPException:
            pass

    # ファイルキュー: 不正UTF-8でも落ちず、返答上限で切り詰める
    with tempfile.TemporaryDirectory() as td:
        queue_u = MuseQueue(Path(td) / "muse_queue")
        def bad_utf8_side():
            for _ in range(100):
                if (queue_u.requests_dir / "60.json").is_file():
                    break
                time.sleep(0.05)
            tmp = queue_u.replies_dir / "60.tmp"
            tmp.write_bytes(b"\xff\xfe" + "答えです。".encode("utf-8"))
            tmp.replace(queue_u.replies_dir / "60.txt")
        import threading as _th_u
        _tu = _th_u.Thread(target=bad_utf8_side, daemon=True)
        _tu.start()
        reply_u, _w, _n = queue_u.request_reply(60, "tester", "質問", 5.0)
        _tu.join(timeout=5)
        assert reply_u and "答えです。" in reply_u
        # ID衝突回避
        assert MuseQueue._safe_id("a/b") != MuseQueue._safe_id("a_b")
        assert MuseQueue._safe_id(42) == "42"

    # 失敗再試行: ダウンロード失敗→再試行で成功、処理済みは成功後のみ
    with tempfile.TemporaryDirectory() as td:
        cfg_r = Config.__new__(Config)
        cfg_r.ha_base_url = ""
        cfg_r.reply_provider = "echo"
        cfg_r.muse_reply_timeout = 5.0
        cfg_r.poll_interval = 0.5
        cfg_r.idle_poll_interval = 5.0
        cfg_r.engine_hold_seconds = 0
        cfg_r.max_processing_attempts = 3
        cfg_r.retry_backoff_seconds = 0
        class FlakyClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.fail_downloads = 1
                self.event_queue = []
                self.utterance_queue = []
            def download_utterance(self, uid):
                if self.fail_downloads:
                    self.fail_downloads -= 1
                    raise RuntimeError("download failed")
                return super().download_utterance(uid)
            def fetch_events(self, after=None, wait=None):
                items, self.event_queue = self.event_queue, []
                return items, (items[-1]["id"] if items else after)
            def fetch_utterances(self, after=None, wait=None):
                items, self.utterance_queue = self.utterance_queue, []
                return items, (items[-1]["id"] if items else after)
        worker_r = HybridWorker(
            cfg_r, client=FlakyClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_r.tts_engine = FakeTts()
        worker_r.stt_engine = FakeStt("こんにちは")
        worker_r.active = True
        worker_r.client.utterance_queue = [
            {"id": 70, "name": "tester", "seconds": 1.0}]
        last_u, last_e = worker_r.poll_once(0, 0)
        assert worker_r.client.replies == []  # 失敗して再試行待ち
        assert "70" in worker_r._pending_utterances
        assert "70" not in worker_r.processed_utterances
        last_u, last_e = worker_r.poll_once(last_u, last_e)
        assert worker_r.client.replies == [
            ("「こんにちは」と聞こえました。", 70)]
        assert "70" in worker_r.processed_utterances
        assert not worker_r._pending_utterances

    # STTロード失敗からの復旧: 挨拶投稿済みでも再試行で挨拶を重ねず
    # アクティブ化する。部分ロードしたTTSは解放される
    with tempfile.TemporaryDirectory() as td:
        cfg_s = Config.__new__(Config)
        cfg_s.ha_base_url = ""
        cfg_s.reply_provider = "echo"
        cfg_s.muse_reply_timeout = 5.0
        cfg_s.poll_interval = 0.5
        cfg_s.idle_poll_interval = 5.0
        cfg_s.engine_hold_seconds = 0
        cfg_s.max_processing_attempts = 3
        cfg_s.retry_backoff_seconds = 0
        cfg_s.stt_engine = "sensevoice"
        cfg_s.whisper_model = "small"
        cfg_s.whisper_dir = ""
        cfg_s.sensevoice_dir = ""
        cfg_s.tts_engine = "chibi"
        cfg_s.tts_voice = ""
        cfg_s.chibi_voice = "mio"
        cfg_s.chibi_model_dir = ""
        cfg_s.irodori_model = ""
        cfg_s.irodori_voice_file = ""
        cfg_s.irodori_threads = 0
        cfg_s.irodori_precision = "int8"
        cfg_s.filler_enabled = True
        stt_attempts = {"n": 0}
        tts_closes = {"n": 0}
        class ClosableTts(FakeTts):
            def close(self):
                tts_closes["n"] += 1
        worker_s = HybridWorker(
            cfg_s, client=FlakyClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_s.filler_dir = Path(td) / "fillers"
        def flaky_stt_loader(*args):
            stt_attempts["n"] += 1
            if stt_attempts["n"] == 1:
                raise RuntimeError("STT load failed")
            return FakeStt("こんにちは")
        worker_s.stt_loader = flaky_stt_loader
        worker_s.tts_loader = lambda *args: ClosableTts()
        worker_s.client.event_queue = [{"id": 80, "type": "joined"}]
        last_u, last_e = worker_s.poll_once(0, 0)
        # 挨拶は1回投稿され、active=false のまま再試行待ち
        assert worker_s.client.replies == [(GREETING, 80)]
        assert worker_s.active is False
        assert "80" in worker_s._pending_events
        last_u, last_e = worker_s.poll_once(last_u, last_e)
        assert worker_s.active is True
        assert worker_s.client.replies == [(GREETING, 80)]  # 挨拶は1回だけ
        assert stt_attempts["n"] == 2
        worker_s.deactivate()
        assert worker_s.stt_engine is None and worker_s.tts_engine is None

    # 部分ロード解放: STT成功・TTS失敗でSTTも解放され参照が残らない
    with tempfile.TemporaryDirectory() as td:
        cfg_p = Config.__new__(Config)
        for key, value in vars(cfg_s).items():
            setattr(cfg_p, key, value)
        cfg_p.tts_engine = "irodori"
        cfg_p.reply_delivery = "audio"  # TTSロード失敗のテスト
        stt_closes = {"n": 0}
        class ClosableStt(FakeStt):
            def close(self):
                stt_closes["n"] += 1
        worker_p = HybridWorker(
            cfg_p, client=FakeClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_p.stt_loader = lambda *args: ClosableStt("x")
        def failing_tts_loader(*args):
            raise RuntimeError("TTS load failed")
        worker_p.tts_loader = failing_tts_loader
        try:
            worker_p.activate()
            raise AssertionError("activateが失敗しなかった")
        except RuntimeError:
            pass
        assert worker_p.stt_engine is None and worker_p.tts_engine is None
        assert stt_closes["n"] == 1
        assert worker_p.active is False

    # --- 再レビュー残指摘の修正確認 ---
    # 冪等キー: 同じ発話+用途+文位置+文では安定し、位置・用途・文で変わる
    key_a = make_idempotency_key(42, "reply", 1, "こんにちは。")
    assert key_a == make_idempotency_key(42, "reply", 1, "こんにちは。")
    assert key_a != make_idempotency_key(42, "reply", 2, "こんにちは。")
    assert key_a != make_idempotency_key(42, "greeting", 1, "こんにちは。")
    assert key_a != make_idempotency_key(43, "reply", 1, "こんにちは。")
    assert key_a != make_idempotency_key(42, "reply", 1, "さようなら。")
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "r.wav"
        wav_path.write_bytes(b"RIFFfake")
        body1, _ = build_reply_multipart(wav_path, "こんにちは", 7)
        body2, _ = build_reply_multipart(wav_path, "こんにちは", 7)
        default_key = make_idempotency_key(7, "reply", 0, "こんにちは")
        assert default_key.encode() in body1
        assert default_key.encode() in body2  # 呼び出しごとに変わらない

    # 投稿失敗後の再試行でも同じ冪等キーになる (重複再生防止)
    with tempfile.TemporaryDirectory() as td:
        class FlakyPostClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.fail_posts = 1

            def post_reply(self, wav_path, text, in_reply_to,
                           idempotency_key=None):
                self.idempotency_keys.append(idempotency_key)
                if self.fail_posts:
                    self.fail_posts -= 1
                    raise RuntimeError("post failed")
                self.replies.append((text, in_reply_to))
                return True

        cfg_k = Config.__new__(Config)
        for key, value in vars(cfg_s).items():
            setattr(cfg_k, key, value)
        worker_k = HybridWorker(
            cfg_k, client=FlakyPostClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_k.tts_engine = FakeTts()
        worker_k.stt_engine = FakeStt("こんにちは")
        worker_k.active = True
        try:
            worker_k.handle_utterance({"id": 90, "name": "tester"})
            raise AssertionError("投稿失敗が例外にならなかった")
        except RuntimeError:
            pass
        worker_k.handle_utterance({"id": 90, "name": "tester"})
        assert len(worker_k.client.idempotency_keys) == 2
        assert worker_k.client.idempotency_keys[0] == \
            worker_k.client.idempotency_keys[1]
        assert worker_k.client.replies == [
            ("「こんにちは」と聞こえました。", 90)]

    # キャッシュキー: 精度・返答形式・chibiモデル配置が変われば
    # 別キーになる (旧形式の挨拶・相槌キャッシュを再利用しない)
    cache_worker = HybridWorker.__new__(HybridWorker)
    cache_cfg = SimpleNamespace(
        tts_engine="irodori", irodori_model="m", irodori_voice_file="v",
        irodori_precision="int8", tts_voice="ja", chibi_voice="mio",
        chibi_model_dir="models/chibi", reply_format="auto",
        volume_normalize_enabled=True, volume_target_rms_dbfs=-18)
    cache_worker.cfg = cache_cfg
    base_cache_key = cache_worker._cache_key()
    for field, other in (("irodori_precision", "f32"),
                         ("reply_format", "wav"),
                         ("chibi_model_dir", "models/other")):
        original = getattr(cache_cfg, field)
        setattr(cache_cfg, field, other)
        assert cache_worker._cache_key() != base_cache_key, field
        setattr(cache_cfg, field, original)
    assert cache_worker._cache_key() == base_cache_key

    # run_hybrid.sh --check-deps: 設定で必須/任意が切り替わる
    # (任意依存の不足で起動を止めないための判定。不足の有無自体は
    # 環境依存なので、分類表示だけを確認する)
    run_script = Path(__file__).resolve().parent / "run_hybrid.sh"
    if run_script.is_file() and shutil.which("sh"):
        with tempfile.TemporaryDirectory() as td:
            script_copy = Path(td) / "run_hybrid.sh"
            script_copy.write_bytes(run_script.read_bytes())
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ("STT_ENGINE", "TTS_ENGINE",
                                      "CHIBI_MODEL_DIR", "REPLY_FORMAT")}
            (Path(td) / "config.json").write_text(json.dumps(
                {"stt_engine": "whisper", "tts_engine": "edge"}),
                encoding="utf-8")
            proc = subprocess.run(
                ["sh", str(script_copy), "--check-deps"],
                capture_output=True, text=True, timeout=60,
                env=clean_env)
            assert "必須: faster-whisper" in proc.stdout, proc.stdout
            assert "必須: edge-tts" in proc.stdout, proc.stdout
            assert "任意: sherpa-onnx" in proc.stdout, proc.stdout
            (Path(td) / "config.json").write_text(json.dumps(
                {"stt_engine": "sensevoice", "tts_engine": "chibi"}),
                encoding="utf-8")
            proc = subprocess.run(
                ["sh", str(script_copy), "--check-deps"],
                capture_output=True, text=True, timeout=60,
                env=clean_env)
            assert "必須: sherpa-onnx" in proc.stdout, proc.stdout
            assert "任意: faster-whisper" in proc.stdout, proc.stdout
            assert "任意: edge-tts" in proc.stdout, proc.stdout

    # 許可リスト設定時のjoinedは身元不明でもアクティブ化しない
    with tempfile.TemporaryDirectory() as td:
        cfg_a = Config.__new__(Config)
        for key, value in vars(cfg_s).items():
            setattr(cfg_a, key, value)
        cfg_a.allowed_speakers = ["alice"]
        worker_a = HybridWorker(
            cfg_a, client=FakeClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_a.filler_dir = Path(td) / "fillers"
        worker_a.tts_engine = FakeTts()
        worker_a.stt_engine = FakeStt("こんにちは")
        # 名前もIDも無いjoined / リスト外のjoinedは拒否 (fail-close)
        assert worker_a.handle_event({"id": 1, "type": "joined"}) is True
        assert worker_a.active is False
        assert worker_a.client.replies == []
        assert worker_a.handle_event(
            {"id": 2, "type": "joined",
             "payload": {"names": ["bob"]}}) is True
        assert worker_a.active is False
        assert worker_a.client.replies == []
        # リスト内のjoinedは従来どおり挨拶してアクティブ化
        assert worker_a.handle_event(
            {"id": 3, "type": "joined",
             "payload": {"names": ["alice"]}}) is True
        assert worker_a.active is True
        assert worker_a.client.replies[-1][1] == 3

    # ポーリング: アクティブ時はevents事前確認→発話wait(既定5)→
    # events事後確認の順で、退出済みなら発話待ちに入らない
    with tempfile.TemporaryDirectory() as td:
        class PollClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.calls = []
                self.event_queue = []
                self.utterance_queue = []
                self.event_latest = None
                self.utterance_latest = None

            def fetch_events(self, after=None, wait=None):
                self.calls.append(("events", after, wait))
                items, self.event_queue = self.event_queue, []
                latest = self.event_latest
                self.event_latest = None
                return items, (latest if latest is not None
                               else (items[-1]["id"] if items else after))

            def fetch_utterances(self, after=None, wait=None):
                self.calls.append(("utterances", after, wait))
                items, self.utterance_queue = self.utterance_queue, []
                latest = self.utterance_latest
                self.utterance_latest = None
                return items, (latest if latest is not None
                               else (items[-1]["id"] if items else after))

        cfg_w = Config.__new__(Config)
        for key, value in vars(cfg_s).items():
            setattr(cfg_w, key, value)
        cfg_w.utterance_long_poll_wait_seconds = 5.0
        worker_w = HybridWorker(
            cfg_w, client=PollClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        worker_w.filler_dir = Path(td) / "fillers"
        worker_w.tts_engine = FakeTts()
        worker_w.stt_engine = FakeStt("こんにちは")
        worker_w.active = True
        last_u, last_e = worker_w.poll_once(0, 0)
        assert worker_w.client.calls == [
            ("events", 0, None),
            ("utterances", 0, 5.0),
            ("events", 0, None)], worker_w.client.calls
        # 退出が事前確認で分かったら発話ロングポーリングに入らない
        worker_w.client.calls = []
        worker_w.client.event_queue = [{"id": 1, "type": "left"}]
        last_u, last_e = worker_w.poll_once(last_u, last_e)
        assert worker_w.active is False
        assert ("utterances", 0, 5.0) not in worker_w.client.calls
        assert last_e == 1

        # ID巻き戻り: 発話側はカーソル再同期+処理済み破棄で、
        # 新ID空間の同じIDが再び処理される
        worker_w.tts_engine = FakeTts()
        worker_w.stt_engine = FakeStt("こんにちは")
        worker_w.active = True
        worker_w.processed_utterances = {"5"}
        worker_w.client.utterance_latest = 3
        last_u, last_e = worker_w.poll_once(10, last_e)
        assert last_u == 3
        assert worker_w.processed_utterances == set()
        worker_w.client.utterance_queue = [
            {"id": 5, "name": "tester", "seconds": 1.0}]
        last_u, last_e = worker_w.poll_once(last_u, last_e)
        assert worker_w.client.replies[-1] == \
            ("「こんにちは」と聞こえました。", 5)
        # イベント側の巻き戻りではアイドルへ戻して再同期する
        worker_w.processed_events = {"9"}
        worker_w.client.event_latest = 2
        last_u, last_e = worker_w.poll_once(last_u, 9)
        assert last_e == 2
        assert worker_w.active is False
        assert worker_w.processed_events == set()

        # 1回の処理上限とlatestへの進み方 (ページングで飛ばさない)
        handled = []
        worker_w._handle_item = lambda kind, item: handled.append(item["id"])
        many = [{"id": i} for i in range(1, MAX_ITEMS_PER_POLL + 11)]
        assert worker_w._handle_items("utterance", many, 0, 999) == \
            MAX_ITEMS_PER_POLL
        assert len(handled) == MAX_ITEMS_PER_POLL
        assert worker_w._handle_items(
            "utterance", [{"id": 5}], 0, 99) == 5  # latestへ飛ばない
        assert worker_w._handle_items("utterance", [], 5, 99) == 99

    # 起動時初期取得: 例外でも落ちず、両方取れるまで再試行する
    with tempfile.TemporaryDirectory() as td:
        class FlakyInitialClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.utterance_calls = 0
                self.event_calls = 0

            def fetch_utterances(self, after=None, wait=None):
                self.utterance_calls += 1
                if self.utterance_calls <= 2:
                    raise RuntimeError("bridge down")
                return [], 7

            def fetch_events(self, after=None, wait=None):
                self.event_calls += 1
                if self.event_calls == 1:
                    raise RuntimeError("bridge down")
                return [], 9

        worker_i = HybridWorker(
            cfg_w, client=FlakyInitialClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json",
            history_path=Path(td) / "history.jsonl")
        _u, last_u, _e, last_e = worker_i._fetch_initial_state(
            sleep_seconds=0)
        assert (last_u, last_e) == (7, 9)
        # events失敗時は発話側も取り直す (片方だけの状態で進めない)
        assert worker_i.client.utterance_calls == 4
        assert worker_i.client.event_calls == 2

    # 一覧取得のHTTPエラーは空一覧と誤認せず例外になる
    relay_err = RelayVoiceBridge(
        "http://127.0.0.1:8765", "relay-test-token-0123456789")
    class ErrorConn(FakeConn):
        def request(self, method, path, body=None, headers=None):
            self.requests.append((method, path, headers))

        def getresponse(self):
            return FakeResponse(500, b"error")
    relay_err._conn = ErrorConn()
    try:
        relay_err.fetch_events(after=3)
        raise AssertionError("一覧取得エラーが例外にならなかった")
    except RuntimeError:
        pass

    # 入力上限: 名前/IDリスト、長時間wav、履歴の末尾読み、応答期限
    assert len(event_speaker_names(
        {"payload": {"names": [f"n{i}" for i in range(200)]}})) <= 50
    assert len(event_speaker_ids(
        {"payload": {"user_ids": [str(i) for i in range(200)]}})) <= 51
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(b"\x00\x10" * 8000 * 181)
    try:
        wav_bytes_to_pcm(buf.getvalue())
        raise AssertionError("長時間wavが通ってしまった")
    except ValueError:
        pass
    with tempfile.TemporaryDirectory() as td:
        history_path = Path(td) / "history.jsonl"
        history_path.write_text(
            "".join(json.dumps({"text": "x" * 100}) + "\n"
                    for _ in range(10000)), encoding="utf-8")
        assert history_path.stat().st_size > MAX_HISTORY_READ_BYTES
        append_history(history_path, "tester", "発話", "返答")
        lines = history_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == HISTORY_MAX_TURNS
        assert json.loads(lines[-1])["text"] == "発話"
    try:
        read_response_body(FakeResponse(200, b"hello"),
                           deadline_seconds=0)
        raise AssertionError("応答読み取り期限が効いていない")
    except ValueError:
        pass


    # --- 再々レビュー修正分の確認 ---
    # 許可リストマージ: env と config (文字列/リスト) が全て効く
    saved_allowed_env = os.environ.get("ALLOWED_SPEAKERS")
    os.environ["ALLOWED_SPEAKERS"] = "envname, 111"
    globals()["load_config_file"] = lambda: {
        "allowed_speakers": "configname,222",
        "allowed_user_ids": [333, "444"]}
    try:
        merged = Config().allowed_speakers
        assert merged == ["envname", "111", "configname", "222",
                          "333", "444"], merged
        globals()["load_config_file"] = lambda: {
            "allowed_speakers": ["a"], "allowed_user_ids": "555,666"}
        os.environ.pop("ALLOWED_SPEAKERS", None)
        assert Config().allowed_speakers == ["a", "555", "666"]
    finally:
        globals()["load_config_file"] = saved_loader
        if saved_allowed_env is None:
            os.environ.pop("ALLOWED_SPEAKERS", None)
        else:
            os.environ["ALLOWED_SPEAKERS"] = saved_allowed_env

    # 状態ファイル: active_changed_at は heartbeat で進まない
    with tempfile.TemporaryDirectory() as td:
        cfg_s = Config.__new__(Config)
        cfg_s.ha_base_url = HA_BASE_URL
        worker_s = HybridWorker(
            cfg_s, client=FakeClient(),
            muse_queue=MuseQueue(Path(td) / "muse_queue"),
            state_path=Path(td) / "voice_state.json")
        worker_s.active = True
        worker_s.write_state()
        state1 = json.loads(worker_s.state_path.read_text())
        assert state1["active"] is True and state1["active_changed_at"]
        worker_s.write_state()  # heartbeat相当
        state2 = json.loads(worker_s.state_path.read_text())
        assert state2["active_changed_at"] == state1["active_changed_at"]
        worker_s.active = False
        worker_s.write_state()
        state3 = json.loads(worker_s.state_path.read_text())
        assert state3["active"] is False
        assert state3["active_changed_at"] >= state1["active_changed_at"]

        # 挨拶キャッシュ掃除: 上限超過分が古い順に消える
        worker_s.filler_dir = Path(td) / "fillers"
        worker_s.filler_dir.mkdir()
        for i in range(MAX_FILLER_CACHE_FILES + 5):
            path = worker_s.filler_dir / f"greeting-x-{i}.opus"
            path.write_bytes(b"x" * 10)
            os.utime(path, (1000 + i, 1000 + i))
        (worker_s.filler_dir / "keep.txt").write_text("keep")
        removed = worker_s._prune_filler_cache()
        assert removed == 5
        assert len(list(worker_s.filler_dir.glob("greeting-*.opus"))) \
            == MAX_FILLER_CACHE_FILES
        assert (worker_s.filler_dir / "keep.txt").is_file()

    # 単一ワーカーロック: 2つ目は取れない
    with tempfile.TemporaryDirectory() as td:
        lock_path = Path(td) / "worker.lock"
        fd1 = acquire_worker_lock(lock_path)
        assert fd1 is not None
        # 同一プロセスでも別openは競合する
        assert acquire_worker_lock(lock_path) is None
        os.close(fd1)

    # .part書き換え (同サイズ拡大含む) と空.txt、respawn所有者
    with tempfile.TemporaryDirectory() as td:
        queue_r = MuseQueue(Path(td) / "muse_queue")
        emitted_r = []

        def rewrite_side():
            assert wait_until(
                lambda: (queue_r.requests_dir / "40.json").is_file())
            part = queue_r.replies_dir / "40.part"
            part.write_text("一文目です。", encoding="utf-8")
            assert wait_until(lambda: len(emitted_r) == 1)
            # 追記でなく書き換え: 既出文は重ねず新しい文だけ
            part.write_text("一文目です。二文目です。", encoding="utf-8")
            assert wait_until(lambda: len(emitted_r) == 2)
            part.write_text("三文目です。四文目です。", encoding="utf-8")
            assert wait_until(lambda: len(emitted_r) == 4)
            (queue_r.replies_dir / "40.txt").write_text(
                "三文目です。四文目です。", encoding="utf-8")

        import threading as _th_r
        _t_r = _th_r.Thread(target=rewrite_side, daemon=True)
        _t_r.start()
        reply_r, _w, _n = queue_r.request_reply(
            40, "tester", "質問", 5.0, on_sentence=emitted_r.append)
        _t_r.join(timeout=5)
        assert emitted_r == ["一文目です。", "二文目です。",
                             "三文目です。", "四文目です。"], emitted_r
        assert reply_r == "三文目です。四文目です。"

        # 空.txtは短時間で返答なしとして終わる (全体期限まで待たない)
        def empty_side():
            assert wait_until(
                lambda: (queue_r.requests_dir / "41.json").is_file())
            (queue_r.replies_dir / "41.txt").write_text("")

        _t_e = _th_r.Thread(target=empty_side, daemon=True)
        _t_e.start()
        t0 = time.monotonic()
        reply_e, _w, _n = queue_r.request_reply(
            41, "tester", "質問", 10.0)
        _t_e.join(timeout=5)
        assert reply_e is None
        assert time.monotonic() - t0 < 5

        # 空白だけの.txtも空返答として短時間で終わる
        def whitespace_side():
            assert wait_until(
                lambda: (queue_r.requests_dir / "43.json").is_file())
            (queue_r.replies_dir / "43.txt").write_text(
                "  \n\t \u3000\n", encoding="utf-8")

        _t_w = _th_r.Thread(target=whitespace_side, daemon=True)
        _t_w.start()
        t0 = time.monotonic()
        reply_w, _w, _n = queue_r.request_reply(
            43, "tester", "質問", 10.0)
        _t_w.join(timeout=5)
        assert reply_w is None
        assert time.monotonic() - t0 < 5

        # respawn: 他人の要求を上書き・削除しない
        queue_r.base_dir.mkdir(parents=True, exist_ok=True)
        queue_r.respawn_request_path.write_text(json.dumps(
            {"utterance_id": 999, "owner": "other"}), encoding="utf-8")
        reply_o, _w, _n = queue_r.request_reply(
            42, "tester", "質問", 0.6, respawn_after=0.2)
        assert reply_o is None
        kept = json.loads(queue_r.respawn_request_path.read_text())
        assert kept["owner"] == "other"

    print("[hybrid] self-test OK")
    return 0


_worker_lock_fd = None


def acquire_worker_lock(lock_path: Path | None = None):
    """単一ワーカー保証のロックを取る。取れなければ None。

    run_hybrid.sh 経由でなく hybrid_worker.py を直接複数起動しても
    二重に動かないようにする (キュー・状態ファイルの競合防止)。
    flock はプロセス終了で自動解放される。fcntl が無い環境では
    ロックなしで続行する (警告のみ)。
    """
    global _worker_lock_fd
    path = lock_path or (BASE_DIR / ".hybrid_worker.py.lock")
    try:
        import fcntl
    except ImportError:
        log("警告: fcntl が無いため単一ワーカーロックを使えません")
        return -1
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    _worker_lock_fd = fd  # プロセス生存中保持する
    return fd


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    if acquire_worker_lock() is None:
        log("既に別のワーカーが稼働中のため終了します")
        return 0
    cfg = Config()
    try:
        return HybridWorker(cfg).run()
    except ValueError as e:
        log(f"設定エラー: {e}")
        return 2
    except KeyboardInterrupt:
        log("停止しました")
        return 0


if __name__ == "__main__":
    sys.exit(main())
