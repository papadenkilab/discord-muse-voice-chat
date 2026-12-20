# Discord Voice Relay v0.1

Home Assistant なしで Windows PC (または Android/Termux) で動く
Discord ボイスチャット中継アプリ。VC の「耳と口」だけを担当し、
文字起こし・返答生成・音声合成は従来どおり VM ワーカー
(`../vm-worker/hybrid_worker.py`) が行う。

```
Discord VC ⇄ 中継アプリ (このリポジトリ、Windows/Android)
                │  voice_bridge 互換API (HTTP + Bearer認証)
                ▼
             VMワーカー (hybrid_worker.py, bridge_mode=relay)
                │  STT → 返答生成 → TTS
                ▼
             返答音声 (opus/wav) を中継が VC で再生
```

- 対象 VC に人がいる間だけ参加し、全員退出で退出する (入退室検知)。
  `allowed_user_ids` を設定すると、その人の発話だけを受け付け、
  その人がいる間だけ参加する。他Botの音声は常に除外する
- 話者ごとに VAD (Silero / エネルギー) で発話を区切り、
  16kHz モノラル wav としてワーカーへ渡す
- 再生中の割り込み発話で再生を止める (barge-in、設定で無効化可)
- Discord テキストチャンネルへは投稿しない
- **ffmpeg は不要**。返答 wav は自前変換、Ogg Opus は libopus
  (Windows では discord.py 同梱 DLL、Termux では `libopus` パッケージ)
  でデコードして再生する。API が受け付ける返答形式は wav / Ogg Opus
  のみで、mp3 等は 400 で弾く
- Bot トークンは中継側だけが保持する。ワーカーへ渡すのは
  `bridge_token` (API の合言葉) のみ

## Windows での使い方

前提: Python 3.12 (python.org 版、py ランチャー有効)。

1. `setup_windows.bat` を実行 (venv 作成、依存導入、config.json 作成、
   self-test まで行う)
2. `config.json` を編集する:
   - `discord_bot_token`: Discord Bot トークン
   - `voice_channel_id`: 対象ボイスチャンネル ID (数字)
   - `bridge_token`: 16文字以上のランダム文字列 (ワーカーと共有。
     空白・非ASCII不可。プレースホルダのままだと起動しない)
   - `bind_host`: 既定 `127.0.0.1` (同一PC内のワーカー用)。
     別マシンのワーカーから接続する場合は LAN / Tailscale の
     アドレスか `0.0.0.0` に変更する (後述の注意参照)
   - `allowed_user_ids`: 発話を受け付ける Discord ユーザーIDの
     リスト (推奨。空なら VC 内の人間全員。既定を全員許可に
     しているのは互換性のためで、未設定時は起動時に警告が出ます。
     信頼できる人だけが入れるVC以外では必ず設定してください)
3. `run_windows.bat` で起動。停止は Ctrl+C
4. `bind_host` を外部向けにした場合、Windows ファイアウォールで
   Python の受信許可を求められたら、プライベートネットワークのみ
   許可する

