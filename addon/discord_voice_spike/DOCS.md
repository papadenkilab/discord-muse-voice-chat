# Discord Voice Spike（Home Assistant ローカルアドオン）v0.1

Discordボイスチャットの耳と口を担うアドオンです。既定の `hybrid`
モードでは、VC参加者の発話を HA統合 voice_bridge 経由で外部ワーカーへ
渡し、返答音声を再生します。宅内完結の `conversation` モード
（SenseVoiceで文字起こし、irodori-cpuで定型返答を読み上げ）と、
第1段階の「参加→ビープ→録音」スパイクもモード切替で残してあります。

**トークンはチャットに貼らないでください。** アドオンの設定画面でだけ入力します。

## モード

- `hybrid`（既定）: 宅内は耳と口だけ。VCには常駐せず、対象VCにBot以外のメンバーが
  入ったらBotも参加し、全員退出したらBotも退出します（入退室検知。
  起動時に既に人がいれば参加します）。参加中だけ受信・返答ポーリングを行い、
  発話音声そのものを
  HA統合 **voice_bridge** のAPI（アドオンからSupervisor経由で
  `http://supervisor/core/api/voice_bridge/...`）へPOSTします。
  文字起こしと返答合成はVM側ワーカーが行い、返答音声（opus/wav）を同APIへ
  登録すると、宅内側がロングポーリング（wait=25）で
  即時に検知してVCで再生します（未対応統合では0.3秒間隔ポーリングに
  自動フォールバック）。返答が文単位で複数届いても順序どおり再生し、
  再生中に次の返答を先読みダウンロードします。
  発話は16kHzモノラル化し、既定ではopus 24kbpsに圧縮して送ります
  （設定 `utterance_format`: auto/opus/wav。ffmpeg失敗時と、統合が旧版でopusをHTTP 400で拒否した場合はwavへフォールバック）。opus発話には統合 `voice_bridge` 0.1.1以上が必要です。
  送信サイズは48kHzステレオの
  1/6です（VM側SenseVoiceは16kHzモノラル前提のため精度影響なし）。
  Discordテキストチャンネルへの投稿は一切しません。
  宅内STT（SenseVoice/whisper）もTTS（irodori/edge）も読み込まないため、
  宅内モデルは不要です（cleanup有効時はhybrid起動時にSTT/TTS両キャッシュが
  削除されます。残したい場合は `cleanup_unused_models: false`）。
  VC参加時は `{"type": "joined", "names": ["参加者の表示名", ...], "user_ids": ["参加者のユーザーID", ...]}`（Bot以外のメンバー。名前は挨拶用、IDはVMワーカーの許可リスト判定用）、全員退出でBotが退出するときは
  `{"type": "left"}` イベントを送るので、VM側はそれを見て挨拶音声を返したり
  監視を止めたりできます。再生中でも割り込み発話に対応します（下記）。
  参加前の古い返答は再生しません
- `conversation`: VCに常駐。話しかけると宅内で文字起こしして相槌を読み上げます。
  読み上げ中でも割り込み発話に対応します（下記）。
  **参加判定はしません**（誰もいなくても、`allowed_user_ids` 許可外の人
  だけがいても常駐します）。`allowed_user_ids` はこのモードでは
  「誰の発話を処理するか」だけを決め、許可外の発話はVAD・文字起こしの
  前に破棄されます。参加自体を許可者の有無で制御したい場合は
  `hybrid` を使ってください（理由は下記プライバシー欄）
- `spike`: 1回だけ実行。ビープ音再生→`record_seconds` 秒録音→
  `share/discord-voice-spike/<ユーザーID>.wav` に保存して待機

## 割り込み発話（バージイン）

返答の再生中も録音・発話判定を続け、ユーザーの声を検知したら再生を止めて
その発話を通常どおり処理します。未再生のままキューに残っていた古い返答
（文単位の続きを含む）も破棄します。`conversation` / `hybrid` 共通です。

