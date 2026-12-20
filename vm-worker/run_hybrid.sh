#!/bin/sh
# Discordボイス ハイブリッド方式 VM側ワーカー 起動スクリプト
# 耳と口は宅内HAアドオン、VMは文字起こしと返答合成を担当する。
# 受け渡しはHA統合 voice_bridge API経由 (Discord投稿なし、Botトークン不要)。
set -eu
cd "$(dirname "$0")"

# Python 3.10〜3.12 前提 (audioop は 3.13 で削除)
check_python() {
    "$1" -c 'import sys; raise SystemExit(
        0 if (3, 10) <= sys.version_info[:2] <= (3, 12) else 1)' 2>/dev/null
}

# --self-test は稼働中でも実行できるようロック・依存導入を迂回する
for arg in "$@"; do
    if [ "$arg" = "--self-test" ]; then
        if [ -x .venv/bin/python ]; then
            exec .venv/bin/python hybrid_worker.py --self-test
        fi
        if ! check_python python3; then
            echo "[run-hybrid] Python 3.10〜3.12 が必要です (audioop使用)" >&2
            exit 1
        fi
        exec python3 hybrid_worker.py --self-test
    fi
done

# エンジン設定の判定。config.json / 環境変数
# (TTS_ENGINE / STT_ENGINE / CHIBI_MODEL_DIR / REPLY_FORMAT)。
# 依存確認で「設定で使うものだけ必須」にするため先に読む。
if ! command -v python3 >/dev/null 2>&1; then
    echo "[run-hybrid] Python 3.10〜3.12 が必要です (audioop使用)" >&2
    exit 1
fi
ENGINE_VALUES=$(TTS_ENGINE="${TTS_ENGINE:-}" STT_ENGINE="${STT_ENGINE:-}" \
    CHIBI_MODEL_DIR="${CHIBI_MODEL_DIR:-}" \
    REPLY_FORMAT="${REPLY_FORMAT:-}" python3 - <<'PY'
import json, os
values = {
    "tts_engine": os.environ.get("TTS_ENGINE", "").strip().lower(),
    "stt_engine": os.environ.get("STT_ENGINE", "").strip().lower(),
    "chibi_model_dir": os.environ.get("CHIBI_MODEL_DIR", "").strip(),
    "reply_format": os.environ.get("REPLY_FORMAT", "").strip().lower(),
}
if not all(values.values()):
    cfg = {}
    try:
        # config の読み取り上限 (1MiB)。巨大ファイルで固まらない
        with open("config.json", "rb") as fh:
            raw = fh.read(1024 * 1024 + 1)
        if len(raw) <= 1024 * 1024:
            parsed = json.loads(raw.decode("utf-8"))
            # 非dict (list・文字列等) でも落ちず既定値で進む
            # (本体側 load_config_file も同じ扱い)
            if isinstance(parsed, dict):
                cfg = parsed
    except Exception:
        cfg = {}

    def scalar(value):
        # dict/list 等は設定値として使わず、改行入りも
        # シェル側の行解析を壊すため捨てる
        if not isinstance(value, (str, int, float)):
            return ""
        text = str(value).strip()
        return "" if ("\n" in text or "\r" in text) else text

    for key in values:
        if not values[key]:
            values[key] = scalar(cfg.get(key, ""))
            if key != "chibi_model_dir":
                values[key] = values[key].lower()
for key in values:
    if "\n" in values[key] or "\r" in values[key]:
        values[key] = ""
# 本体側と同じく不明な値は既定として扱う
# (ここで別判定にすると依存準備を飛ばして本体で落ちる)
if values["tts_engine"] not in ("chibi", "irodori", "edge"):
    values["tts_engine"] = "chibi"
if values["stt_engine"] not in ("sensevoice", "whisper"):
    values["stt_engine"] = "sensevoice"
if values["reply_format"] not in ("auto", "opus", "wav"):
    values["reply_format"] = "auto"
print(values["tts_engine"])
print(values["chibi_model_dir"] or "models/chibi")
print(values["stt_engine"])
print(values["reply_format"])
PY
)
TTS_ENGINE_NAME=$(printf '%s\n' "$ENGINE_VALUES" | sed -n '1p')
CHIBI_MODEL_DIR_VALUE=$(printf '%s\n' "$ENGINE_VALUES" | sed -n '2p')
STT_ENGINE_NAME=$(printf '%s\n' "$ENGINE_VALUES" | sed -n '3p')
REPLY_FORMAT_NAME=$(printf '%s\n' "$ENGINE_VALUES" | sed -n '4p')

