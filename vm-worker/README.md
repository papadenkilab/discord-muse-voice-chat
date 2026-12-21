# Discordボイス ハイブリッド方式（VM側ワーカー）

宅内HAアドオンがVC参加・録音・再生を担当し、VMは文字起こしと返答合成を担当します。直接接続版（VMからDiscord VCへ参加する方式）はUDP音声が通らないため廃止・削除済みです。Botトークンは宅内アドオン側のみにあります。

## ハイブリッド方式（宅内HAが耳と口、VMが頭脳）

VMからDiscord VCへUDP音声送信できないことが分かったため、宅内HAアドオンがVC参加・録音・再生を担当し、VMは文字起こしと返答の合成を担当する方式です。受け渡しはHA統合「voice_bridge」API経由で、Discordへの投稿はありません。

1. 宅内アドオンが発話音声と参加イベントをHA統合へ登録
2. VMワーカー（`hybrid_worker.py`）は常駐コスト削減のため、アイドル時（VCに誰もいない）は`events`だけをロングポーリング（`wait=25`）で確認し、STT/TTSエンジンはロードしません。`joined`イベントでアクティブ化します。アクティブ時は`utterances`のロングポーリングを既定5秒（`utterance_long_poll_wait_seconds`、1〜25秒）に短縮し、その前後で`events`も確認します。単一のHTTP接続を共有するため並行確認はせず、退出検知の遅れを最大25秒から最大約5秒へ減らす代わりに空振りリクエストが増えるトレードオフです（発話検知自体はwait中でも即時。返答生成中は生成完了後に退出を検知します）。既定のTTSはchibi-ttsでロード約0.1〜0.3秒のため、STTロードを待たず挨拶を即投稿してからSTTをロードします。irodori選択時はSTT/TTSを並行に遅延ロードします。`left`イベント後は `engine_hold_seconds`（既定1800秒）だけエンジンを保持し（主にSTTの再ロード回避用）、保持中の再入室はロードを省略します。期限切れで解放（TTS worker終了＋SenseVoice参照破棄）してアイドルに戻ります。保持中も状態ファイルは `active: false` のため返答担当は止まります。`engine_hold_seconds: 0` で即解放（従来動作）に戻せます。保持中はモデルのメモリを占有します。状態は `voice_state.json`（`{"active": bool, "updated_at": ISO, "active_changed_at": ISO}`）に書き出され（30秒ごとに更新するheartbeat付き）、Muse返答担当の起動/停止判定に使えます。保持期限はheartbeatで進む `updated_at` でなく、activeが切り替わった時刻 `active_changed_at` から測ります（`watcher_wait.sh`）。ワーカーが死んで `active: true` のまま更新が止まった場合も、返答担当は保持期限で終了します。アクティブ時は発話音声（opus 24kbps圧縮または16kHzモノラルwav。opusはffmpegで16kHzモノラルwavへデコード。Android MediaCodec由来で先頭ページがAOPUSHDR形式のOggは、ffmpegで開けないため素のOpusHeadへ正規化してからデコード）をダウンロードし、48kHzステレオへの往復変換を省いてそのままSenseVoiceで文字起こしします（結果はDiscordへ投稿しません）
3. 返答文を用意する。既定（`reply_provider: "muse"`）では `muse_queue/requests/<発話ID>.json` に `{"id","speaker","text","created_at"}` を書き、Muse側の返答を0.05秒間隔で待つ（上限は `muse_reply_timeout_seconds`、既定30秒。起床の痕跡が `respawn_request_after_seconds`（既定10秒）無い場合は `muse_queue/respawn_request.json` を書いて担当再spawnを要求する。タイムアウト時は定型文を返す。途中まで投稿済みの場合は定型文を重ねない）。`reply_provider: "echo"` のときは復唱。処理済みのrequest/replyファイルは削除されます。起動時のキュー掃除は1時間以上古いものだけが対象で、処理中の可能性がある新しいファイルは消しません。空・空白だけの `.txt` は短時間待って空返答として扱い、`.part` が書き換えられた場合は既出文を重ねず新しい文だけを処理します。再spawn要求（`respawn_request.json`）には所有者印が付き、他人の要求を上書き・削除しません。タイムアウト後に遅れて書かれた返答ファイル等が溜まらないよう、1時間以上古いキューファイルは10分間隔で定期掃除されます
3b. 発話がtranscript（`delivery: "text"`、HAアドオン `stt_location: ha` で宅内文字起こし済み）の場合はダウンロードもSTTもせず、そのまま返答経路へ進みます（ログ「transcript受信 (エンジン名、N文字、ワーカーSTTなし)」）。ワーカー設定 `stt_location: "ha"` にすると参加時のSTTロードも省略し、音声発話が来た場合だけ遅延ロードします。既定は `"worker"` です
4. 返答文を「。！？」区切りで文単位に分割し（短い文は結合）、1文ごとにTTS（既定chibi-tts）で合成→ `reply` APIへ順次POSTする。最初の文から再生開始できる（参加イベントの挨拶は分割しない）。音声形式は `reply_format`（既定 `auto`）で切替可能。実測（2026-12-20）では短い返答はopus・長い返答はwavの方が速かったため、`auto` は150KB以下のwavをopus（32kbps、`reply.opus`）に変換し、それより大きいものはwavのまま送ります。`opus` は常に変換、`wav` は常に省略（変換失敗時はwavのまま送信）。次文の並行合成はCPU競合で大幅に悪化した実測（63文字 約4秒→14.2秒）があるため、合成は直列です。`reply_delivery` の既定は `"text"` で、合成・変換・音声投稿を省き、文だけを投稿して宅内側（HAアドオン `tts_engine: chibi`＋統合0.1.2以上、またはAndroid中継v0.1.3以上）で合成・再生します。text返答が受け付けられない旧統合・旧中継・Python中継では音声配送へ自動フォールバックし、そのセッション中は音声配送を続けます（ログに明記）。HAで `tts_engine` が chibi 以外の場合はtext返答を再生できないため、アドオン起動ログの警告に従い `tts_engine: chibi` にするか、`reply_delivery: "audio"` で従来のワーカー合成に戻してください。文ごとのログ「文投稿 N文目: … 形式 サイズ 合成X秒 変換Y秒 投稿Z秒」（text時は「text 投稿Z秒 (宅内合成)」）で比較測定できます。設定変更後はワーカー再起動が必要です