自分の再生音が相手のマイクに回り込んで誤停止しないよう、割り込み判定は
通常の発話判定より高めの音量しきい値で0.4秒以上の有声を要求し、再生開始
直後の0.5秒は判定しません。`vad_engine: silero` の場合は音量に加えて
Silero判定（発話区切りと共有する1モデル）も要求し、非音声ノイズでの誤停止を
減らします（回り込んだ再生音自体は音声なので、主対策は音量しきい値と
再生開始直後の猶予です）。スピーカー使用時などに誤停止が起きる場合は
`barge_in_enabled: false` で従来の半二重（再生中は録音を捨てる）に戻せます。

## 発話判定（VAD）

既定は Silero VAD（学習済みモデル `silero_vad.onnx` 約0.6MBを同梱、
既存依存の sherpa-onnx で実行。追加ダウンロードなし）。音量だけの
エネルギーVADより小さい声を拾い、非音声ノイズで誤って開始しにくいため、
無音確定を0.45秒→0.3秒に短縮しています。文中の短い間で切れすぎる場合は
`vad_silence_seconds: 0.45` 等に上げるか、`vad_engine: energy` で従来の
エネルギーVAD（無音確定0.45秒）に戻せます。Sileroの読み込みに失敗した
場合は警告ログを出してエネルギーVADで続行します。Sileroモデルは
話者ごとに1つだけ生成し、発話区切りと割り込み判定で共有します。
同時話者は最大64人で、全員発話中の場合は新規話者を受け付けません
（無制限に追加しません）。

## 文字起こしエンジン

`stt_engine` で切り替えます。HAミニPCでの実測（2026-12-18）:

| エンジン | 文字起こし時間 | 精度 | 備考 |
|---|---|---|---|
| `sensevoice`（既定） | 約1秒（返答まで5〜7.5秒、うちTTSが4〜6秒） | 良好 | SenseVoice int8。初回にモデル約156MBをダウンロード |
| `whisper` + `small` | 12〜24秒（返答まで17〜29秒） | そこそこ | 遅すぎて会話にならない |
| `whisper` + `base` | 約4秒（返答まで約9秒） | 微妙（早口が崩れる） | |
| `haas` | J4205実測 RTF 0.62〜0.82（int8 intended、threads=4） | Haas-ja-v1.5（CER約5.1%公称） | ONNX Runtime int8（非公式変換）。`haas_mode: intended`（既定）でフィラー除去、`verbatim` で発話どおり。初回にモデル約628MBをダウンロード（SHA256検証、メモリ約1.5GB）。AVX2なしCPU（Pentium J4205等）・aarch64でも動作 |

SenseVoice のモデル取得に失敗した場合は、自動で whisper に切り替えず
エラーで止まります（原因が隠れるため）。ログを確認してください。
ダウンロードしたアーカイブと展開後のモデルファイルはSHA256で検証し、
既存キャッシュが壊れている場合も再取得します。

## 読み上げエンジン

`tts_engine` で切り替えます。

| エンジン | 合成時間 | 備考 |
|---|---|---|
| `irodori`（既定） | 開発環境（AVX-512あり）で短文0.5秒。HA実機は要測定 | irodori-cpu v0.2.0（公式リリースをSHA256検証して同梱）。初回にモデル約1.65GBをダウンロードし `/data` にキャッシュ。メモリ目安 約1〜2GB。読み上げ文の外部送信なし |
| `edge` | 実機で約4〜6秒（返答まで5〜7.5秒の主因） | edge-tts（Microsoftオンライン）。読み上げ文が外部送信される |

- irodori の声は、未設定だとモデル任せの声（毎回変わる場合あり）。
  自分の声で読ませたい場合は `.voice.gguf` を Samba の share フォルダに置き、
  `irodori_voice_file` にそのパス（例 `/share/voice/main.voice.gguf`）を設定します。
  声ファイルはZIPに含まれていません
- `irodori_model` は既定 `irodori-tts-v5-mf`（高速版）。
  `irodori-tts-v5-pdd4` / `-pdd2` も選べます（モデルごとに約1.7GBダウンロード）