手動でやる場合:

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements-silero.txt
copy config.example.json config.json
python run_relay.py --check
python run_relay.py
```

## Android (Termux) での使い方

Termux 版とネイティブ Android アプリ (`android-app/`) の両方を
用意しており、実機でDiscordへの接続を確認済み（2026-12-20）。詳細と制約は
[android/README.md](android/README.md) と
[android-app/README.md](android-app/README.md) を参照。
ネイティブ版の API 待ち受けアドレスは設定画面で指定でき、既定は
`0.0.0.0` (全IPv4)。ワーカーが同一端末なら `127.0.0.1`、経路が
決まっているなら特定の LAN / Tailscale アドレスへ絞ることを推奨する。
ネイティブ版には発話者の許可リストが無い点にも注意。

```bash
bash setup_termux.sh   # davey のソースビルドで10〜20分かかる場合あり
# config.json を編集 (vad_engine は energy)
./run_termux.sh
```

## VM ワーカー側の設定

`../vm-worker/config.json` に以下を追加し、ワーカーを再起動する
(既定 `bridge_mode: "ha"` のままなら従来の HA 経路で動作し続ける)。

```json
{
  "bridge_mode": "relay",
  "relay_base_url": "http://<中継PCのアドレス>:8765"
}
```

`bridge_token` は環境変数 `RELAY_BRIDGE_TOKEN` で渡すのを推奨
(config.json の `relay_token` でも可だが秘密がファイルに残る)。
中継側 config.json の `bridge_token` と同じ値にすること。

注意: relay モードでは HA センサーを使う定型即答
(蓄電池残量・室温・天気など) は無効になる。時刻などの
固定返答と Muse 返答はそのまま使える。

ワーカーから中継 PC へ届く経路が必要。同一 LAN、Tailscale 等の
プライベート経路を想定している。別マシンから接続する場合は
中継側 `config.json` の `bind_host` をその経路のアドレス
(または `0.0.0.0` / IPv6 の `::`) に変更すること。既定の
`127.0.0.1` のままでは同一PC内からしか接続できない。

## 設定 (config.json)

| 項目 | 既定 | 説明 |
| --- | --- | --- |
| `discord_bot_token` | (必須) | Discord Bot トークン |
| `voice_channel_id` | (必須) | 対象ボイスチャンネル ID |
| `bridge_token` | (必須) | API 認証トークン (16文字以上、ASCII・空白不可) |
| `bind_host` | `127.0.0.1` | API 待ち受けアドレス (別マシン接続時は要変更。IPv6可) |
| `allowed_user_ids` | `[]` | 発話許可リスト (DiscordユーザーID。空=人間全員、他Botは常時除外) |
| `bind_port` | `8765` | API 待ち受けポート |
| `data_dir` | `data` | 発話・返答・イベント保存先 |
| `vad_engine` | `silero` | `silero` (要 sherpa-onnx、無ければ自動で energy) / `energy` |
| `vad_silence_seconds` | `0` (自動) | 無音確定秒数。`0.2` で終了検知が0.1秒早くなるが文中の短い間で切れやすくなる |
| `barge_in_enabled` | `true` | 割り込み発話で再生停止 |
| `utterance_format` | `auto` | 発話の登録形式。auto/opusはffmpegがあればopus 24kbpsに圧縮（無ければwav）、wavは無圧縮 |
| `tls_cert_file` / `tls_key_file` | 空 | 両方指定で HTTPS 待ち受け |

環境変数でも上書きできる (`DISCORD_BOT_TOKEN`, `VOICE_CHANNEL_ID`,
`RELAY_BRIDGE_TOKEN`, `RELAY_BIND_HOST`, `RELAY_BIND_PORT`,
`RELAY_ALLOWED_USER_IDS` (カンマ区切り), `RELAY_DATA_DIR`,
`VAD_ENGINE`, `VAD_SILENCE_SECONDS`, `BARGE_IN_ENABLED`,
`RELAY_TLS_CERT_FILE`, `RELAY_TLS_KEY_FILE`)。
TLS証明書・鍵の相対パスは設定ファイルの場所基準で解決する。

## セキュリティ上の注意

- API は全経路で Bearer 認証必須 (`bridge_token` 無し・短すぎる・
  プレースホルダの場合は起動しない)。待ち受け既定は `127.0.0.1`
  のみ。`bind_host` を外部向けにすると起動時に警告が出る。
  平文 HTTP のため、**インターネットへ直接ポート開放しない**。
  LAN / Tailscale 等のプライベート経路で使うか、TLS 証明書を
  設定して HTTPS にすること
- 認証は本文を読む前に行い、同時接続数・本文サイズ・読み取り時間・
  認証失敗回数に上限がある (超過は 401/408/413/429/503 で切断)
- 音声経由の指示を受け付ける相手は `allowed_user_ids` で絞ること。
  空のままだと VC に入れる人間全員がワーカーへ指示を送れる
- `config.json` には Bot トークンが入る。共有・コミットしない
  (`.gitignore` 済み)。POSIXでは `config.json` とTLS鍵が他ユーザー
  可読だと起動時・`--check` で警告が出るので `chmod 600` すること。
  保存先 `data_dir` は 0700、音声/indexファイルは 0600 で作られる
  (既存の緩い権限も起動時に絞る。Windowsでは権限設定なし)
- ffmpeg フォールバック再生時は入力プロトコルを `file,pipe` だけに
  制限し、細工ファイル経由の外部アクセスを防ぐ
- ログ量は環境変数 `LOG_LEVEL`（`quiet` / `normal` 既定 / `verbose`）で切り替えられます。quietは警告・エラーと参加/退出のみ、normalは主要イベントと計測（ライブラリINFOは抑制）、verboseはライブラリINFOと詳細診断も出します
- ログには話者名・ユーザーID・ログイン名・チャンネル名・文字起こし・
  返答文を出さない (人数・秒数・ID・件数などのメタ情報のみ)。
  話者名とユーザーIDはストア経由でワーカーへだけ渡る
- 認証失敗のレート制限は、成功しても失敗履歴が消えない
  (同一IPを正規接続と共有する場合に履歴を洗わせないため)

## API (voice_bridge 互換)

HA 統合 voice_bridge と同じ経路・形式。`/api` の有無どちらでも可。

- `GET /api/voice_bridge/health`
- `POST /api/voice_bridge/utterance` (multipart: file=wav, name, seconds, user_id?)
- `GET /api/voice_bridge/utterances?after=<id>&wait=<秒>`
- `GET /api/voice_bridge/utterance/<id>`
- `POST /api/voice_bridge/reply` (multipart: file=wav|opus, text, in_reply_to?, idempotency_key?)
- `GET /api/voice_bridge/replies?after=<id>&wait=<秒>`
- `GET /api/voice_bridge/reply/<id>`
- `POST /api/voice_bridge/event` (JSON: `{"type": "joined", "names": [...], "user_ids": [...]}`)
- `GET /api/voice_bridge/events?after=<id>&wait=<秒>`

発話一覧の各項目には `name` / `user_id` / `seconds` が入る
(表示名は重複・変更がありうるため、話者の同定は `user_id` で行う。
`joined` イベントの `names` と `user_ids` も同じ並び)。
`wait` は最大30秒のロングポーリング。`after` 未指定の一覧は
空リスト + `latest_id` を返す (HA 統合と同じ)。`latest_id` は
種別ごとに発行済みの最大IDで、全件自動削除後も0へ巻き戻らない。`after` に数値ID以外、
`wait` に非数値・負数を渡すと400で拒否する (全件返却にはならない)。
投稿 (utterance / reply / event) には任意で冪等キーを付けられる
(`idempotency_key` フィールド、event は同名キー、`Idempotency-Key`
ヘッダー、旧名 `client_id` のどれでも可。複数付けた場合は全て同じ
値でなければ400、形式不正も400)。同じキーの再送は重複登録されず
既存項目が返る (HA 統合と同じ。応答が失われたときの再試行用。
期限切れ項目は既存として返さず新規保存する)。
返答の `in_reply_to` はきっかけの項目ID (通常返答・相槌・再再生は
発話ID、参加挨拶は `joined` イベントID。IDは種別共通の連番)。
文単位に分割した返答は全て同じ値にすること (割り込み発話で破棄した
返答の後続文を同じ値で判別して捨てるため)。省略時はグループなし。
ファイルは最大10MB、event 本文は約16KBまで。発話・返答・イベントは
最大100件・24時間で自動削除される (期限切れは取得もできない)。
音声の総容量は512MiBまでで、超過分は古い方から削除される。
APIのアクセスログは成功応答を出さず、エラーも同一内容は60秒に
1回までに抑える。応答ヘッダーに版数は含めない。

## 検証

```bash
python run_relay.py --self-test          # オフライン自己診断 (13項目)
python -m unittest discover -s tests -v  # 単体テスト (同梱構成で実行可。
                                         # ワーカー互換は在る環境だけ追加確認)