### Muse返答キュー仕様（返答担当向け）

ストリーミング返答に対応しています。1文目を早く再生開始させるため、返答担当は次の手順で書いてください。

1. `muse_queue/requests/<stem>.json` を読む（`id` / `speaker` / `text` / `created_at`）。返答ファイル名の `<stem>` は request ファイル名の stem と揃える（記号を含むIDは安全化＋ハッシュ付きになるため、`id` フィールドではなく stem を使う）
2. 起床したら `muse_queue/replies/<stem>.seen`（空ファイル）を作る
3. 返答の1文目が決まったら `muse_queue/replies/<stem>.part` にその文を書き、文が増えるたびに追記する（追記のみ。書き換え・削除はしない）
4. 返答が完成したら全文を一時ファイル（例 `<stem>.tmp`）へ書いて `muse_queue/replies/<stem>.txt` へ**原子的rename**する（`.part` を `.txt` にrenameしてもよい）。`.txt` への直接書き込みは書きかけを完成と誤認するため不可

ワーカーは request を書く前に同じ stem の古い `.txt` / `.part` / `.seen` を削除するので、前回の残骸が誤採用されることはありません。返答文には上限（`max_reply_chars`、既定4000文字）があり、不正なUTF-8は置換文字として扱われます。監視担当が複数いる場合は `watcher_wait.sh` が claim（`requests/<stem>.json.claim` ディレクトリの作成）で1担当だけに request を渡します。

ワーカーは `.part` の変更を監視して処理済み接頭辞と照合し、「。！？」で完結した文が増えるたびにその文を合成・投稿します。書きかけ文は合成されません。`.txt` 完成時に残りの文を処理します。旧方式（`.part` を使わず `.txt` のみ書く）でも従来どおり動きます。