# 依存確認: 設定で使うものだけ必須にする。使わない依存
# (whisper未使用時の faster-whisper、edge未使用時の edge-tts 等) の
# 不足は警告に留め、起動を止めない。numpy は文字起こし変換で常時必要。
missing_required=""
missing_optional=""
dep_python() {
    if [ -x .venv/bin/python ]; then
        printf '%s' ".venv/bin/python"
    else
        printf '%s' "python3"
    fi
}
check_dep() {
    # $1=モジュール名 $2=必須なら1/任意なら0 $3=表示名
    if "$(dep_python)" -c \
        'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)' \
        "$1" 2>/dev/null; then
        dep_status="OK"
    else
        dep_status="不足"
        if [ "$2" = 1 ]; then
            missing_required="$missing_required $3"
        else
            missing_optional="$missing_optional $3"
        fi
    fi
    if [ "${DEP_VERBOSE:-0}" = 1 ] || [ "$dep_status" = "不足" ]; then
        if [ "$2" = 1 ]; then dep_kind="必須"; else dep_kind="任意"; fi
        echo "[run-hybrid] $dep_kind: $3 ($1) $dep_status"
    fi
}
collect_deps() {
    missing_required=""
    missing_optional=""
    check_dep numpy 1 numpy
    if [ "$STT_ENGINE_NAME" = "whisper" ]; then
        check_dep faster_whisper 1 faster-whisper
        check_dep sherpa_onnx 0 sherpa-onnx
    else
        check_dep sherpa_onnx 1 sherpa-onnx
        check_dep faster_whisper 0 faster-whisper
    fi
    if [ "$TTS_ENGINE_NAME" = "edge" ]; then
        check_dep edge_tts 1 edge-tts
    else
        check_dep edge_tts 0 edge-tts
    fi
}

# --check-deps は稼働中でも実行できるようロック・導入を迂回する。
# 必須依存が不足していれば終了コード1、任意のみなら0。
for arg in "$@"; do
    if [ "$arg" = "--check-deps" ]; then
        DEP_VERBOSE=1
        collect_deps
        if command -v ffmpeg >/dev/null 2>&1; then
            echo "[run-hybrid] 任意: ffmpeg (ffmpeg) OK"
        else
            echo "[run-hybrid] 任意: ffmpeg (ffmpeg) 不足 (返答はwavのまま送信)"
        fi
        if [ -n "$missing_required" ]; then
            echo "[run-hybrid] 必須依存が不足しています:$missing_required" >&2
            exit 1
        fi
        if [ -n "$missing_optional" ]; then
            echo "[run-hybrid] 任意依存が不足しています (起動は可能):$missing_optional"
        fi
        exit 0
    fi
done

# 二重起動防止: ロックが取れなければ既に稼働中として終了
exec 9>".hybrid_worker.lock"
if ! flock -n 9; then
    echo "[run-hybrid] 既に稼働中のため終了します"
    exit 0
fi

if [ ! -x .venv/bin/python ]; then
    if ! check_python python3; then
        echo "[run-hybrid] Python 3.10〜3.12 が必要です (audioop使用)。" >&2
        echo "[run-hybrid] python3.12 等を用意して PATH を通してください" >&2
        exit 1
    fi
    echo "[run-hybrid] venv を作成します…"
    python3 -m venv .venv
fi
if ! check_python .venv/bin/python; then
    echo "[run-hybrid] .venv の Python が 3.10〜3.12 ではありません。" >&2
    echo "[run-hybrid] .venv を作り直してください" >&2
    exit 1
fi
DEP_VERBOSE=0
collect_deps
if [ -n "$missing_required" ] || [ -n "$missing_optional" ]; then
    echo "[run-hybrid] 依存をインストールします (数分かかります)…"
    if .venv/bin/pip install --quiet --upgrade pip && \
            .venv/bin/pip install --quiet -r requirements.txt; then
        collect_deps
    else
        echo "[run-hybrid] 依存インストールに失敗しました" >&2
        if [ -n "$missing_required" ]; then
            echo "[run-hybrid] 必須依存が不足しているため起動しません:$missing_required" >&2
            echo "[run-hybrid] ネットワーク接続を確認して再実行してください" >&2
            exit 1
        fi
        # 任意依存だけの不足では起動を止めない (下で警告して続行)
    fi
fi
if [ -n "$missing_required" ]; then
    echo "[run-hybrid] 必須依存が不足しているため起動しません:$missing_required" >&2
    echo "[run-hybrid] .venv/bin/pip install -r requirements.txt を実行してください" >&2
    exit 1
fi
if [ -n "$missing_optional" ]; then
    echo "[run-hybrid] 警告: 任意依存が不足しています (現在の設定では不要のため続行):$missing_optional" >&2
fi
if [ "$REPLY_FORMAT_NAME" != "wav" ] && \
        ! command -v ffmpeg >/dev/null 2>&1; then
    echo "[run-hybrid] 警告: ffmpeg が無いため返答はopus変換せずwavのまま送ります" >&2
fi