- `irodori_threads` は 0 で自動。HAが重くなる場合は 2 等に減らしてください
- `irodori_precision` は既定 `f32`。精度とカーネルの関係に注意してください:
  AVX-512 の無い CPU（例: 何年も前の低スペックCPU）では `int8` の高速カーネルが使えず
  plain カーネルに落ち、合成が64〜83秒かかりました（実測。ログに
  `kernels: plain ... int8` と出ます）。`f32` なら AVX2 カーネルが効く可能性があり、
  まず `f32` で再測定してください。逆に AVX-512 のある CPU では `int8` が最速です
  （開発環境で短文0.5秒）。`bf16` も選べます
- irodori の準備に失敗した場合は自動で edge に切り替えずエラーで止まります

## プライバシーについて（重要）

- 音声の文字起こしは **HA宅内で完結** します（SenseVoice / faster-whisper / Haas、外部送信なし）
- 読み上げは既定の irodori なら **宅内で完結** します（外部送信なし）
- `tts_engine: edge` の場合、読み上げ文は **edge-tts（Microsoftのオンラインサービス）へ送信** されます
- 既定の返答は発話内容を含まない相槌（「はい、聞こえました」等）だけです。
  `reply_echo_transcript: true` にすると「『〜』と聞こえました」と復唱します。
  edge 使用時は **発話内容が外部送信される** ことを理解したうえで有効にしてください
- `conversation` 常駐中はVCの発話を常に聞いています（無人でも、
  許可外の人だけがいても参加したままです）。`hybrid` は
  対象メンバーがVCにいる間だけ参加して聞きます。いずれも
  参加者に分かる形で使い、不要なときはアドオンを停止してください。
  なお、この参加判定の違いは実装に合わせて本READMEを修正したもので、
  実装は変えていません。理由: `conversation` は常駐そのものが仕様
  （起動時の挨拶・即応）で、入退室判定を入れると `hybrid` との
  役割分担が崩れるためです。許可外の発話は受信直後に破棄され
  VAD・文字起こし・保存には進みませんが、BotがVCにいて音声
  パケット自体を受信する点は変わりません
- ログには話者名・ユーザーID・文字起こし全文・返答文を出しません
  （秒数・文字数・発話ID等のメタ情報のみ）。デバッグで全文が要る
  場合だけ `debug_log_content: true` で明示的に有効化できます
  （既定 `false`）。ただし `hybrid` では話者名（挨拶用）と
  ユーザーID（VMワーカーの発話者許可リストID方式の判定用）が
  voice_bridge API へ送られます（ログには出しません）
- `allowed_user_ids` を設定すると、許可外の人の発話は処理されません。
  参加判定に使うのは `hybrid` だけです（許可された人がいる間だけ
  参加し、許可外の人だけがVCにいてもBotは参加しません）。
  `conversation` は常駐のため参加判定には使われず、発話の処理可否
  だけを決めます。`spike` も参加判定はせず、許可外の音声を保存
  しません。全項目が不正なIDの場合は
  全員許可に倒れず全員拒否します（fail-close）。
  `voice_recv` のDEBUGログは既定で抑制され（調査時のみ
  `SPIKE_DEBUG_VOICE_RECV=1`）、例外メッセージ経由の個人情報も
  ログに出しません。返答再生のffmpegへは最小環境だけを渡します（親プロセスの環境変数は差し替えません）。返答音声のダウンロードは部分読みでも全量を読み切り、壊れた返答ID（巨大値・型違い等）は採用しません。edge-tts の出力には16MBの上限があり、書き込み中に超えたら打ち切ります。spike モード終了後の待機中もアドオン停止（SIGTERM）で終了します。子プロセスがSIGTERMに応じない場合は5秒後にSIGKILLへエスカレーションします（停止要求が2回目なら即時）。
  文字起こし1回には音声長に応じた期限があり、irodori初回モデル
  取得はキャッシュ増加量に上限（3GB）があります

## 1. 音声専用の別Botを作る

既存の Bot（muse）とは分けてください。