python run_relay.py --check              # 設定・依存の確認 (接続しない。
                                         # NGなら終了コード1)
```

## 構成

```
run_relay.py            起動スクリプト (共通入口)
relay/
  app.py                CLI (--check / --self-test / 起動)
  config.py             config.json + 環境変数
  voice_bot.py          VC参加・録音・再生・入退室・割り込み
                        (HAアドオン版 hybrid モードを切り出し)
  bridge_server.py      voice_bridge 互換APIサーバー (標準ライブラリのみ)
  local_bridge.py       ボット⇔ストア直結の受け渡し
  storage.py            発話・返答・イベント保存 (HA統合版を流用)
  audio_decode.py       wav/opus → PCM 自前デコード (ffmpeg不要化)
  vad.py / silero_vad.py / silero_vad.onnx   発話区切り
  dave_patch.py         DAVE 受信復号パッチ (アドオン版と同一)
  self_test.py          オフライン自己診断
tests/test_relay.py     ワーカー互換テスト
android/README.md       Android 対応の状態と設計
setup_windows.bat / run_windows.bat
setup_termux.sh / run_termux.sh
```

依存は実機確認済みの組み合わせに固定している
(discord.py 2.7.1 / davey 0.1.6 / discord-ext-voice-recv 0.5.2a179 /
PyNaCl 1.5.0)。版を上げると DAVE 復号パッチが壊れる可能性がある。

## 未検証点 (v0.1)

- Python版の実 Discord 接続 (VC 参加・録音・再生・DAVE 復号) は未検証。
  ロジックは実機確認済みの HA アドオン版から切り出したものだが、
  Python版中継としての通し確認はしていない。
  Androidアプリ版は Pixel 8a + Tailscale 経由で、挨拶・復唱・
  Muse返答まで通し確認済み (2026-12-20)
- Windows 実機でのセットアップ・起動は未検証
- Termux 実機は未検証 (davey ビルド含む)
- libopus による opus 実デコード再生は未検証
  (パケット抽出は実 opus ファイルで確認済み、デコード経路は
  ダミーデコーダで確認)
- 発話のopus圧縮 (utterance_format) は単体テストとローカル往復のみ
  確認済みで、実Discord接続での確認は未検証

## サードパーティ

- `relay/relay/silero_vad.onnx`（リポジトリルート基準）: Silero VAD モデル (Silero Team)。
  入手元は sherpa-onnx 公式 releases の `asr-models`。
  上流は https://github.com/snakers4/silero-vad で、ライセンスは
  MIT License です。詳細は `NOTICE` を参照してください。

## Tailscale経由のアクセス

中継アプリ（Windows/Linux/Android）をモバイル回線などから使う場合、端末のIPアドレスへ直接接続できないことがあります。その場合はTailscaleで同じネットワーク（tailnet）に参加すると、Tailscale IP（100.x.x.x）で接続できます。

1. 中継アプリを動かす端末にTailscaleを入れてログインし、接続を有効にする
2. VMワーカー側も同じアカウントのtailnetに参加する
3. 中継アプリを開始し、端末のTailscale IPを確認する
4. ワーカーの `relay_base_url` を `http://<Tailscale IP>:8765` にする

注意:
- Android版の待ち受けは全インターフェースですが、Python版の既定 `bind_host` は `127.0.0.1` です。Tailscale IPで受ける場合は Python版の `bind_host` をそのIP（または `0.0.0.0`）に変更してください
- ワーカー側の環境によっては、tailnetへの接続にHTTPプロキシ（CONNECT）経由が必要です。ワーカーは環境変数 `https_proxy` / `HTTPS_PROXY` があれば、http接続でもプロキシ経由で接続します。プロキシのポートが用途で分かれている環境では、tailnet用のポートを指定してください
- 平文HTTPでもTailscaleの暗号化トンネル内を通りますが、bridge_tokenは引き続き必須です

Muse側（VMワーカー・返答担当）の設定事項は、公開版トップREADMEの「Muse側の設定事項」を参照してください。
