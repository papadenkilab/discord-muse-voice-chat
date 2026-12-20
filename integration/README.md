# Voice Bridge（Home Assistant カスタム統合）

Discordボイス ハイブリッド方式の音声受け渡し専用統合です。
宅内アドオン（耳と口）と外部ワーカー（文字起こし・返答合成）が、
Discordのテキストチャンネルへ投稿することなく、Home Assistant経由で
発話wav・返答wav・イベントを受け渡します。

新しいポートは開けません。既存のHome Assistant REST API配下に
エンドポイントを追加し、認証は通常のHA認証です
（アドオンはSupervisorトークン、外部ワーカーは長期アクセストークン）。
発話音声は会話そのもので、返答注入はBotにVCで喋らせる操作のため、
**全APIは管理者アカウント限定**です（非管理者のHAユーザーでは使えません。
外部ワーカーの長期アクセストークンは管理者ユーザーのものを使ってください）。

## インストール

### HACS（推奨・ワンクリック）

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=papadenkilab&repository=discord-muse-voice-chat&category=integration)

カスタムリポジトリとして追加されたら「Voice Bridge」をダウンロードし、
Home Assistantを再起動してください。その後、設定 → デバイスとサービス →
統合を追加 → 「Voice Bridge」（設定項目はありません）。

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=voice_bridge)

### 手動

1. ZIPを展開し、`custom_components/voice_bridge/` を
   Home Assistantの `/config/custom_components/voice_bridge/` へコピー
2. Home Assistantを再起動
3. 設定 → デバイスとサービス → 統合を追加 → 「Voice Bridge」
   （設定項目はありません。追加するだけで有効化されます）

保存先はHA設定ディレクトリ配下の `voice_bridge/` です。
発話・返答・イベントは最大100件／24時間で自動削除されます（期限切れの
ファイル取得も404になります）。音声の総容量は512MiBまでで、超過分は
古い方から削除されます。ファイル上限は10MB、アップロード全体
（multipart合計）も約10MB、イベントのJSONペイロードは16KBまでです。
統合（設定エントリ）を削除すると、保存先ディレクトリごと
発話・返答・イベントを削除します（HA再起動や統合のリロードでは
消えません）。
投稿には任意で冪等キーを付けられます（下記「冪等キー」）。
同じキーの再送は重複登録されず既存項目が返ります
（応答が失われたときの再試行用。返答の重複再生も起きません）。
発話はwav形式のみ、返答はwavに加えてOgg Opus（`.opus` / `.ogg`）も
受け付けます（遅延短縮のため。返答一覧の各項目に `filename` と
`content_type` が入り、取得時のContent-Typeも形式に応じて返ります）。

## 更新

既に統合を追加済みの場合は、`custom_components/voice_bridge/` を
上書きコピーしてHome Assistantを再起動するだけで更新できます
（統合の再追加は不要です）。

## API一覧（全てHA管理者認証必須）

| メソッド | パス | 説明 |
|---|---|---|
| POST | `/api/voice_bridge/utterance` | multipart: `file`=wav、`name`=話者名、`seconds`=秒数、`user_id`=DiscordユーザーID（任意）、`idempotency_key` / `client_id`（任意） → `{"id", "created_at", "user_id"}` |
| GET | `/api/voice_bridge/utterances?after=<id>&wait=<秒>` | `after`より新しい発話一覧（各項目に `name` / `user_id` / `seconds`）と `latest_id`。`after`未指定なら空一覧＋最新IDのみ |
| GET | `/api/voice_bridge/utterance/<id>` | wavバイナリ（audio/wav） |
| POST | `/api/voice_bridge/reply` | multipart: `file`=wavまたはOgg Opus、`text`=返答文、`in_reply_to`=発話IDまたはjoinedイベントID（任意、下記契約）、`idempotency_key` / `client_id`（任意）→ `{"id", "created_at", "filename", "content_type"}` |
| GET | `/api/voice_bridge/replies?after=<id>&wait=<秒>` | 返答一覧（各項目に `filename` / `content_type` を含む）と `latest_id` |
| GET | `/api/voice_bridge/reply/<id>` | 音声バイナリ（wavはaudio/wav、opusはaudio/opus、oggはaudio/ogg） |
| POST | `/api/voice_bridge/event` | JSON `{"type": "joined", "names": [...], "user_ids": [...]}` 等のイベント記録（`names` と `user_ids` は同じ並び。表示名は重複・変更がありうるため話者の同定は `user_id(s)` で行う。`idempotency_key` / `client_id` キーも任意で付けられる） |
| GET | `/api/voice_bridge/events?after=<id>&wait=<秒>` | イベント一覧と `latest_id` |
| GET | `/api/voice_bridge/health` | `{"status": "ok", "utterances": 件数, "replies": 件数}` |

