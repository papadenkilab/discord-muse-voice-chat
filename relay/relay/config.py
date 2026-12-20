"""中継アプリの設定 (config.json + 環境変数上書き)。

トークン類は config.json か環境変数で渡す。ログには出さない。
config.example.json をコピーして config.json を作ること。
プレースホルダのままでは起動しない (validate で拒否する)。
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

MIN_BRIDGE_TOKEN_LENGTH = 16
# 設定入力の上限 (細工/誤貼り付けで常駐が重くならないように)。
# allowed_user_ids はVC参加者規模で十分な件数・snowflake桁数まで。
MAX_ALLOWED_USER_IDS = 100
MAX_USER_ID_DIGITS = 20
MAX_TOKEN_LENGTH = 1024
MAX_CONFIG_BYTES = 1024 * 1024

# config.example.json の例文など、未編集プレースホルダの検出用。
# 長さチェックだけでは例文 (32文字超) が通ってしまうため明示的に弾く。
# ただし部分一致で弾くと、ランダム文字列の中に偶然 "todo" / "example" /
# "xxxx" 等を含む正規トークンまで拒否してしまうため、判定は
# 「完全一致」「先頭の定型句」「空白・山括弧囲み (実トークンに現れない)」
# 「日本語の例文マーカー (実トークンはASCII)」に限る。
_PLACEHOLDER_EXACT = {
    "placeholder",
    "change-me",
    "change_me",
    "changeme",
    "your-token",
    "your_token",
    "your token",
    "example",
    "todo",
    "ここに16文字以上のランダム文字列 (ワーカーと共有する合言葉)",
    "ここにdiscord botトークン (中継側のみ。ワーカーへ渡さない)",
    "ここに対象ボイスチャンネルid (数字)",
}
# 先頭が定型句ならプレースホルダ (例: "your-token-here", "todo: ...")
_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^(?:your[-_ ]?token|change[-_ ]?me|changeme|placeholder|example|todo)"
    r"(?:[-_ :]|$)")
# 日本語マーカーは実トークン (ASCII) に現れないので部分一致でよい
_PLACEHOLDER_JA_MARKERS = (
    "ここに",
    "ランダム文字列",
    "合言葉",
    "ボイストークン",
    "botトークン",
)


def looks_like_placeholder(value: str) -> bool:
    text = (value or "").strip().lower()
    if not text:
        return True
    if text in _PLACEHOLDER_EXACT:
        return True
    if _PLACEHOLDER_PREFIX_RE.match(text):
        return True
    if any(marker in text for marker in _PLACEHOLDER_JA_MARKERS):
        return True
    # 空白を含む / 山括弧で囲まれているものは例文 (実トークンに空白は無い)
    if any(ch.isspace() for ch in text):
        return True
    if text.startswith("<") and text.endswith(">"):
        return True
    # x の羅列 (xxxx...) は完全一致的に扱う
    if re.fullmatch(r"x{4,}", text):
        return True
    # 同じ文字の繰り返し (aaaaaaaa... 等) も実質プレースホルダ
    if len(set(text)) <= 2 and len(text) >= MIN_BRIDGE_TOKEN_LENGTH:
        return True
    return False


def is_loopback_host(host: str) -> bool:
    """待ち受けがループバックのみか (警告要否の判定)。"""
    text = (host or "").strip().strip("[]").lower()
    if text in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def is_wildcard_host(host: str) -> bool:
    text = (host or "").strip().strip("[]")
    try:
        return ipaddress.ip_address(text).is_unspecified
    except ValueError:
        return text == ""


class ConfigError(ValueError):
    """設定の不足・不正 (秘密情報は含めない)。"""


@dataclass
class RelayConfig:
    # Discord Bot トークン (中継側のみが保持する。ワーカーへ渡さない)
    discord_bot_token: str = ""
    voice_channel_id: str = ""
    # voice_bridge 互換APIの Bearer トークン (ワーカーと共有する合言葉)
    bridge_token: str = ""
    # APIサーバーの待ち受け。安全側の既定はループバックのみ。
    # 別マシンのワーカーから届かせる場合は LAN / Tailscale 等の
    # プライベートアドレス (または 0.0.0.0 / ::) を明示的に指定すること。
    # 平文HTTPのまま全IF待ち受けにすると Bearer トークンも音声も
    # ネットワーク上を平文で流れるため、起動時に警告を出す。
    bind_host: str = "127.0.0.1"
    bind_port: int = 8765
    # 発話を受け付ける Discord ユーザーIDの許可リスト。
    # 空 = VC内の人間全員 (他Botは常に除外)。音声経由の指示を
    # 信頼できる相手に限るため、本番では設定を推奨する。
    allowed_user_ids: list[str] = field(default_factory=list)
    # 発話・返答・イベントの保存先 (相対パスは設定ファイルの場所基準)
    data_dir: str = "data"
    # silero (要 sherpa-onnx。無ければ自動で energy へ) / energy
    vad_engine: str = "silero"
    # 無音確定秒数。0以下なら自動 (silero: 0.3 / energy: 0.45)
    vad_silence_seconds: float = 0.0
    barge_in_enabled: bool = True
    # 発話の登録形式: auto/opus は ffmpeg があれば opus 24kbps に圧縮
    # (無ければ wav)。wav は常に無圧縮。ワーカー側は両対応必須。
    utterance_format: str = "auto"
    # 任意: TLS証明書・鍵 (PEM)。両方指定するとHTTPSで待ち受ける。
    # 相対パスは設定ファイルの場所基準で解決する。
    tls_cert_file: str = ""
    tls_key_file: str = ""
    # 設定ファイルの場所 (相対パス解決用)
    base_dir: Path = field(default_factory=lambda: Path.cwd())
    # 読み込んだ設定ファイル自体 (権限警告用。無ければ None)
    config_path: Path | None = None
    # allowed_user_id_set のキャッシュ (元リスト, frozenset)。
    # 音声パケットごとに set を再構築しないため。
    _allowed_cache: tuple | None = field(
        default=None, repr=False, compare=False)

    @property
    def vad_silence(self) -> float:
        if self.vad_silence_seconds > 0:
            return self.vad_silence_seconds
        return 0.3 if self.vad_engine == "silero" else 0.45

    @property
    def allowed_user_id_set(self) -> frozenset[int]:
        """許可ID集合 (キャッシュ付き)。

        以前は音声パケットのたびに set を再構築していた。元リスト
        が変わったときだけ作り直す。
        """
        key = tuple(self.allowed_user_ids)
        cache = self._allowed_cache
        if cache is None or cache[0] != key:
            cache = (key, frozenset(
                int(v) for v in key
                if str(v).isdigit() and len(str(v)) <= MAX_USER_ID_DIGITS))
            self._allowed_cache = cache
        return cache[1]

    def data_path(self) -> Path:
        p = Path(self.data_dir)
        return p if p.is_absolute() else self.base_dir / p

    def tls_paths(self) -> tuple[str, str]:
        def resolve(value: str) -> str:
            if not value:
                return ""
            p = Path(value)
            return str(p if p.is_absolute() else self.base_dir / p)

        return resolve(self.tls_cert_file), resolve(self.tls_key_file)

    def bind_warnings(self) -> list[str]:
        """待ち受け設定に対する警告 (起動時・--check で表示)。"""
        warnings: list[str] = []
        if not is_loopback_host(self.bind_host):
            scheme = "HTTPS" if self.tls_cert_file else "平文HTTP"
            warnings.append(
                f"{scheme}で {self.bind_host} 待ち受けです。"
                "インターネットへ直接ポート開放せず、LAN / Tailscale 等の"
                "プライベート経路で使ってください"
                + ("" if self.tls_cert_file else
                   " (平文のためトークン・音声がそのまま流れます。"
                   "可能ならTLS設定かプライベート経路を)")
            )
        if not self.allowed_user_ids:
            warnings.append(
                "allowed_user_ids が空のため、VC内の人間全員の発話を"
                "受け付けます (他Botは除外)。信頼できる相手に限る場合は"
                "DiscordユーザーIDを設定してください"
            )
        warnings.extend(self.permission_warnings())
        return warnings

    def permission_warnings(self) -> list[str]:
        """秘密を含むファイルの権限警告 (POSIXのみ)。

        config.json (Bot/bridgeトークン) とTLS鍵が他ユーザーから
        読める権限なら警告する。勝手に chmod はしない (共有運用を
        壊さないため、直し方は利用者に委ねる)。
        """
        if os.name != "posix":
            return []
        warnings: list[str] = []
        targets: list[tuple[str, Path]] = []
        if self.config_path is not None:
            targets.append(("設定ファイル (トークン含む)", self.config_path))
        if self.tls_key_file:
            targets.append(("TLS鍵ファイル", Path(self.tls_paths()[1])))
        for label, path in targets:
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                continue
            if mode & 0o077:
                warnings.append(
                    f"{label} {path} の権限が {mode:04o} で、"
                    "他ユーザーから読めます。chmod 600 を推奨します")
        return warnings

    def validate(self, *, require_discord: bool = True) -> None:
        problems: list[str] = []
        if require_discord and not self.discord_bot_token:
            problems.append(
                "discord_bot_token が未設定です "
                "(config.json か環境変数 DISCORD_BOT_TOKEN)"
            )
        elif self.discord_bot_token and looks_like_placeholder(
                self.discord_bot_token):
            problems.append(
                "discord_bot_token がプレースホルダのままです。"
                "実際のBotトークンに置き換えてください"
            )
        if require_discord and not self.voice_channel_id:
            problems.append(
                "voice_channel_id が未設定です "
                "(config.json か環境変数 VOICE_CHANNEL_ID)"
            )
        elif self.voice_channel_id and (
                not self.voice_channel_id.isdigit()
                or len(self.voice_channel_id) > MAX_USER_ID_DIGITS
                or int(self.voice_channel_id) <= 0):
            problems.append(
                "voice_channel_id が数値ではありません "
                "(プレースホルダのままになっていませんか)"
            )
        if not self.bridge_token:
            problems.append(
                "bridge_token が未設定です (認証なしでは起動しません。"
                "config.json か環境変数 RELAY_BRIDGE_TOKEN)"
            )
        elif looks_like_placeholder(self.bridge_token):
            problems.append(
                "bridge_token がプレースホルダのままです。"
                f"{MIN_BRIDGE_TOKEN_LENGTH}文字以上のランダム文字列に"
                "置き換えてください"
            )
        elif len(self.bridge_token) < MIN_BRIDGE_TOKEN_LENGTH:
            problems.append(
                f"bridge_token が短すぎます "
                f"({MIN_BRIDGE_TOKEN_LENGTH}文字以上のランダム文字列にしてください)"
            )
        elif not re.fullmatch(r"[!-~]+", self.bridge_token):
            # HTTPヘッダーで安全に送れるASCII印字可能文字のみ。
            # 非ASCIIはヘッダー符号化で化けて認証が常に失敗するため弾く。
            problems.append(
                "bridge_token は空白を含まないASCII印字可能文字だけに"
                "してください (非ASCII・空白はHTTPヘッダーで送れません)"
            )
        if not (self.bind_host or "").strip():
            problems.append("bind_host が空です (例: 127.0.0.1)")
        elif len(self.bind_host) > 255:
            problems.append("bind_host が長すぎます")
        if not (self.data_dir or "").strip():
            # 空だと Path("")="." になり、設定フォルダ直下へ
            # index/音声を書いてしまう
            problems.append(
                "data_dir が空です (例: data。保存先フォルダを指定"
                "してください)")
        if len(self.discord_bot_token or "") > MAX_TOKEN_LENGTH:
            problems.append("discord_bot_token が長すぎます")
        if len(self.bridge_token or "") > MAX_TOKEN_LENGTH:
            problems.append("bridge_token が長すぎます")
        try:
            port = int(self.bind_port)
        except (TypeError, ValueError):
            port = -1
        if not (1 <= port <= 65535):
            problems.append("bind_port が範囲外です (1-65535)")
        if len(self.allowed_user_ids) > MAX_ALLOWED_USER_IDS:
            problems.append(
                f"allowed_user_ids が多すぎます "
                f"({MAX_ALLOWED_USER_IDS}件まで)")
        for uid in self.allowed_user_ids:
            text = str(uid)
            if not text.isdigit() or len(text) > MAX_USER_ID_DIGITS \
                    or int(text) <= 0:
                problems.append(
                    "allowed_user_ids は数字のDiscordユーザーIDの"
                    "リストにしてください"
                )
                break
        if self.vad_engine not in ("silero", "energy"):
            problems.append("vad_engine は silero か energy です")
        if self.utterance_format not in ("auto", "opus", "wav"):
            problems.append("utterance_format は auto か opus か wav です")
        if not math.isfinite(self.vad_silence_seconds) or \
                self.vad_silence_seconds > 5:
            problems.append("vad_silence_seconds は有限の5以下にしてください")
        if bool(self.tls_cert_file) != bool(self.tls_key_file):
            problems.append(
                "tls_cert_file と tls_key_file は両方指定してください"
            )
        elif self.tls_cert_file:
            cert, key = self.tls_paths()
            if not Path(cert).is_file():
                problems.append(f"tls_cert_file が見つかりません: {cert}")
            if not Path(key).is_file():
                problems.append(f"tls_key_file が見つかりません: {key}")
        if problems:
            raise ConfigError("\n".join(f"- {p}" for p in problems))


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _parse_allowed_user_ids(raw_value, env_value: str) -> list[str]:
    values: list[str] = []
    # 件数上限は validate でも見るが、巨大入力の分割・保持自体を
    # ここで止める (環境変数・文字列形式は長さで先に弾く)。
    if len(env_value) > (MAX_USER_ID_DIGITS + 2) * MAX_ALLOWED_USER_IDS:
        raise ConfigError(
            f"allowed_user_ids が多すぎます ({MAX_ALLOWED_USER_IDS}件まで)")
    if env_value.strip():
        values = re.split(r"[,\s]+", env_value.strip())
    elif isinstance(raw_value, (list, tuple)):
        if len(raw_value) > MAX_ALLOWED_USER_IDS:
            raise ConfigError(
                f"allowed_user_ids が多すぎます "
                f"({MAX_ALLOWED_USER_IDS}件まで)")
        values = [str(v).strip() for v in raw_value]
    elif raw_value is not None and str(raw_value).strip():
        if len(str(raw_value)) > (MAX_USER_ID_DIGITS + 2) \
                * MAX_ALLOWED_USER_IDS:
            raise ConfigError(
                f"allowed_user_ids が多すぎます "
                f"({MAX_ALLOWED_USER_IDS}件まで)")
        values = re.split(r"[,\s]+", str(raw_value).strip())
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def load_config(path: str | Path | None = None) -> RelayConfig:
    """config.json を読み、環境変数で上書きする。

    path 未指定時はカレントディレクトリの config.json。
    ファイルが無くても環境変数だけで起動できる。
    """
    cfg_path = Path(path) if path else Path.cwd() / "config.json"
    raw: dict = {}
    if cfg_path.is_file():
        try:
            with open(cfg_path, "rb") as f:
                raw_bytes = f.read(MAX_CONFIG_BYTES + 1)
            if len(raw_bytes) > MAX_CONFIG_BYTES:
                raise ConfigError(
                    f"設定ファイル {cfg_path} が大きすぎます "
                    f"({MAX_CONFIG_BYTES}バイトまで)")
            data = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as e:
            raise ConfigError(f"設定ファイル {cfg_path} を読めません: {e}")
        if not isinstance(data, dict):
            raise ConfigError(f"設定ファイル {cfg_path} はJSONオブジェクトが必要です")
        raw = data

    def pick(env_name: str, key: str, default: str = "") -> str:
        env_value = os.environ.get(env_name, "").strip()
        if env_value:
            return env_value
        value = raw.get(key)
        return str(value).strip() if value is not None else default

    cfg = RelayConfig(
        base_dir=cfg_path.resolve().parent,
        config_path=cfg_path if cfg_path.is_file() else None)
    cfg.discord_bot_token = pick("DISCORD_BOT_TOKEN", "discord_bot_token")
    cfg.voice_channel_id = pick("VOICE_CHANNEL_ID", "voice_channel_id")
    cfg.bridge_token = pick("RELAY_BRIDGE_TOKEN", "bridge_token")
    cfg.bind_host = pick("RELAY_BIND_HOST", "bind_host", cfg.bind_host)
    cfg.data_dir = pick("RELAY_DATA_DIR", "data_dir", cfg.data_dir)
    cfg.vad_engine = pick(
        "VAD_ENGINE", "vad_engine", cfg.vad_engine
    ).lower()
    cfg.utterance_format = pick(
        "UTTERANCE_FORMAT", "utterance_format", cfg.utterance_format
    ).lower()
    cfg.tls_cert_file = pick("RELAY_TLS_CERT_FILE", "tls_cert_file")
    cfg.tls_key_file = pick("RELAY_TLS_KEY_FILE", "tls_key_file")
    cfg.allowed_user_ids = _parse_allowed_user_ids(
        raw.get("allowed_user_ids"),
        os.environ.get("RELAY_ALLOWED_USER_IDS", ""),
    )
    try:
        cfg.bind_port = int(pick("RELAY_BIND_PORT", "bind_port",
                                 str(cfg.bind_port)))
    except ValueError:
        raise ConfigError("bind_port が数値ではありません")
    try:
        cfg.vad_silence_seconds = float(
            pick("VAD_SILENCE_SECONDS", "vad_silence_seconds", "0"))
    except ValueError:
        raise ConfigError("vad_silence_seconds が数値ではありません")
    raw_barge = os.environ.get("BARGE_IN_ENABLED")
    if raw_barge is None:
        raw_barge = raw.get("barge_in_enabled", True)
    cfg.barge_in_enabled = _as_bool(raw_barge, True)
    return cfg