返答文は**原則1文・40字以内・結論から**を推奨します。記号やURLは入れず、最速返信を最優先にしてください（生成も合成も速くなり、会話のテンポが保てます）。長くなる場合は、まず短い結論の1文を `.part` に書き、続きを追記してください。

### 文字起こし逐次化の設計メモ（未実装）

SenseVoiceは発話全体を一括処理するため、現行ではVAD無音確定→発話アップロード→ダウンロード→文字起こし（実測1.9〜4.2秒）が直列に並びます。逐次化するにはプロトコル変更が必要です。

- 耳側（アドオン／中継）が発話中、約2秒ごとに部分音声（発話開始からの累積、または区間）を `utterance` APIへ `partial: true` 付きで送る
- ワーカーは部分音声を受け取るたびに文字起こしを進め、最終発話が来たら最後の区間だけ処理して結果を結合する（累積方式なら最終結果をそのまま採用でき、結合の誤りが無い代わりに計算は重複する）
- 期待効果は発話終了後の文字起こし待ちの大部分（発話が長いほど大きい）。ただし部分アップロードの回数増、統合／中継ストレージの部分発話の保持・掃除、発話IDの紐付け、途中で話者が変わる／割り込む場合の破棄、といった変更が耳側・統合・ワーカーの3箇所に及びます
- 代替の軽い対策として、VAD無音確定を0.3秒→0.2秒にする（耳側設定 `vad_silence_seconds: 0.2`）と終了検知が0.1秒早くなります

HA経路では部分文字起こし送信を実装済みです（アドオン `partial_enabled: true`、既定OFF、宅内STT時のみ。長文発話の途中経過を `transcript_partial` イベントで送り、統合がWebSocketでワーカーへpushします）。現時点ではワーカーは記録のみで、部分結果だけでは返答せず、最終発話で確定します。返答担当への先読み活用と中継版への展開は今後の候補です。

### 会話履歴（history.jsonl）

発話と返答の1往復ごとに このディレクトリの `history.jsonl` へ1行追記されます（echoモードでも記録。記録失敗で会話は止まりません）。直近20往復だけ残り、古い行は自動で削除されます。

```json
{"ts": "2026-12-18T19:00:00+00:00", "speaker": "名前", "text": "発話（補正後）", "reply": "返答文"}
```

割り込みで返答が途中で止まった場合は、耳側から heard イベントが届き、該当レコードの `reply` が聞かれた分へ差し替わります（全文は `reply_full`、`interrupted: true` 付き）。返答担当は未再生分を「言っていない」ものとして扱ってください。

誤認識補正があった場合は `"text_raw"` に補正前の文字起こしも入ります。返答担当は起動時にこのファイルを読んで文脈を引き継いでください（「さっきの話」が通じるようになります）。履歴ファイルは `.gitignore` 対象です。

### 文字起こし誤認識の辞書補正

明らかな誤認識だけを、文字起こし直後・Museへ渡す前に辞書置換します。`config.json` の `corrections`（`{"誤": "正"}`）で編集でき、空dict `{}` で無効化できます。既定は最小限（`{"天キ": "天気"}`）です。文脈依存のもの（「勉強」→「天気」等）は入れず、返答担当が文脈から推測してください。置換があった場合はログに適用したことと文字数が出ます（補正前後の全文は `debug_log_content` 有効化時のみ）。

### 相槌の先行再生

Muse返答待ちが `filler_delay_seconds`（既定1.0秒）を超え、まだ1文目が投稿されていない場合、短い相槌（「うん。」「なるほど。」「そうだね。」からランダム）を1回だけ先行再生します。chibiではその場で合成します（事前合成キャッシュ不要）。irodori/edgeでは相槌音声をエンジンロード時（参加時）に合成し `fillers/` にキャッシュします（エンジン・モデル・声の設定が変わると別ファイルになります）。`filler_enabled: false` で無効化できます。echoモードでは出ません。

