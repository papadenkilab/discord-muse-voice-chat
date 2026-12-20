#!/usr/bin/env bash
# Discordボイス返答担当の監視ループ。
# muse_queue/requests/ に未処理の<id>.jsonが現れたら、claim (mkdirの
# 原子性で1担当だけが取得) してから内容を出力して終了する。監視担当が
# 複数いても同じrequestを二重に処理しない。claim済み・応答開始済み
# (.seenあり) のrequestは飛ばす。
# 退出 (voice_state.json active=false) 後は30分保持し、再入室すれば
# そのまま監視を続ける。30分経過したら HOLD_EXPIRED を出力して終了。
# 保持期限は active が切り替わった時刻 (active_changed_at) から測る。
# ワーカーは heartbeat で updated_at を30秒ごとに更新するため、
# updated_at 基準だと期限が永遠に来ない。active=true のまま
# updated_at の更新が止まっている場合はワーカー死亡とみなし、
# 同じく保持期限で終了する (active=true の残骸で常駐し続けない)。
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
REQ_DIR="$BASE/muse_queue/requests"
REPLY_DIR="$BASE/muse_queue/replies"
STATE_FILE="$BASE/voice_state.json"
HOLD_SECONDS="${WATCHER_HOLD_SECONDS:-1800}"
case "$HOLD_SECONDS" in
  ''|*[!0-9]*) HOLD_SECONDS=1800 ;;
esac
# 先行ゼロを除く (bash の算術では 01800 が8進数としてエラーになる)。
# 巨大値は桁数で先に弾いてから上限 (7日) に丸める
# (64bit算術の桁あふれで期限判定が反転しないように)
while case "$HOLD_SECONDS" in 0?*) true ;; *) false ;; esac; do
  HOLD_SECONDS="${HOLD_SECONDS#0}"
done
[ -n "$HOLD_SECONDS" ] || HOLD_SECONDS=0
if [ "${#HOLD_SECONDS}" -gt 6 ] || [ "$HOLD_SECONDS" -gt 604800 ]; then
  HOLD_SECONDS=604800
fi
mkdir -p "$REQ_DIR" "$REPLY_DIR"

# 状態ファイルから "active updated_epoch changed_epoch" を出力する。
# changed_epoch は active_changed_at (無ければ updated_at で代替)。
# jqが無くても動くようpython3を優先し、どちらも無ければ "false 0 0"
# (期限判定をせず監視を続ける安全側)。
read_state() {
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$STATE_FILE" <<'PY' 2>/dev/null || echo "false 0 0"
import datetime
import json
import sys
import time

NOW = int(time.time())
# 時計の小さなずれは許すが、遠い未来の時刻は壊れた状態として扱う
# (そのままだと保持期限が未来+保持時間まで来ず常駐し続ける)
FUTURE_SKEW_SECONDS = 300
EXPIRED = 1  # 期限切れとして扱う番兵 epoch


def epoch(value):
    parsed = datetime.datetime.fromisoformat(
        str(value or "").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    result = int(parsed.timestamp())
    if result <= 0 or result > NOW + FUTURE_SKEW_SECONDS:
        return EXPIRED
    return min(result, NOW)


try:
    with open(sys.argv[1], "rb") as fh:
        raw = fh.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("state file too large")
    state = json.loads(raw.decode("utf-8"))
    if not isinstance(state, dict):
        raise ValueError("state is not an object")
    active = "true" if state.get("active") is True else "false"
    try:
        updated = epoch(state.get("updated_at"))
    except Exception:
        updated = EXPIRED
    try:
        changed = epoch(state.get("active_changed_at"))
    except Exception:
        changed = updated
    print(active, updated, changed)
except Exception:
    # 状態ファイルが壊れている場合は期限切れとして終了する
    # (読めないまま常駐し続けない)
    print("false 1 1")
PY
  elif command -v jq >/dev/null 2>&1; then
    active=$(jq -r '.active // false' "$STATE_FILE" 2>/dev/null || echo false)
    updated=$(jq -r '.updated_at // ""' "$STATE_FILE" 2>/dev/null || echo "")
    changed=$(jq -r '.active_changed_at // ""' "$STATE_FILE" 2>/dev/null || echo "")
    updated_epoch=$(date -d "$updated" +%s 2>/dev/null || echo 1)
    changed_epoch=$(date -d "$changed" +%s 2>/dev/null || echo 0)
    case "$updated_epoch" in ''|*[!0-9]*) updated_epoch=1 ;; esac
    case "$changed_epoch" in ''|*[!0-9]*) changed_epoch=0 ;; esac
    [ "$changed_epoch" -gt 0 ] 2>/dev/null || changed_epoch="$updated_epoch"
    echo "$active $updated_epoch $changed_epoch"
  else
    echo "false 0 0"
  fi
}