if [ "$TTS_ENGINE_NAME" = "chibi" ]; then
    # Node 22以上が必要 (chibi-runtime の engines)
    if ! command -v node >/dev/null 2>&1; then
        echo "[run-hybrid] Node が見つかりません。chibi-tts には Node 22以上が必要です" >&2
        exit 1
    fi
    NODE_MAJOR=$(node -p "process.versions.node.split('.')[0]")
    if [ "$NODE_MAJOR" -lt 22 ]; then
        echo "[run-hybrid] Node $NODE_MAJOR は古すぎます。chibi-tts には Node 22以上が必要です" >&2
        exit 1
    fi
    if [ ! -d node_modules/chibi-runtime ]; then
        echo "[run-hybrid] chibi-runtime をインストールします…"
        if [ -f package-lock.json ]; then
            npm ci --no-audit --no-fund
        else
            npm install --no-audit --no-fund
        fi
    fi
    # モデル取得 (公式HF、リビジョン固定、SHA256検証)。既に正しければ何もしない
    CHIBI_MODEL_DIR="$CHIBI_MODEL_DIR_VALUE" python3 - <<'PY'
import hashlib
import os
import pathlib
import sys
import time
import urllib.request

base = pathlib.Path(os.environ["CHIBI_MODEL_DIR"])
# (相対パス, URL, SHA256, サイズ上限バイト)。上限は実サイズの数倍に取り、
# 想定外に大きい応答でディスクを埋めない。全体期限は3ファイル合計で
# 600秒 (少しずつ流れ続ける応答でも無制限に待たない)
files = [
    ("chibi-tts/chibi-runtime/chibi-tts-int4.gguf",
     "https://huggingface.co/simulacra-inc/chibi-tts/resolve/"
     "dbf18c4be44f3f77beb3187d861aacb60336462f/"
     "chibi-runtime/chibi-tts-int4.gguf",
     "1679d028b8a70e3fe5838b1b96be94ec3f97dd375dfd7122b038b9cdd1004fe2",
     16 * 1024 * 1024),
    ("chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf",
     "https://huggingface.co/simulacra-inc/chibi-yomi/resolve/"
     "d76d99c3c193db5bdd3086cb1723e80fb70749fd/"
     "chibi-runtime/chibi-yomi-int4.gguf",
     "a3257c28c7c8666c9918bcd59e9865098d94382af58bb515198816bade85a873",
     32 * 1024 * 1024),
    ("chibi-yomi/words.tsv",
     "https://huggingface.co/simulacra-inc/chibi-yomi/resolve/"
     "d76d99c3c193db5bdd3086cb1723e80fb70749fd/words.tsv",
     "81fe65501b38d1428b8b23b721163d4cd80a2add9789f30fa1b66f799c0e5c3e",
     2 * 1024 * 1024),
]
deadline = time.monotonic() + 600
for rel, url, want, max_bytes in files:
    path = base / rel
    if path.is_file() and path.stat().st_size <= max_bytes and \
            hashlib.sha256(path.read_bytes()).hexdigest() == want:
        continue
    print(f"[run-hybrid] chibiモデルを取得します: {rel}", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    digest = hashlib.sha256()
    downloaded = 0
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("モデル取得の全体期限 (600秒) を超えました")
        with urllib.request.urlopen(
                url, timeout=max(1.0, min(60.0, remaining))) as resp, \
                open(tmp, "wb") as out:
            length = resp.headers.get("Content-Length")
            if length is not None:
                try:
                    if int(length) > max_bytes:
                        raise RuntimeError(
                            f"サイズ上限を超えています "
                            f"(Content-Length {length} > {max_bytes})")
                except ValueError:
                    pass
            while True:
                # 停滞した読み取りが全体期限を超えないよう、無通信
                # タイムアウトを残り期限以下に縮め、read1で1受信分
                # ずつ読む (read(n) は埋まるまで待ち続ける場合がある)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        "モデル取得の全体期限 (600秒) を超えたため"
                        "打ち切りました")
                obj = resp
                for _ in range(6):
                    sock = getattr(obj, "_sock", None) or \
                        getattr(obj, "sock", None)
                    if sock is not None and hasattr(sock, "settimeout"):
                        try:
                            sock.settimeout(
                                max(0.1, min(30.0, remaining)))
                        except OSError:
                            pass
                        break
                    obj = getattr(obj, "fp", None) or \
                        getattr(obj, "raw", None)
                    if obj is None:
                        break
                read1 = getattr(resp, "read1", None)
                chunk = read1(1 << 16) if read1 else resp.read(1 << 16)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > max_bytes:
                    raise RuntimeError("サイズ上限を超えました")
                digest.update(chunk)
                out.write(chunk)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        print(f"[run-hybrid] モデル取得に失敗しました ({url}): {e}",
              file=sys.stderr)
        sys.exit(1)
    got = digest.hexdigest()
    if got != want:
        tmp.unlink(missing_ok=True)
        print(f"[run-hybrid] SHA256が一致しません: {rel} "
              f"(期待 {want} / 実際 {got})", file=sys.stderr)
        sys.exit(1)
    tmp.replace(path)
PY
fi

# 接続先・認証は config.json / 環境変数で指定する (README参照)。
# HA: ha_base_url + HA_TOKEN、relay: relay_base_url + RELAY_BRIDGE_TOKEN。
exec .venv/bin/python hybrid_worker.py "$@"