挨拶もchibiでは入室時にその場で合成して即投稿します（STTロード待ちなし）。irodori/edgeでは挨拶音声を事前合成して `fillers/` にキャッシュし（名前なし挨拶と `greeting_names` に列挙した名前分。実際に使った名前入り挨拶も次回用にキャッシュされます）、キャッシュがある入室ではエンジンロード前でも挨拶だけ先に投稿します。キャッシュは上限（64ファイル／合計32MB）を超えた分を古い順に自動掃除します。
5. 宅内アドオンがそのopusをVCで再生

受け渡し先へのHTTP接続はkeep-aliveで再利用し（HTTPSプロキシ環境ではCONNECT＋TLS。切断時の再送はGETと冪等キー付きPOSTのみ、401時は認証を更新して1回再送）、発話・イベントの検知はロングポーリング（アイドル時 `events` は `wait=25`、アクティブ時 `utterances` は既定 `wait=5`）で即時化します。`wait`未対応の旧統合では自動で通常ポーリング（`hybrid_poll_interval_seconds`／`hybrid_idle_poll_interval_seconds` 間隔）へフォールバックします。一覧取得がHTTPエラー等で失敗した場合は空一覧と誤認せず、カーソルを進めずに次回再試行します。受け側リセット等でIDが巻き戻った場合は検知して再同期し（処理済み・再試行待ちを破棄、イベント側はアイドルへ戻す）、新しいID空間の発話・イベントを再び処理します。

空の文字起こしには返答しません。ログは既定でメタ情報のみです（話者名・ユーザーID・文字起こし全文・返答文は出しません。デバッグで全文が要る場合だけ `debug_log_content: true`、または環境変数 `DEBUG_LOG_CONTENT=1` で明示的に有効化してください）。ログに受信／送信サイズ（KB）と段階計測の内訳が出ます。参加イベントは受信時点を起点にSTTロード／TTSロード／相槌準備／合成／正規化／opus変換／投稿、発話は受信時点を起点に（ロードがあればその分も含め）ダウンロード／文字起こし／Muse返答待ち／合成／正規化／opus変換／投稿を分けて記録します。合成と音量正規化は分けて測ります。あわせて文単位の投稿時刻（`文投稿 N文目: 検知からX.X秒`、相槌は `文投稿 相槌: ...`）も残るため、1文目までの時間を測れます。

### 音量正規化・再再生

合成した返答wav（挨拶・相槌含む）は投稿前に音量正規化され、文ごとの音量ばらつきが揃います。RMSを `volume_target_rms_dbfs`（既定 -18dBFS）に合わせ、ピークが -1dBFS 相当を超えないようゲインを制限してクリッピングを防ぎます。無音に近い音声やmp3等の圧縮形式は対象外です。`volume_normalize_enabled: false` で無効化できます。相槌キャッシュは正規化設定が変わると作り直されます。

「もう一度言って」「もう一回」「聞き取れなかったのでもう一度言って」等の発話では、直前返答の音声を保持しておき、再合成せずそのまま再投稿します（挨拶も対象）。直前返答が無い場合（参加直後や退出後）は通常の返答経路に回ります。

### 定型即答・HA読み取り系の即答

定型発話はClaudeを介さずワーカー側で即答します（Muse待ちなし、museモードのみ）。対象は時刻・曜日（今日／明日）、挨拶への応答、「もしもし」「聞こえてる？」等の定型、現在の天気と明日の天気（HAのweatherエンティティ／`weather.get_forecasts` 読み取り。取得できない場合はClaudeへ回ります）、直近の処理時間（「何秒かかった？」）です。操作系の発話と長い発話は対象外です。マッチした場合はログに `定型即答:` 行が残ります。

HA読み取り系の定型質問も同様に即答します。対象は蓄電池残量、蓄電池の持続時間（「いつまで持つ？」。`battery_capacity_kwh` 設定時のみ、(残量−`battery_floor_percent`)×容量÷消費電力で計算）、発電量、消費電力、買電／売電（スマートメーター、正＝買電・負＝売電）、室温（リビング／寝室）です。操作系の発話（「つけて」「開始して」等）と長い発話は対象外で、状態が取得できない場合も通常のClaude返答へ回ります。マッチした場合はログに `HA即答:` 行が残ります。