`latest_id` は種別ごとに発行済みの最大IDです。全件が自動削除された後も0へ巻き戻りません。
IDは単調増加する数値文字列です。消費側は起動時に `after` 未指定で
最新IDだけ取得し、以降はそのIDを `after` に渡してポーリングすると、
古い発話・返答に反応しません。

一覧取得（utterances / replies / events）には `wait=<秒>` を付けられます
（ロングポーリング、最大30秒）。新着が無ければ最大でその秒数だけ
待ってから返し、新着が投稿されたら即座に返します。`wait` 未指定または
0のときは従来どおり即時応答です。短間隔ポーリングの代わりに
`wait=25` 程度で繰り返すと、遅延とリクエスト数の両方を削れます。
`after` に数値ID以外（例: `after=garbage`）、`wait` に非数値・負数を
渡した場合は400で拒否します（全件返却にはなりません）。

## 冪等キー

utterance / reply / event のPOSTには冪等キーを付けられます。
付け方は次のどれでもよく、複数付けた場合は全て同じ値でなければ
400になります（どれを優先するか曖昧なため）。

- `Idempotency-Key` ヘッダー
- multipartフィールド / JSONキー `idempotency_key`
- 旧来の `client_id` フィールド / JSONキー（同じキー空間として
  扱うので、再送時に綴りを変えても重複しません）

VMワーカーは返答POSTにヘッダーとフィールドの両方で
`hybrid-<32桁hex>` 形式のキーを送ります（発話ID＋用途＋文位置＋文
から決定的に生成）。アドオンは発話・イベントPOSTにuuid hexを
送ります。

- キーは種別（utterances / replies / events）ごとに独立した
  名前空間です。同じキーを別種別に使っても衝突しません
- 同じキーの再送は、保存済み項目（同じ `id`）をそのまま返し、
  新規登録もロングポーリング待ちの起床も起きません。返答が
  二重に再生されることはありません
- 重複判定は項目が保持されている間だけ有効です（最大100件／
  24時間、総容量超過時は古い方から削除）。期限切れ・削除済みの
  項目は再送時に返さず、新規項目として登録します
- キーの形式は1〜128文字の `[A-Za-z0-9._~:-]` です。長すぎる・
  空白や制御文字を含む・文字列でないキーは400で拒否します
  （切り詰めると別々のキーが衝突しうるため、切り詰めません）
- キーは一覧・取得応答には含まれません

## `in_reply_to` の契約

返答POSTの `in_reply_to` は「どの発話（またはイベント）への返答か」
を表すグループIDです。

- 通常の返答・相槌・再再生では、対象の発話IDを入れます。
  参加挨拶では joined イベントのIDを入れます（IDは種別をまたいで
  共通の連番なので衝突しません）
- **1つの返答を文単位に分けて複数POSTする場合、全ての文に同じ
  `in_reply_to` を入れてください。** アドオンは割り込み発話
  （バージイン）時に、再生中・未再生の返答と同じ `in_reply_to` を
  持つ後続の文も破棄します。文ごとに値を変えたり省略したりすると、
  割り込み後も続きの文が再生されてしまいます
- 逆に、無関係な返答同士で同じ値を再利用しないでください。
  一度割り込みで破棄されたグループの返答は、後から届いても
  再生されません
- 省略（未指定・空）は「グループなし」です。割り込み時は
  キュー内の項目だけが破棄され、後から届く文は再生されます
- 参照先の存在は検証しません（発話・イベントが既に期限切れで
  削除されていても受け付けます）。値は不透明な文字列として
  そのまま返答一覧に返ります。100文字を超える値、空白・制御文字を
  含む値は400で拒否します（切り詰めません）

## 公開時の注意

`manifest.json` に `documentation` は入れていません
（実在しないプレースホルダURLを載せないため）。公開先
リポジトリが決まったら、実在するURLを追加してください。
`iot_class` は `local_push` です（宅内APIへのPOST／ロング
ポーリングで受け渡す方式で、機器を定期ポーリングする統合では
ないため）。