1. [Discord Developer Portal](https://discord.com/developers/applications) で
   **New Application**（名前は例：`muse-voice`）
2. 左メニュー **Bot** → **Reset Token** でトークンを表示し、控える
3. 特権インテント（SERVER MEMBERS / MESSAGE CONTENT / PRESENCE）は
   **どれも不要**です
4. 左メニュー **OAuth2 → URL Generator** で招待URLを作る
   - Scopes: `bot`
   - Bot Permissions: **チャンネルを表示／接続（Connect）／発言（Speak）／
     ボイスアクティビティを使用（Use Voice Activity）**
   - `hybrid` モードでも追加権限は不要です（受け渡しはHA統合 voice_bridge
     API経由で、Discordテキストチャンネルへは投稿しません）
   - 生成されたURLを開いて、自分のサーバーに追加する
5. Discord の設定 → 詳細設定 → **開発者モード** をONにして、
   参加させたいボイスチャンネルを右クリック → **チャンネルIDをコピー**

## 2. アドオンを配置する（新規）

1. ZIP を展開し、中の `discord_voice_spike` フォルダごと、
   Samba 共有などで HA の **`/addons/`** フォルダへ置く
   （最終形：`/addons/discord_voice_spike/config.yaml` がある状態）
2. HA の **設定 → アドオン → アドオンストア** を開き、
   右上のメニュー（︙）から **再読み込み** を選ぶ
3. 一覧の上部「ローカルアドオン」に **Discord Voice Spike** が出るので開いて
   **インストール**（初回はイメージのビルドが走るため、数分かかります）

## 2'. 旧バージョンからの更新

更新順序: **統合 `voice_bridge`（0.1.1以上、opus発話対応）→ アドオン** の順に更新してください。統合が旧版のままでもアドオン0.1.3以降は発話をwavへフォールバックしますが、opus圧縮は効きません。統合を更新したらアドオンを再起動するとopus送信に戻ります。

1. アドオンを **停止** する
2. Samba 等で `/addons/discord_voice_spike/` の中身を新しいZIPの中身で
   **上書き** する（フォルダごと差し替えでOK。設定とトークンは
   アドオン側に保存されているので消えません）
3. アドオン画面で **再ビルド**（右上メニュー）するか、一度アンインストールせずに
   更新表示が出れば **更新** を押す。依存関係が増えているため、
   ビルドに前回より時間がかかります（数分〜）
4. 設定タブに新しい項目（`mode` 等）が増えていることを確認して保存し、開始

## 3. 設定して実行する

設定タブの項目:

| 項目 | 既定 | 説明 |
|---|---|---|
| `bot_token` | （必須） | 手順1で控えたトークン |
| `voice_channel_id` | （必須） | 参加するVCのID |
| `allowed_user_ids` | （空=全員） | 発話を受け付けるユーザーID（カンマ区切り。開発者モードでユーザーを右クリック→IDをコピー）。設定すると許可外の発話は無視します。参加判定に使うのは `hybrid` だけで（許可された人がいる間だけ参加）、`conversation`（常駐）と `spike` では発話の処理・保存可否だけを決めます。他Botの発話は常に無視します。家族以外が入れるVCでは設定を推奨します（音声がAIへの指示になるため）。全項目が不正なIDの場合は全員許可に倒れず全員拒否します（fail-close）。許可判定は表示名でなくID方式が推奨です（同名・改名で崩れないため。表示名は `display_name` に統一） |

`allowed_user_ids` の既定（空=VC内の人間全員を許可）は、既存の
利用者が更新で突然無反応にならないよう互換性のために維持して
います。未設定の場合は起動ログに警告が出ます。信頼できる人だけが
入れるVCを想定した既定なので、それ以外では必ず設定してください。
| `mode` | `hybrid` | `hybrid`（VM連携・入退室検知で自動参加/退出）/ `conversation`（宅内常駐・参加判定なし）/ `spike`（録音テスト） |
| `stt_location` | `worker` | hybrid時の文字起こし場所。`worker`（音声送信・VM側文字起こし）/ `ha`（宅内文字起こししてtranscriptだけ送信。統合0.1.3以上＋ワーカー更新が必要。ワーカー `stt_location: "ha"` 推奨） |
| `stt_engine` | `sensevoice` | `sensevoice`（高速）/ `whisper`（精度優先の代替）/ `haas`（Haas-ja-v1.5 ONNX int8、intended対応） |
| `haas_quant` | `q8_0` | 廃止（アドオン側HaasのONNX int8化に伴い無視。ワーカー側Haasでのみ有効） |
| `haas_threads` | `0` | Haas推論スレッド数。`0`=自動（最大4）、1〜8指定可。J4205級では4が目安 |
| `haas_mode` | `intended` | `intended`（フィラー除去）/ `verbatim`（発話どおり） |
| `whisper_model` | `small` | `stt_engine: whisper` のときだけ有効。`tiny`/`base`/`small`/`medium` |
| `tts_engine` | `irodori` | `irodori`（宅内合成）/ `edge`（外部合成）/ `chibi`（宅内合成。hybrid時はtext返答を宅内合成） |
| `chibi_voice` | `mio` | `tts_engine: chibi` のときの声（`mio` / `yamato`） |
| `tts_voice` | `ja-JP-NanamiNeural` | `tts_engine: edge` のときの声。例 `ja-JP-KeitaNeural` |
| `irodori_model` | `irodori-tts-v5-mf` | irodori のモデル |
| `irodori_voice_file` | （空） | `.voice.gguf` のパス（例 `/share/voice/main.voice.gguf`）。空ならモデル任せの声 |
| `irodori_threads` | `0` | 合成スレッド数。0で自動 |
| `irodori_precision` | `f32` | 合成精度。AVX-512なしCPUでは `f32`、ありでは `int8` が速い |
| `reply_echo_transcript` | `false` | 復唱返答。外部送信の注意は上記参照 |
| `debug_log_content` | `false` | 話者名・文字起こし・返答文をログに出す（デバッグ用）。既定はメタ情報のみ |
| `log_level` | `normal` | ログ量。`quiet`（警告・エラーと参加/退出のみ）/ `normal`（主要イベントと計測、ライブラリINFOは抑制）/ `verbose`（ライブラリINFOと詳細診断も出す） |
| `barge_in_enabled` | `true` | 割り込み発話対応。`false` で従来の半二重（再生中は録音を捨てる） |
| `duplex_mode` | `duck` | 相槌と割り込みの段階判定。`duck`（再生中の短い発話は音量を下げ、長く続けば割り込み）/ `off`（従来どおり発話開始で即停止） |
| `duck_volume` | `0.3` | 相槌判定中の再生音量（0〜1） |
| `barge_in_seconds` | `0.8` | 再生中の発話がこの秒数続いたら割り込みとして停止・破棄する |
| `echo_guard_factor` | `1.25` | スピーカー前提のエコーガード。再生中は割り込み判定閾値をこの倍率に上げる |
| `echo_grace_seconds` | `0.3` | 再生開始直後のこの秒数は割り込み判定しない |
| `filler_enabled` | `false` | 相槌フィラーの事前合成キャッシュ（opt-in）。返答待ちが続いたら再生する |
| `filler_delay_seconds` | `2.5` | フィラーを再生するまでの返答待ち秒数 |
| `partial_enabled` | `false` | 部分文字起こし送信（opt-in、宅内STT時のみ）。長文発話の途中経過を送る。ワーカーは現時点では記録のみ |
| `vad_engine` | `silero` | 発話判定。`silero`（学習済みモデル同梱、小さい声・ノイズに強い）/ `energy`（従来の音量しきい値） |
| `vad_silence_seconds` | `0` | 無音確定秒数。`0` で自動（silero: 0.3秒 / energy: 0.45秒）。文中で切れすぎる場合は `0.45` 等に上げる。`0.2` に下げると発話終了検知が0.1秒早くなるが文中の短い間で切れやすくなる |
| `record_seconds` | `15` | spike モードの録音秒数 |
| `cleanup_unused_models` | `true` | 起動時に使っていないモデルキャッシュを自動削除する（下記） |

### モデルキャッシュの自動削除

モデルはアドオンの `/data` にキャッシュされますが、切り替えるたびに
溜まらないよう、起動時（モデル読み込み前）に使っていないものを
自動で削除します（`cleanup_unused_models: false` で無効化できます）。

- `stt_engine: sensevoice` のとき whisper のキャッシュを全削除。
  `whisper` のときは SenseVoice のキャッシュを削除し、whisper は
  選択中サイズ以外を削除
- `mode: hybrid` かつ `stt_location: worker` のとき SenseVoice・whisper・Haas・irodori の全キャッシュを削除
  （残したい場合は `cleanup_unused_models: false`）。`stt_location: ha` のときは選択中STTのキャッシュを残します
- `tts_engine: edge` のとき irodori のキャッシュを全削除。
  `irodori` のときは選択中 `irodori_model` 以外を削除
- どのモデルか判定できないファイルは消しません（安全側）
- 削除したものと解放容量はログに出ます。削除に失敗しても起動は続行します
- モデルを切り替えて元に戻す場合は、そのモデルの再ダウンロードになります
- spike モードでは掃除しません

1. 設定を保存し、アドオンを **開始** する
2. **初回だけ** モデルをダウンロードします
   （SenseVoice 約156MB＋irodori 約1.65GB）。
   回線によっては数分かかります。
   ログに「モデル読み込み完了」が出るまで待ってください
   （モデルはアドオンの `/data` にキャッシュされ、次回からは速くなります）
3. Bot がVCに参加して「聞こえています。話しかけてください」と言ったら、
   ふつうに話しかける。0.3秒ほど黙ると発話が確定し、
   （VADは既定でSilero、無音確定0.3秒。conversation/hybrid共通。
   文中の短い間でも区切られる場合は `vad_silence_seconds` を上げてください）
   数秒後に相槌が返ります
4. ログタブに文字起こしの文字数と所要時間
   （発話終了→文字起こし→返答再生）が出ます
5. 終わったらアドオンを **停止** する（BotがVCから退出します）

## hybridモードの手順

前提: HA統合 **voice_bridge** がインストール・設定済みであること
（受け渡しAPIを提供する統合。アドオンは `homeassistant_api: true` で
Supervisor経由のHA Core APIアクセスを使います。これは Supervisor 自体の
APIを使う `hassio_api` とは別物です。voice_bridge APIは管理者限定のため、
統合は同梱のv0.1を使ってください。不正な `after`/`wait`
の400拒否、統合削除時の保存データ削除、冪等キー
（`idempotency_key` / `Idempotency-Key`。再送で返答が二重再生
されない）が入りました）。

1. Botの追加権限は不要です（VC用の表示／接続／発言／ボイスアクティビティのみ）
2. 設定で `mode: hybrid`（既定）を確認して保存・開始する。
   家族以外が入れるVCでは `allowed_user_ids` も設定してください。
   `stt_location: worker`（既定）では `stt_engine` 等のSTT設定は無視されます。`stt_location: ha` にすると宅内で文字起こししてtranscriptだけを送ります（統合0.1.3以上＋ワーカー更新が必要。旧統合ではHTTP 400を検知して音声送信へフォールバック）。`tts_engine: chibi` の場合だけ、ワーカーのtext返答（ワーカー側 `reply_delivery: "text"`、統合0.1.2以上）を宅内で合成します。それ以外のTTS設定は無視されます。
   cleanup有効だとSTT/TTS両キャッシュが削除されるので、残したい場合は
   `cleanup_unused_models: false` にしてください
3. BotはVCに常駐しません。対象VCにBot以外のメンバーが入るとBotも参加し、
   voice_bridge へ `{"type": "joined", "names": [...],
   "user_ids": [...]}` イベントが送られます（名前は挨拶用、IDは
   VMワーカーの許可リストID方式判定用）。発話POSTにも話者名と
   `user_id` が付きます。
   VM側ワーカーはこれを見て挨拶の返答音声を登録してください。
   全員退出するとBotも退出して `{"type": "left"}` が送られ、
   返答ポーリングも止まります（無人時はGateway接続のみで待機）
4. 話しかけると発話音声（16kHz/16bit/モノラル wav、48kHzステレオの1/6サイズ）が
   `POST /api/voice_bridge/utterance` へ送られます。VM側が文字起こしして
   返答音声（opus推奨、wavも可）を登録すると、宅内側が
   `GET /api/voice_bridge/replies?wait=25` のロングポーリングで検知し、
   ダウンロードしてVCで再生します（拡張子はfilename情報または中身で判定。
   wait未対応の旧統合では0.3秒間隔ポーリングに自動フォールバック）
5. 返答が来ない場合は、voice_bridge統合が有効か、VM側ワーカーが
   起動しているか、アドオンログに `voice_bridge ポーリングエラー` が
   出ていないかを確認してください

## 4. 結果の渡し方

うまくいかないときは、アドオンのログ全体を Muse へ渡してください
（**トークンは含めない**）。spike モードの wav は Samba の share フォルダの
`discord-voice-spike/` にあります。

## うまくいかないとき

- ローカルアドオンに出てこない → フォルダの置き場所
  （`/addons/discord_voice_spike/config.yaml`）と、ストアの再読み込みを確認
- ログに「未設定の項目があります」→ 設定タブで保存してから再起動
- Bot が参加してすぐ退出を繰り返す → DAVE 非対応の症状。ログ全体を渡してください
- 文字起こしが空ばかり／相槌が返らない → ログの文字起こし行を確認。
  `vad_engine: energy` の場合は小さい声だと音量しきい値で切れないことが
  あります（既定の `silero` は小さい声にも反応します）。Sileroで
  誤分割・誤検知が多い場合は `vad_engine: energy` に戻せます
- hybridで `voice_bridge ポーリングエラー` が出る → voice_bridge統合が有効か、アドオンを再ビルドして `homeassistant_api` が反映されているか確認
- `Missing Permissions` → 招待時の権限と、そのVC自体の権限上書きを確認
- 再生が勝手に止まる → 再生音のマイク回り込みによる割り込み誤検知の可能性。
  ヘッドホンを使うか、`barge_in_enabled: false` で無効化してください

## 権限について（homeassistant_api / share）

`config.yaml` では次の2つを常時有効にしています。HAアドオンの権限は
モード別に切り替えられず、フォルダ単位でしか指定できないため、
最小化には限界があり、以下の理由で現行のままにしています。

- `homeassistant_api: true`: `hybrid` モードで voice_bridge 統合の
  APIへ Supervisor トークンで接続するために必要です
  （`conversation` / `spike` では使いませんが、モードで権限を
  切り替える仕組みが無いため常時有効です）。トークンは起動時に
  読み取ったあと子プロセスの環境変数から除去し、ログにも出しません。
  これを外す場合は、代わりにHAの長期アクセストークンを設定項目で
  受け取る形への変更が必要になります
- `share:rw`: `spike` モードの録音wavを Samba の share フォルダ
  （`discord-voice-spike/`）へ保存して取り出せるようにするためと、
  `irodori_voice_file` の声ファイルを share から読めるようにするため
  です。`hybrid` / `conversation` の通常動作では share へ書き込み
  ません（声ファイルの読み取りのみ）。HAの `map` はフォルダ全体の
  読み書き指定しかできず、サブフォルダ単位やモード単位には
  絞れません。share に置いた他ファイルもアドオンから読み書き
  できる点は理解したうえで使ってください

## 注意

- ポートは開けません。トークンは HA のアドオン設定の中だけに保存されます
- ライブラリの版は実機確認済みの組み合わせに固定しています
  （discord.py 2.7.1 / davey 0.1.6 / discord-ext-voice-recv 0.5.2a179 /
  sherpa-onnx 2.0.4 / faster-whisper 1.2.1 / edge-tts 7.4.2 / irodori-cpu 0.2.0）