センサーは `config.json` の `ha_entities` で実環境のエンティティIDに差し替えてください（既定値は汎用の例で、そのままでは取得できず通常返答へ回ります）。`ha_quick_answers_enabled: false` で無効化できます:

| キー | 既定エンティティ | 内容 |
|---|---|---|
| `battery_soc` | `sensor.example_battery_soc` | バッテリー残量 % |
| `generation_power` | `sensor.example_generation_power` | 直近発電量 W |
| `consumption_power` | `sensor.example_consumption_power` | 消費電力 W |
| `grid_power` | `sensor.example_grid_power` | スマートメーター瞬時電力 W |
| `living_room_temperature` | `sensor.example_living_room_temperature` | リビング温度 °C |
| `bedroom_temperature` | `sensor.example_bedroom_temperature` | 寝室温度 °C |
| `weather` | `weather.example_home` | 自宅の現在の天気・気温 |

### 準備

- Python 3.10〜3.12（`audioop` 使用のため 3.13 以降は不可）。chibi-tts 使用時は Node 22 以上
- 接続先は `bridge_mode` で切り替えます。`config.example.json` を `config.json` にコピーして編集してください（全キーの例が入っています）。秘密は環境変数を推奨します
  - `ha`（既定）: HA側に統合「voice_bridge」が入っていて、宅内アドオンがhybridモードで動いていること。`ha_base_url`（例 `https://ha.example.com`、環境変数 `HA_BASE_URL`）とHA長期アクセストークン（環境変数 `HA_TOKEN` 推奨、または `ha_token` / `ha_token_file`）を設定します。Muse環境では `ha_auth_mode: "dynamic_credentials"` で surrogate 方式も使えますが、配布物単体では不要です（`auto` はトークン優先、無ければ dynamic_credentials があればそれを使います）
  - `relay`: HAなし中継アプリへ `relay_base_url` + Bearerトークン（環境変数 `RELAY_BRIDGE_TOKEN` 推奨、または `relay_token` / `relay_token_file`）で接続します。トークンは16文字以上の強いランダム値が必須で、プレースホルダは拒否されます。平文HTTPで公開アドレス宛ての場合は警告が出ます（https化かLAN/Tailscale等の私的経路を推奨）
