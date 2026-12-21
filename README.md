# Discordボイスチャット × Muse（ハイブリッド方式）

Discordのボイスチャンネルで、AIアシスタントと音声で会話するための個人利用向け試作です。自己責任で使ってください。

本プロジェクトは個人の試作であり、Meta（Muse）やDiscordの公式プロジェクトではありません。

宅内（または手元の端末）が「耳と口」、計算の速い側が「頭脳」を担当します。

- 耳と口: Discordボイスチャンネルに参加し、発話を録音して返答音声を再生する
- 頭脳（VMワーカー）: SenseVoiceで文字起こし、Museが返答を生成、chibi-ttsで音声合成
- 受け渡し: Home Assistant統合、または中継アプリ自身のAPIで直接受け渡し（Discordのテキストチャンネルへは投稿しない）

## ワンクリック導入（Home Assistant方式）

1. 統合「Voice Bridge」をHACSで入れる（カスタムリポジトリとして追加されます）:

   [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=papadenkilab&repository=discord-muse-voice-chat&category=integration)

   ダウンロード後、Home Assistantを再起動し、設定 → デバイスとサービス → 統合を追加 →「Voice Bridge」を追加してください。

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=voice_bridge)

2. アドオンのリポジトリを追加する:

   [![Open your Home Assistant instance and show the add app repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpapadenkilab%2Fdiscord-muse-voice-chat)

   アドオンストアで「Discord Voice Spike」をインストールし、BotトークンとボイスチャンネルIDを設定して起動してください。

![導入手順](docs/setup.png)

## なぜ分けたのか

- 計算側のVMからはDiscord音声のUDPが届かなかったため、VCには宅内／手元端末から入る
- 宅内は低スペックCPUで音声合成に76〜84秒かかったため、文字起こし・返答・合成はVMへ
- Botトークンを宅外に出したくないため、トークンは耳と口の側だけに置く

実測の目安: 挨拶約1秒、定型即答約2秒、AI返答は生成時間次第で数秒〜十数秒。

## 構成とバージョン

| ディレクトリ | 内容 | バージョン |
|---|---|---|
| `addon/` | Home Assistantアドオン（耳と口）。`discord_voice_spike/` をHAのローカルアドオンとして配置 | v0.1.15（chibi宅内合成・宅内文字起こし・Haas ONNX int8・ログ量設定・duplex相槌判定・部分文字起こし） |
| `custom_components/` | Home Assistant統合 `voice_bridge`（発話・返答・イベントの受け渡しAPI、HACS対応） | v0.1.6（opus発話・text返答・transcript発話・WebSocket push・短命ws_token発行） |
| `vm-worker/` | 頭脳側ワーカー（文字起こし・返答キュー・音声合成） | v0.1（WebSocketクライアント・聞かれた分履歴対応） |
| `relay/` | Home Assistantなしで動く中継アプリ（Windows / Linux / Termux） | Python版 v0.1 |
| `relay/android-app/` | Android単体で動く中継アプリ（リリースにAPKあり） | v0.1.3（text返答の端末内chibi合成、Pixel 8aで実機確認済み） |

耳と口は、HAアドオンか中継アプリのどちらか一方を使います。

> **警告: HA版と中継版（Android／Python）を同じBotトークンで同時起動しないでください。** 同じBotのセッション同士が競合し、VC参加から11〜17秒周期で切断（1006/4006）→再参加を繰り返すループになります（2026-12-20実測。Android中継アプリを止めたらHA版は安定しました）。方式を切り替えるときは、もう一方を完全に停止してから起動してください。

Android中継アプリはPixel 8a＋Tailscale経由で、VC参加・挨拶・復唱・Muse返答まで通しで確認済みです（2026-12-20）。v0.1.2の発話opus圧縮も同端末で受信・文字起こしまで確認済みです（ワーカー側のAOPUSHDR正規化が必要でした。下記「運用ノウハウ」参照）。Python版中継アプリの実Discord接続の通し確認は未検証です。詳細と未検証点は各READMEを参照してください。

発話音声はopus 24kbpsに圧縮して登録します（16kHzモノラルwavの約1/10、実測3.6〜13KB。ただしTailscale経由ではダウンロード時間は0.9〜1.2秒のままで、往復遅延が支配的でした。圧縮は転送量削減として有効で、速度の主因は返答担当の起床待ちです）。Android版はMediaCodec、Python版中継とHAアドオンはffmpeg（あれば）で圧縮し、失敗時はwavへフォールバックします。ワーカーはopus/wav両対応で、旧wav送信もそのまま動きます。Python版中継・HAアドオンは設定 `utterance_format`（auto/opus/wav、既定auto）で切り替えられます。HA方式でopus発話を使うには統合 `voice_bridge` 0.1.1以上が必要です（更新順序は統合→アドオン。旧統合ではアドオン0.1.3以降がHTTP 400を検知してwavへフォールバックします）。

## セットアップ概要

### 共通: Discord Bot

1. Discord Developer PortalでBotを作成し、対象サーバーへ招待する
2. 権限は「チャンネルを表示」「接続」「発言」「音声検出を使用」
3. 対象ボイスチャンネルのIDを控える
4. Botトークンは耳と口の側（HAアドオン設定／中継アプリ設定）にだけ入力する。チャットや公開リポジトリに貼らない
5. 音声経由でAIへ指示が届くため、信頼できる人以外が入れるVCでは発話者の許可リストを設定する（下記「発話者の許可リスト」）

### A. Home Assistant方式

1. 上の「ワンクリック導入」のバッジから、HACSで統合「Voice Bridge」を入れ、アドオンリポジトリを追加してアドオン「Discord Voice Spike」をインストールする（手動の場合は `custom_components/voice_bridge/` をHAの `/config/custom_components/` へコピーし、`addon/discord_voice_spike/` をローカルアドオンとして配置）
2. アドオンにBotトークンとボイスチャンネルIDを設定して起動。必要に応じて `allowed_user_ids`（発話を受け付けるユーザーID、カンマ区切り）も設定する
3. ワーカー側（下記）を `bridge_mode: "ha"` で起動し、接続先URLと認証を自分の環境に合わせる。HA長期アクセストークンはHAのプロフィール画面（左下のユーザー名 → セキュリティ → 長期アクセストークン）で発行する

統合 `voice_bridge` のAPIは**全てHA管理者アカウント限定**です（発話音声は会話そのもので、返答投稿はBotにVCで喋らせる操作のため）。アドオンはSupervisorトークンで接続しますが、外部ワーカーの長期アクセストークンは管理者ユーザーのものを使ってください。非管理者のHAユーザーでは使えません。

更新時は **統合（HACSで更新→HA再起動）→アドオン更新→ワーカー更新** の順が安全です。統合が旧版のままでも、ワーカーのWebSocket接続は失敗して従来のhttpsポーリング／投稿へ自動フォールバックし、会話自体は止まりません（WebSocketを使いたくない場合はワーカー設定 `ws_enabled: false`）。

### B. 中継アプリ方式（HAなし）

- Windows / Linux: `relay/` のセットアップ手順（`relay/README.md`）に従い、`config.example.json` を `config.json` にコピーしてBotトークン、ボイスチャンネルID、`bridge_token`（16文字以上のランダム文字列。空白・非ASCII不可、プレースホルダのままだと起動しない）、`allowed_user_ids` を設定
  - APIの待ち受けは**既定でループバック（`127.0.0.1`）のみ**です。別マシンのワーカーから接続する場合は、`bind_host` をLAN / Tailscale等のプライベート経路のアドレス（または `0.0.0.0`）に変更してください。外部向けにすると起動時に警告が出ます
  - TLS証明書と鍵（`tls_cert_file` / `tls_key_file`）を両方指定するとHTTPS待ち受けになります
- Android: [Releases](https://github.com/papadenkilab/discord-muse-voice-chat/releases) のAPKをインストールするか、`relay/android-app/` をビルドしてインストールし、Botトークン、ボイスチャンネルID、`bridge_token` を入力して開始。画面に端末のIPv4 / IPv6が表示され、タップでコピーできる。トークンはAndroid Keystoreで暗号化して保存されます
  - 配布APKはPlayストア外からのインストールになるため、端末によっては「危険なアプリ」等の警告が出ることがあります。不安な場合は、各自のMuseにソースコードのセキュリティチェックをしてもらったうえで、自分でコンパイルし直して使うのがおすすめです（ビルド手順は `relay/android-app/README.md`）
  - Android版の待ち受けアドレスは設定画面で指定できます（既定はIPv4全インターフェース `0.0.0.0`。同一端末のワーカーなら `127.0.0.1`、経路が決まっているなら特定のLAN / Tailscaleアドレスへ絞ることを推奨）。**発話者の許可リストはありません**。対象VCに入れる人を信頼できる範囲に限ってください（他Botの発話は除外されます）
- ワーカー側は `bridge_mode: "relay"`、`relay_base_url` に中継のURL、同じ `bridge_token` を設定

中継APIは（TLS設定時を除き）平文HTTPのため、LANやTailscale等のプライベート経路で使ってください。インターネットへ直接ポート開放しないでください。認証はBearerトークン必須で、本文を読む前に行われ、同時接続数・本文サイズ・認証失敗回数などに上限があります。

### ワーカー（頭脳）

1. `vm-worker/config.example.json` を `config.json` にコピーして自分の環境に合わせる（接続先、エンティティID等は例の値なので必ず置き換える）
2. 依存を入れて `run_hybrid.sh` で起動。初回はモデル取得が走る
3. 返答生成はファイルキュー方式（`muse_queue/requests/` に発話JSON、`muse_queue/replies/` に返答テキスト）。担当エージェント側の用意は利用環境に合わせて行う
4. `voice_context.example.md` を参考に `voice_context.md` を用意する

## 発話者の許可リスト

VCに入れる全員が音声でAIへ指示を送れる状態を避けるため、許可リストを設定できます。空のまま（既定）だとVC内の人間全員の発話を受け付けます。他Botの発話は常に除外されます。既定を全員許可にしているのは、既存の利用者が更新で突然無反応にならないための互換性配慮で、未設定時は起動ログに警告が出ます。信頼できる人だけが入れるVC以外では設定してください。

| 場所 | 設定 | 効果 |
|---|---|---|
| HAアドオン | `allowed_user_ids`（ユーザーID、カンマ区切り） | 許可された人がいる間だけ参加し、許可外の発話は無視 |
| Python中継 | `allowed_user_ids`（ユーザーIDのリスト） | 同上 |
| VMワーカー | `allowed_user_ids` / `allowed_speakers`（表示名） | 一致する発話だけ処理（不明な発話者は拒否） |
| Android中継 | なし | VC内の人間全員の発話がワーカーへ渡る。ワーカー側の許可リストで絞ること |

## 注意点

- 個人利用向け試作です。動作保証はありません
- 発話音声と文字起こしは、受け渡し先（HA／中継）とワーカーを通ります。家族など他の人が入るチャンネルでは、事前に共有してください
- 人が入ったときだけVCに参加し、全員退出で退出します（許可リスト設定時は、許可された人がいる間だけ）
- ログには話者名・ユーザーID・文字起こし全文・返答文を出さないようにしています（メタ情報のみ）
- モデル、声ファイル、履歴、実設定ファイル、署名鍵は同梱していません。各自で取得・設定してください（Android APKはReleasesにあります）
- 同梱のサードパーティ成果物（Silero VADモデル、libdave-jvm等）と、実行時に取得するモデル・依存のライセンスは `NOTICE` を参照してください

## Muse側の設定事項

頭脳側（Muse環境）で用意・設定するものをまとめます。実トークン・実IP・実IDは公開リポジトリに含めず、各環境の `config.json`（gitignore対象）と環境変数に置いてください。

### VMワーカー設定（config.json / 環境変数）

`vm-worker/config.example.json` を `config.json` にコピーして編集します。主な項目:

| 項目 | 内容 |
|---|---|
| `bridge_mode` | `"ha"`（Home Assistant経由）または `"relay"`（中継アプリ直結） |
| `ha_base_url` | HA方式の接続先（例 `https://ha.example.com`、環境変数 `HA_BASE_URL`） |
| HAトークン | 環境変数 `HA_TOKEN` 推奨（管理者ユーザーの長期アクセストークン）。Muse環境では `ha_auth_mode: "dynamic_credentials"` の surrogate 方式も可 |
| `relay_base_url` | 中継方式の接続先（例 `http://<中継端末のIP>:8765`） |
| `relay_token` | 中継方式のBearerトークン（中継アプリ側の設定名は `bridge_token`）。環境変数 `RELAY_BRIDGE_TOKEN` 推奨。16文字以上のランダム文字列で、中継アプリ側と一致させる |
| `stt_engine` | 文字起こし（既定 `sensevoice`、`whisper` も可） |
| `tts_engine` / `chibi_voice` | 音声合成（既定 `chibi`、声 `mio`/`yamato`。`irodori`/`edge` も可） |
| `allowed_user_ids` / `allowed_speakers` | 発話者許可リスト（ID方式推奨。空なら全員許可＋警告） |
| `reply_provider` | `"muse"`（ファイルキューで返答生成）または `"echo"`（復唱） |
| `muse_reply_timeout_seconds` | 返答待ち上限（既定30秒） |
| `engine_hold_seconds` | 退出後のエンジン保持（既定1800秒、0で即解放） |
| `filler_enabled` / `filler_delay_seconds` | 相槌の先行再生（既定有効・1.0秒） |
| `ws_enabled` | HA統合へのWebSocket（wss）接続（既定有効、`bridge_mode: "ha"` のみ）。発話・イベント新着のpush受信と返答文のフレーム送信。切断・旧統合時はhttpsへ自動フォールバック。`ws_url` 未指定時は `ha_base_url` から導出 |
| `ha_entities` | HA即答用のセンサーID（実環境に差し替え） |

### Tailscale経由の接続

中継端末がモバイル回線などで直接接続できない場合は、端末とVMの両方を同じtailnetに参加させ、`relay_base_url` を `http://<端末のTailscale IP>:8765`（100.x.x.x）にします。

- Muse環境では、VMをtailnetに参加させる承認（リンクを開いて承認）が必要です
- ワーカーは環境変数 `https_proxy` / `HTTPS_PROXY` があればhttp接続でもプロキシへCONNECTします。tailnet専用プロキシポートがある環境では、`https_proxy` のポートをtailnet用（例: 3130）に合わせて起動してください。通常ポートではtailnetへ届かないことがあります
- 起動例: `https_proxy` のポートをtailnet用に変更し、`RELAY_BRIDGE_TOKEN` を渡して `run_hybrid.sh` を実行
- 平文HTTPでもTailscaleトンネル内を通りますが、bridge_tokenは引き続き必須です

### 返答担当（Muse側エージェント）

返答生成はファイルキュー方式です。Muse側で担当エージェントを用意してください。

- ワーカーが `muse_queue/requests/<id>.json` に発話を書き、`muse_queue/replies/` の返答を待ちます（詳細は `vm-worker/README.md` の「Muse返答キュー仕様」）
- 入室検知で担当を起動し、退出後30分保持してから終了する運用を推奨（再入室時の起動待ちをなくすため）。監視は `watcher_wait.sh` が使えます。担当不在が10秒続くとワーカーが再spawn要求を書きます
- 担当への指示は最小化した方が会話になります。最初に読むのは `voice_context.md`（`voice_context.example.md` を参考に作成）と `history.jsonl` 直近5件だけにしてください
- 返答は原則1文・40字以内・結論から。記号やURLは入れません。調べ物は1文目の後だけに行い、結果を同じ返答の続きで必ず話してください（「確認しますね」で終わらせない）。最速返信を最優先にしてください
- `history.jsonl` は直近20往復を自動保持します（gitignore対象）

### 入退室・常駐

- 人が入ったときだけVC参加し、全員退出で退出します。アイドル時はエンジン未ロードでロングポーリングのみ（常駐コスト最小）
- ワーカーの自動復旧（生存確認＋再起動、二重起動防止のflock付き）を環境に合わせて用意してください
- 状態は `voice_state.json`（active / 更新時刻）に書き出され、担当の起動・停止判定に使えます

#### 常駐復旧の具体例（Muse環境で実測）

MuseのVMは更新で置き換わるたびに常駐プロセスが止まります。15分間隔の定期確認（cron等）でも復旧できますが、その間は音声会話が使えなくなります。

正しい形は、ワーカーをsystemdサービス（`Restart=always`）で常駐させ、返答キュー監視の5秒ポーリング側は、停止を検知したら `systemctl start` を促すだけにすることです。ポーリングは止まらず、監視も5秒間隔で回り続けます。

注意：ポーリング側からワーカーを子プロセスとして直接起動する方法はダメでした。ポーリング側が子プロセスの終了待ちで約10分止まってしまい、その間の発話が全部60秒タイムアウトになりました。監視する側と、常駐する側は分けてください。

VMが入れ替わるとsystemdのユニットファイルごと消えることがあります。その場合は監視側でユニットファイルの再作成→`daemon-reload`→`enable`→`start`まで行うと、人の手なしで復旧します。

### 運用ノウハウ（2026-12-20実測）

- **速度の主因は返答担当の起床待ち**です。音声処理ではなく、対策前は起床26〜35秒・合計最大65秒でタイムアウトが発生しました。入室時点で担当を先に起こして待機させ（退出後30分保持）、起床1.2〜4秒・合計4.3〜9.5秒になりました。この運用では相槌の先行再生（`filler_enabled`）はオフにし、`.seen` 作成と返答書き込みは1操作に集約しています
- **起床信号は再送**してください。信号を送っても担当が動かないことがあり、「送信済み」扱いにすると二度と起こせずタイムアウトします。入室中は1分ごと、未処理リクエストがある間は30秒ごとに起床信号を再送し、担当は待機のたびにheartbeatを残す形が安定しました
- **常駐はsystemd、監視は促すだけ**（上記「常駐復旧の具体例」参照）。VM入れ替えでユニットファイルごと消える場合の再作成まで監視側に持たせてください
- **AndroidのOpusは正規化が必要**な場合があります。Pixel 8a（v0.1.2）のOpus Oggは先頭ページにAndroid独自の `AOPUSHDR` 等を含み、そのままではffmpegで開けませんでした。ワーカー側で先頭ページを素のOpusHeadに置き換え、ページ連番とCRCを直す正規化を入れたら受信・文字起こしとも正常になりました（ワーカーに取り込み済み。Android側でもcsd-0から素のOpusHeadを取り出すよう修正済み）
- **Opus圧縮と遅延**: 圧縮で発話は3.6〜13KBまで縮みましたが、ダウンロードは0.9〜1.2秒のままでした。Tailscale経由の往復遅延が支配的で、帯域はボトルネックではありません。圧縮は転送量削減として有効、速度は起床対策が効きます
- **担当の指示は最小化**してください（上記「返答担当」参照）
- **直近の実測（rev2、Pixel 8a＋Tailscale）**: 発話10.2KB・ダウンロード0.7秒・起床1.5秒・返答まで6.0秒／発話12.3KB・起床4.5秒・返答まで8.8秒／発話25.4KB・起床4.2秒・返答まで9.2秒。Opus受信・文字起こし・返答投稿まで正常で、エラーなし
- **HA版の実測（アドオン0.1.3／統合0.1.1）**: 発話・返答ともopusで動作し、合計3.9〜14.2秒（短い返答は3.9〜6.5秒）。発話ダウンロード0.2〜0.3秒・返答投稿0.2〜0.5秒で、中継版（0.7秒／0.7〜0.9秒）より通信は約0.7秒速い。残りの支配要因は文字起こし1.9〜4.2秒、Muse返答待ち2.4〜4.3秒、合成0.3〜3.2秒、opus変換0.2〜1.9秒
- **VC切断ループの真因はトークン競合でした**: HA版で11〜17秒周期の切断（1006/4006）が起きた原因は、同じBotトークンのAndroid中継アプリが停止しておらず競合していたことでした。止めたら安定しました。アドオン0.1.3のUDP keepaliveパッチ（voice-recvの `delay=5000` 秒sleepという上流不具合の修正）自体は正しい修正ですが、この切断の原因ではありませんでした
- **返答opus変換のauto判定は実測で反転しました**: 当初は「短いwavは変換省略、長いwavはopus」でしたが、実測では逆で短い返答はopus・長い返答はwavの方が速かったため、`reply_format: auto` は150KB以下のwavをopus変換し、それより大きいものはwavのまま送ります（64KBでは大半がwavになってしまいました）。`opus`／`wav` 固定も選べます。文ごとのログに形式・サイズ・合成/変換/投稿秒が出ます
- **次文の並行合成は逆効果でした**: 再生中に次文を並行合成する試作はCPU競合で63文字の合成が約4秒→14.2秒に悪化したため戻しました。合成は直列が前提です
- **HA宅内chibi合成（アドオン0.1.4／統合0.1.2）**: アドオン `tts_engine: chibi` ＋ワーカー `reply_delivery: "text"` で、ワーカーは返答文だけを投稿し、HA側でchibi-tts合成して再生します。ワーカー合成0.3〜3.2秒・opus変換0.2〜1.9秒・音声投稿0.2〜1.7秒を省けます。HAホスト（Pentium J4205、chibi-runtime 0.2.0）実測は11文字0.25秒（RTF 0.124）／24文字0.59秒／54文字2.08秒／95文字2.87秒で、VMより約2〜3倍速い結果でした。text返答が受け付けられない旧統合・旧中継では、ワーカーが音声配送へ自動フォールバックします。更新順序は統合→アドオン→ワーカー設定変更です。Android中継アプリ v0.1.3 も text返答を受け付け、端末内 chibi-tts（chibi-runtime 0.2.0同梱）で合成でき、Pixel 8aで実機確認済みです。ワーカーの `reply_delivery` は既定が `text` になりました（耳側の条件: HAは統合0.1.2以上＋アドオン `tts_engine: chibi`、Androidはv0.1.3以上、Python中継はtext未対応のため音声配送へ自動フォールバック。旧統合・旧中継も同様にフォールバックし、そのセッション中は音声配送を続けます。HAで `tts_engine` が chibi 以外の場合はtext返答を再生できないため、起動ログで警告します。従来どおりワーカー合成に戻す場合は `reply_delivery: "audio"`）
- **1文目の先行送信**: 返答担当が1文目を `.part` に先に書くと、ワーカーがその文だけ合成・投稿して聞こえ始めが早くなります（仕様は `vm-worker/README.md`「Muse返答キュー仕様」）。長い返答ほど効果があります
- **HA宅内文字起こし（アドオン0.1.7以降／統合0.1.3）**: アドオン `stt_location: ha` ＋ワーカー `stt_location: "ha"` で、発話を宅内で文字起こししてtranscriptだけを送り、ワーカーのダウンロード・STT（実測1.9〜4.2秒）を省けます。エンジンは `stt_engine` で sensevoice / whisper / haas。Haas-ja-v1.5はフィラー除去 `intended`（既定）対応のONNX Runtime int8方式です（アドオン0.1.9以降。非公式ONNX変換 `basyauma-tech/Haas-ja-v1.5-onnx` ＋ `haas-ja-local[onnx]`、いずれもApache-2.0・リビジョン/コミット固定、全ファイルSHA256検証。sherpa-onnx変換はverbatim固定のため不採用）。モデル約628MB・メモリ約1.5GB、`haas_threads` 既定は自動（最大4）。ONNX Runtime公式wheelは実行時CPU判定のためAVX2なしのPentium J4205でも動き、aarch64でも使えます。`haas_quant` はアドオン側では廃止（無視）です。旧統合では音声送信へ自動フォールバックします。既定は従来どおり `worker` です。ワーカー側でも `stt_engine: "haas"`（`haas_quant` 既定q4_k、`haas_mode` 既定intended）でHaas-ja-v1.5を使えます（speech.cpp公式バイナリを初回取得、ワーカーCPUのAVX2必須。ワーカー側Haasはspeech.cpp方式のままです）。なお宅内文字起こしは発話終了（VAD確定）後に発話全体を処理するオフライン方式で、発話中の部分文字起こし（ストリーミング）は未対応です（Haas ONNX経路も発話全体処理）

HAホスト（Pentium J4205×4）単体ベンチ実測（2026-12-20、ベンチ用アドオン）:

| エンジン | 2.02秒音声 | 4.18秒音声 | 10.12秒音声 | RTF |
|---|---|---|---|---|
| SenseVoice（HA） | 0.86秒 | 1.20秒 | 2.87秒 | 0.28〜0.43 |
| Haas-ja-v1.5 int8 intended（HA） | 1.65秒 | 2.92秒 | 6.31秒 | 0.62〜0.82 |

SenseVoiceはVM実測（短文でも1.8〜3.7秒）よりHA側が1〜2秒速く、Haas int8 intendedはSenseVoiceの約2倍遅い代わりにフィラー除去と精度が得られます（モデル約628MB、メモリ約1.5GB）。アドオン0.1.9以降はこのint8 intended構成（ONNX Runtime、threads=4）そのものを使うため、J4205でも上表のRTFが目安になります。速さ優先なら宅内SenseVoice、フィラー除去・精度優先ならHaas intendedです
- **duplex化（アドオン0.1.15／統合0.1.6、2026-12-21実機確認）**: カスケード構成のまま双方向化しました。相槌・割り込み・フィラー・部分送信の判定はアドオン内の反射層（`reflex.py`）が即決し、Muse本回答は非同期層のままです。再生中の短い発話（相槌）は再生を止めず音量を下げ（`duplex_mode: duck` 既定、`duck_volume` 既定0.3）、`barge_in_seconds`（既定0.8秒）続けば割り込みとして停止・古い返答を破棄し、短く終われば音量を戻して相槌自体は発話として送りません（`duplex_mode: off` で従来どおり即停止）。スピーカー前提のエコーガードとして、再生中は判定閾値を `echo_guard_factor`（既定1.25倍）に上げ、再生開始直後 `echo_grace_seconds`（既定0.3秒）は判定しません（参照信号との相関照合は未実装）。割り込み時は再生済み文＋0.5秒以上再生されていた文を「聞かれた分」として heard イベントでワーカーへ報告し、履歴の返答をその分へ差し替えます（全文は `reply_full`、`interrupted` 印付き）。相槌フィラーの事前合成キャッシュは `filler_enabled`（既定OFF、opt-in）で有効化でき、返答待ち `filler_delay_seconds`（既定2.5秒）で再生します
- **WebSocket化（統合0.1.6／ワーカー、2026-12-21実機確認）**: ワーカーからHA統合の `wss://<HAホスト>/api/voice_bridge/ws` へ接続します（向きは従来のhttpsと同じで、暗号化はHAのhttps証明書、新しいポートは開きません）。発話・イベント新着と部分文字起こしをpush受信し、返答文・相槌をフレーム送信します（実測では挨拶・返答投稿が0.00秒）。認証は管理者長期アクセストークン、または実トークンをワーカーが直接持たない環境（プロキシ側で認証ヘッダーを差し替える方式など）では、既存https経路で統合から短命（60秒）・単回使用の `ws_token` を接続のたびに取得して使います（`POST /api/voice_bridge/ws_token`、管理者認証必須、発行レート制限あり、統合側はハッシュのみ保持）。切断時は再接続バックオフし、その間はhttpsポーリング／投稿で継続します。既定は `ws_enabled: true` で、旧統合では取得失敗ログを出してhttps経路のまま動きます。アドオン↔統合は従来どおりSupervisor内部HTTP＋返答ロングポーリング（保存で即起きるため実質push）です。部分文字起こしはアドオン `partial_enabled: true`（既定OFF、宅内STT時のみ）で、長文発話の途中経過を `transcript_partial` として送ります。現時点ではワーカーは記録のみで、部分結果だけでは返答しません（最終発話で確定）
- **VAD無音確定の短縮**: アドオン／Python中継の設定 `vad_silence_seconds` で `0.2` を指定すると、既定0.3秒より発話終了検知が0.1秒早くなります。文中の短い間で切れやすくなるトレードオフがあるため既定は0.3秒のままです

## 残件・更新検討候補

未実装・未確認の項目です。実装済みとして読まないでください。

### 方針（決定済み）

Muse本人（記憶・ツール付き）を頭脳に置くため、本線はカスケード方式（文字起こし→Muse→音声合成）のまま双方向化（duplex化）することです。全二重の音声対音声モデル（S2S）への置き換えは頭脳の置き換えになり、記憶もツールも付いてこないため本線にはしません。聞く環境はスピーカー前提です。

### 優先候補

以下は2026-12-21に実装・実機確認済みです（上記「運用ノウハウ」参照）: 相槌duck／割り込みcancelの段階判定と反射層分離、スピーカー前提のエコーガード（閾値引き上げ＋再生開始直後の無効化窓）、聞かれた分だけ履歴に戻す、相槌フィラーの事前合成キャッシュ（opt-in）、中継〜ワーカー間のWebSocket化（wss＋短命ws_token）、長文発話の部分文字起こし送信（opt-in、現時点では記録のみ）。

| 候補 | 効果・前提 |
|---|---|
| エコーの参照信号照合 | 再生音声（参照信号）との相関＋遅延推定で、スピーカー再生音の回り込みと本人の声を区別します。現在のエコーガードで誤duck／誤cancelが残る場合の次段階です |
| 部分文字起こしの先読み活用 | 現在は記録のみ。返答担当に先に読ませて準備させ、最終発話で確定する形にすると長文発話の返答開始が早くなります。部分結果で返答を確定させない設計が前提です |
| 返答担当の事前起床・常駐の自動化 | 起床待ちが速度の主因（上記運用ノウハウ参照。実測で17〜35秒の場面もありました）。入室時起床・退出後保持・起床信号再送を運用任せでなく仕組み化する候補です |
| 1文目の先行送信の徹底 | `.part` 先行送信は実装済み。返答担当の指示を「短い1文目を先に書いてから考える」に寄せると聞こえ始めが早くなります |
| 多人数VC対応 | 現在は1対1前提です。多人数では発話権・話者ごとの割り込み判定・相槌の扱いを反射層に持たせる必要があります |

### 見送り・実験枠

- **ストリーミング文字起こし**: 未対応です（発話終了後に全体を処理するオフライン方式。部分文字起こし送信は上記のとおり別物です）。Haas-ja-v1.5のストリーミング試作はJ4205でRTF 4.5〜9.5（stepごとに文脈を再計算）と重すぎて使えませんでした。本物の逐次実装（エンコーダキャッシュ保持）が必要なため当面見送ります
- **GPU前提の全二重モデル**: 現環境はJ4205＋VM CPUでGPUがありません。VRAM 12GBあればHaru-4B（日本語対応の全二重、研究用ベースで事実・指示追従は弱い）、24GBあればLLM-jp-Moshiが試せますが、Museの代替ではなく実験枠です。GPUを本線に使う場合も、反射LLM常駐＋高品質TTSの文節ストリーミングが候補です

### 未確認の残件

- Android中継の退出→再入室で前の回答が再生される問題の修正版は、実機確認後に公開します（HAアドオン／Python中継側は修正済み）
- HA宅内Haas（ONNX int8 intended）の実会話での合計時間測定（ベンチ単体ではRTF 0.62〜0.82）
- ワーカー側Haasは速度面の価値が低く（宅内SenseVoice／宅内Haasに劣る）、選択肢として残すのみです


## ライセンス

本プロジェクトのコードは Apache License 2.0（`LICENSE`）で公開します。
同梱・実行時取得のサードパーティ成果物はそれぞれのライセンスに従います（`NOTICE` 参照）。
モデル・声ファイル等は同梱していないため、各自で取得元の条件を確認してください。