# epoch の異常値を正規化する。0 は「判定材料なし」
# (python3/jq どちらも無い場合) としてそのまま返し、
# 巨大値・遠い未来は期限切れ番兵 1 に倒す
# (桁あふれ・未来時刻で期限が来なくなるのを防ぐ)。
# 先行ゼロも除く (算術の8進数解釈回避)
normalize_epoch() {
  value="$1"
  case "$value" in
    ''|*[!0-9]*) echo 0; return ;;
  esac
  while case "$value" in 0?*) true ;; *) false ;; esac; do
    value="${value#0}"
  done
  [ -n "$value" ] || value=0
  if [ "$value" = "0" ]; then
    echo 0
    return
  fi
  now_epoch=$(date +%s)
  # 11桁以上 (西暦2286年以降) は算術前に弾く
  if [ "${#value}" -gt 10 ] || [ "$value" -gt $((now_epoch + 300)) ]; then
    echo 1
    return
  fi
  echo "$value"
}

# 期限判定の基準epoch: active=false は遷移時刻、active=true は
# heartbeat (updated_at) の鮮度で死亡判定する
hold_base_epoch() {
  if [ "$1" = "true" ]; then
    echo "$2"
  else
    echo "$3"
  fi
}

# 保持期限を過ぎていたら HOLD_EXPIRED を出して終了する。
# active=true でも更新が900秒以上止まっていれば死亡とみなす
# (通常の処理待ちでheartbeatが900秒止まることはない)。
check_hold_expired() {
  [ -f "$STATE_FILE" ] || return 0
  read -r active updated_epoch changed_epoch <<EOF
$(read_state)
EOF
  base_epoch=$(hold_base_epoch "$active" "$updated_epoch" "$changed_epoch")
  base_epoch=$(normalize_epoch "$base_epoch")
  [ "$base_epoch" -gt 0 ] || return 0
  now_epoch=$(date +%s)
  age=$((now_epoch - base_epoch))
  required="$HOLD_SECONDS"
  if [ "$active" = "true" ] && [ "$required" -lt 900 ]; then
    required=900
  fi
  if [ "$age" -ge "$required" ]; then
    # 終了直前に再確認する (再入室・heartbeat再開と競合しないため)
    read -r active2 updated_epoch2 changed_epoch2 <<EOF
$(read_state)
EOF
    base_epoch2=$(hold_base_epoch \
      "$active2" "$updated_epoch2" "$changed_epoch2")
    base_epoch2=$(normalize_epoch "$base_epoch2")
    [ "$base_epoch2" -gt 0 ] || return 0
    age2=$((now_epoch - base_epoch2))
    required2="$HOLD_SECONDS"
    if [ "$active2" = "true" ] && [ "$required2" -lt 900 ]; then
      required2=900
    fi
    if [ "$age2" -ge "$required2" ]; then
      echo "HOLD_EXPIRED"
      exit 0
    fi
  fi
}

loop_count=0
while true; do
  for f in "$REQ_DIR"/*.json; do
    [ -e "$f" ] || continue
    stem="$(basename "$f" .json)"
    # 既に応答担当が起床しているrequestは対象外
    [ -e "$REPLY_DIR/$stem.seen" ] && continue
    # claim: mkdirが成功した担当だけが処理する
    if mkdir "$f.claim" 2>/dev/null; then
      echo "$$" > "$f.claim/pid" 2>/dev/null || true
      # claim後にrequestが消えていたら (処理完了・掃除) 次へ
      if [ -e "$f" ]; then
        cat "$f"
        echo
        exit 0
      fi
      rm -rf "$f.claim"
    fi
  done
  # 状態確認は約1秒ごとで足りる (request走査は0.1秒ごと)
  loop_count=$((loop_count + 1))
  if [ $((loop_count % 10)) -eq 0 ]; then
    check_hold_expired
  fi
  sleep 0.1
done