- 発話者制限: `allowed_speakers`（表示名）と `allowed_user_ids`（ユーザーID）が空なら全員許可、設定時は一致する発話だけ処理します（不明な発話者は拒否。名前もIDも無い `joined` イベントもアクティブ化しません＝fail-close）。**ID方式（`allowed_user_ids`）を推奨**します。表示名は同名・改名で判定が崩れるため、名前は挨拶・表示用と考えてください。環境変数 `ALLOWED_SPEAKERS` とconfigの2項目は上書きでなくマージされ、各値はカンマ区切り文字列でもリストでも指定できます。宅内アドオンは発話に `user_id`、`joined` に `names` と `user_ids` の両方を送るため、ID方式の許可リストが機能します（受け側の統合/中継が `user_id` を中継することが前提）。表示名の出所はアドオン側で `display_name` に統一されています。他Botの発話は `allow_bots: false`（既定）で除外されます。VCに入れる全員がAIへ指示を送れる状態を避けたい場合は許可リストを設定してください
- 処理失敗（ダウンロード・STTロード・投稿等）は `max_processing_attempts`（既定3回）まで `retry_backoff_seconds`（既定5秒、指数バックオフ）で再試行されます。返答を一部投稿済みの発話は重複防止のため再試行しません。挨拶投稿後にSTTロードで失敗した場合は、挨拶を重ねずアクティブ化だけ再試行します
- 返答POSTには冪等キー（`Idempotency-Key` ヘッダーと `idempotency_key` フィールド）が付き、切断時の再送は冪等なリクエストだけに限られます。キーは発話ID＋用途（返答/挨拶/相槌/再再生）＋文位置＋文から決定的に作るため、処理再試行で同じ文を再投稿しても同じキーになります。受け側（統合/中継）は同じキーの再送を重複として捨て、既存項目を返します（期限切れ項目は重複として返さず新規保存。フィールド・ヘッダー・`client_id` が食い違う場合や形式不正なキーは400）
- `in_reply_to` の契約: 返答POSTの `in_reply_to` は「きっかけになった項目のID」です。通常返答・相槌・再再生では対象の発話ID、参加挨拶では `joined` イベントIDを入れます（IDは発話・返答・イベントで共通の連番なので、種別を問わず一意です）。1つの返答を文単位に分割投稿する場合、全ての文に同じ `in_reply_to` を付けます。受け側（アドオン/中継）は割り込み発話（barge-in）で破棄した返答の `in_reply_to` を覚え、同じ値の後続文を再生せず捨てるため、無関係な返答に同じ値を再利用してはいけません。省略/`null` は「グループなし」で、その返答は割り込み破棄の対象になりません。受け側は参照先項目の存在を確認しません（既に自動削除されている場合があるため）。冪等キーの生成にも `in_reply_to` を含むため、同じ文でもきっかけが違えば別キーになります
- HTTP応答・返答音声には16MB（応答読み取りには120秒の期限もあり）、返答文には `max_reply_chars`、文字起こしには4000文字、発話音声には180秒（opusデコード後も同上限）、一覧APIの1回処理には50件の上限があります。`config.json` は1MiB、トークンファイルは64KiBまでで、超えたものは読まずにエラーとして扱います。一覧APIの `latest_id` や項目IDが壊れている（巨大値・型違い等）場合は採用せず、カーソルが固まらないようにします。溜まった分はカーソルを進めず次回ポーリングで続きを処理します
- SenseVoiceモデルはアーカイブと展開後ファイルのSHA256を検証して配置します（既存キャッシュはhash計算前にサイズ上限でも弾きます）。壊れた既存ファイルは再取得されます。モデル取得にはサイズ上限と全体期限があり、停滞した読み取りも全体期限を超えません（SenseVoice: 300MB／900秒、chibiモデル: ファイルごとの上限／合計600秒、Whisper: 準備全体で1800秒。Whisperの取得サイズ上限はライブラリ側に指定手段が無いため期限のみ）。irodoriの初回モデル取得はキャッシュ増加量に上限（3GB）があり、超えるとworkerを停止します。文字起こし1回にも音声長に応じた期限（30〜600秒）があり、期限超過した発話は捨てて次へ進みます。opus変換のffmpegへは最小環境だけを渡します
- TTS worker（chibi/irodori）が無言で固まってもタイムアウト（chibi 60秒 / irodori 合成300秒）で終了・再起動して1回再試行します。worker へ渡す環境変数は許可リスト方式（PATH・HOME・ロケール等のみ。プロキシは irodori のモデル取得時のみ）で、トークン等の秘密は継承しません

### WebSocket経路（HA方式、既定有効）

`bridge_mode: "ha"` では、ワーカーからHA統合の `wss://<HAホスト>/api/voice_bridge/ws` へWebSocket接続します（`ws_enabled` 既定 `true`、`false` で無効化。向きは従来のhttpsと同じで、暗号化はHAのhttps証明書、新しいポートは開きません。`ws_url` 未指定時は `ha_base_url` から導出します）。

- 統合→ワーカー: 発話・イベント新着と `transcript_partial` をpush受信します（音声発話はメタ情報のみで、本体は従来どおりhttpsで取得）
- ワーカー→統合: 返答文・相槌を `reply_sentence` / `filler` フレームで送り、統合が保存します（冪等キーはhttps投稿と同じ値のため重複登録なし。保存でアドオンのロングポーリングが即起きます）
- 認証: 管理者長期アクセストークン。実トークンをワーカーが直接持たない環境（プロキシ側で認証ヘッダーを差し替える方式など）では、既存https経路で統合から短命（60秒）・単回使用の `ws_token` を接続のたびに取得します（`POST /api/voice_bridge/ws_token`、統合0.1.6以上、管理者認証必須、発行レート制限あり、統合側はハッシュのみ保持）。実トークンをワーカー側ファイルへ取り出す必要はありません
- 切断時は再接続バックオフし、その間は従来のhttpsポーリング／投稿で継続します。統合が旧版（0.1.6未満）では `ws_token` 取得失敗のログを出してhttps経路のまま動きます
- アドオン↔統合は従来どおりSupervisor内部HTTP＋返答ロングポーリングです
- 2026-12-21に実機確認済みです（ws_token取得→WS接続→挨拶・返答投稿。投稿自体は0.00秒でした。返答全体の遅さが残る場面の内訳は返答担当の起床待ちで、輸送路ではありません）

### TTSエンジン（chibi-tts 既定）

`tts_engine` は `chibi`（既定）/ `irodori` / `edge` から選べます。

- **chibi**: Node常駐ワーカー（`chibi_worker.mjs`、JSON Lines）が公式npm `chibi-runtime@0.1.0`（Apache-2.0、Node 22以上、`package.json`/`package-lock.json` で固定）のWASMで合成します。声は `chibi_voice`（`mio` 既定 / `yamato`）、24kHzモノラルwavを既存経路（音量正規化→opus変換→投稿）へ渡します。実測（2026-12-19、VM）: ロード約0.28秒（Node起動含む）、12文字の合成約0.17〜0.22秒、37文字で約0.67秒。相槌・挨拶・定型即答・本返答すべてchibiで合成します。声クローンや感情タグは使えません
- **irodori**: 従来どおりirodori-cpu（声クローン可、ロード約12秒）。`irodori_*` 設定が効きます
- **edge**: edge-tts（オンライン、読み上げ文が外部送信されます）。出力には16MBの上限があり、書き込み中に超えたら打ち切ります

chibiの初回セットアップは `run_hybrid.sh` が自動で行います（Node 22以上の確認、`node_modules` が無ければ `npm ci`、モデルが無ければ公式Hugging Faceから取得してSHA256検証）。手動で行う場合:

```sh
cd <vm-workerの配置先>  # このREADMEのあるディレクトリ
npm ci   # chibi-runtime@0.1.0
mkdir -p models/chibi/chibi-tts/chibi-runtime models/chibi/chibi-yomi/chibi-runtime
curl -fL -o models/chibi/chibi-tts/chibi-runtime/chibi-tts-int4.gguf \
  https://huggingface.co/simulacra-inc/chibi-tts/resolve/dbf18c4be44f3f77beb3187d861aacb60336462f/chibi-runtime/chibi-tts-int4.gguf
curl -fL -o models/chibi/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf \
  https://huggingface.co/simulacra-inc/chibi-yomi/resolve/d76d99c3c193db5bdd3086cb1723e80fb70749fd/chibi-runtime/chibi-yomi-int4.gguf
curl -fL -o models/chibi/chibi-yomi/words.tsv \
  https://huggingface.co/simulacra-inc/chibi-yomi/resolve/d76d99c3c193db5bdd3086cb1723e80fb70749fd/words.tsv
sha256sum models/chibi/chibi-tts/chibi-runtime/chibi-tts-int4.gguf \
          models/chibi/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf \
          models/chibi/chibi-yomi/words.tsv
# 期待値:
# 1679d028b8a70e3fe5838b1b96be94ec3f97dd375dfd7122b038b9cdd1004fe2  chibi-tts-int4.gguf (3,100,096 bytes)
# a3257c28c7c8666c9918bcd59e9865098d94382af58bb515198816bade85a873  chibi-yomi-int4.gguf (6,764,960 bytes)
# 81fe65501b38d1428b8b23b721163d4cd80a2add9789f30fa1b66f799c0e5c3e  words.tsv (193,974 bytes)
```

モデル配置先は `chibi_model_dir`（既定 `models/chibi`）で変更できます。`models/` と `node_modules/` は `.gitignore` 対象です。VM置換・再起動後も `run_hybrid.sh` が依存とモデルを揃えるため、自動復旧（watchdog）経由でもchibiで戻ります。
- irodoriパラメータ実測（2026-12-19、PDD2＋カスタム声ファイル、約4秒の文の合成中央値）: int8はスレッド2/4とも0.98秒、8で1.19秒。bf16は1.60〜2.00秒、f32は3.30〜4.71秒。int8が最速で音質も現行どおりのため `irodori_precision: "int8"`、`irodori_threads: 2`（4と同速でCPU占有が少ない）を採用

### 起動・停止

```sh
cd <vm-workerの配置先>  # このREADMEのあるディレクトリ
./run_hybrid.sh            # フォアグラウンド起動 (Ctrl+Cで停止)
nohup ./run_hybrid.sh > hybrid.log 2>&1 &   # バックグラウンド常駐
./run_hybrid.sh --self-test   # オフライン単体確認 (接続しない。稼働中でも実行可)
./run_hybrid.sh --check-deps  # 依存確認のみ (導入・起動しない。稼働中でも実行可)
```

起動時はPython依存（`numpy` / `sherpa-onnx` / `faster-whisper` / `edge-tts`）を確認し、不足があれば `requirements.txt` をインストールします。必須かどうかは設定で決まります（`stt_engine: whisper` なら `faster-whisper`、`tts_engine: edge` なら `edge-tts` が必須。使わない依存の不足は警告のみで起動を止めません）。`ffmpeg` が無い場合はopus変換を省略してwavのまま送ります（`reply_format: wav` では警告も出しません）。

起動時の初期取得（最新ID・直近一覧）に失敗しても落ちず、両方取れるまで5秒間隔で再試行します。起動時点より古い発話には反応しません。ただし再起動時に既にVC参加中だった場合に備え、最後のイベントが `startup_joined_max_age_seconds`（既定600秒）以内の `joined` なら参加中としてアクティブ化し、挨拶を返します。`joined` がそれより古くても、直近（同じ秒数以内）に発話があれば長い会話の途中の再起動とみなして参加中扱いにします。最後が `left`・イベント無し・古い `joined` のみ（アドオン異常終了で `left` が来なかった残骸の可能性）ではアイドルで待ちます。参加イベントには挨拶（アドオンが参加者名を送れば「〇〇さん、聞こえています。話しかけてください。」と名前で呼びかけ、名前が無ければ従来の挨拶）、発話には既定でClaude連携（`muse_queue/` 経由）の返答を返します。Muse側は `muse_queue/requests/` を監視し、上記「Muse返答キュー仕様」の手順で `.part` へ文単位に追記し、完成したら `.txt` を書いてください。

## 自動復旧（ハイブリッド方式ワーカー）

常駐・自動復旧の仕組みは環境に合わせて用意してください。例: systemd user service、cronや監視スクリプトによる生存確認＋再起動、エージェント環境の定期hook（生存確認して停止時のみ再起動、再起動にはクールダウンを付ける）など。マシン再起動・置換後も自動で戻るようにしておくと、venvが消えていても `run_hybrid.sh` が再作成し、chibiのNode依存・モデルも再取得します。
二重起動は `run_hybrid.sh` の flock（`.hybrid_worker.lock`）とワーカー本体のロック（`.hybrid_worker.py.lock`、`hybrid_worker.py` 直接起動でも有効）で防止します。既に稼働中なら即終了します。

## Tailscale経由で中継アプリへ接続する

中継アプリがモバイル回線の端末などで、IPアドレスへ直接接続できない場合は、Tailscaleで同じネットワーク（tailnet）に参加してください。

1. 中継アプリの端末とVMワーカーの両方を同じアカウントのtailnetに参加させる
2. ワーカーの `relay_base_url` を `http://<端末のTailscale IP>:8765` にする（100.x.x.x）
3. ワーカーを再起動する

注意:
- ワーカーは環境変数 `https_proxy` / `HTTPS_PROXY` があれば、http接続でもプロキシへCONNECTして接続します（TLSラップなし）。https接続も従来どおりプロキシ経由です
- 実行環境によってはtailnet接続専用のプロキシポートがあります。その場合は `https_proxy` のポートをtailnet用に合わせてください。通常のプロキシポートではtailnetへ届かないことがあります
- プロキシ経由でもbridge_tokenのBearer認証はそのまま使われます

Muse側で用意する設定（ワーカー設定、Tailscale、返答担当、入退室・常駐）のまとめは、公開版トップREADMEの「Muse側の設定事項」を参照してください。
