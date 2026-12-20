# Discord Muse Voice Androidアプリ v0.1.3

Android端末単体で Discord ボイスチャンネルに参加し、発話・返答・
入退室イベントを voice_bridge 互換APIで中継する常駐アプリ。
対象VCに人がいる間だけ参加する。DAVE E2EE は libdave-jvm
(公式 libdave のJNI、arm64-v8a専用.so同梱)、Opus は MediaCodec
(Android 10 / API 29 以降必須)。VC参加は arm64・API29+ のみで、
それ以外はAPIサーバーのみ動く。

**実機確認済み範囲**（2026-12-20）: Pixel 8a＋Tailscale経由で、VC参加・挨拶・復唱・Muse返答まで通しで確認済みです（v0.1.1）。

v0.1.3（Pixel 8aで実機確認済み）: text返答（`delivery=text`、fileなし）の受け付けと、端末内 chibi-tts 合成を追加。ワーカー `reply_delivery` は既定で `"text"` のため、ワーカーは返答文だけを投稿し、このアプリが不可視WebView上の chibi-runtime 0.2.0 WASM（HAアドオン0.1.4と同一バージョン・同一モデル、Apache-2.0、`assets/chibi/NOTICE.md` 参照）で文ごとに直列合成して再生します。ワーカー側の合成・opus変換・音声転送が不要になります。挨拶・相槌・再再生も text 投稿されるため同じ経路で再生され、音声返答（opus/wav）との混在もID順に再生されます。声は設定画面で mio（既定）/ yamato を選べ、変更は次の文から反映されます。合成は再生と並行する先読みスレッドで直列に行い、割り込み発話では再生停止に加えて合成待ち・先読み済み返答も破棄します。初期化はサービス開始時とVC参加時に先行し、古いWebView等で初期化に失敗した場合はログを出してその文を読み飛ばします（アプリは落としません。ワーカーを `reply_delivery: "audio"` に戻せば従来どおり）。モデル・WASM同梱でAPKは約1.0MB→約11.4MB（11,356,697 bytes、約10.3MB増）。arm64-v8a専用（libdave）、minSdk 26 / targetSdk 34（VC参加は従来どおりAndroid 10/API 29以降、chibi合成はWASM SIMD対応WebViewが必要）。リリース署名は v0.1.2 と同一鍵で上書き更新できます。

v0.1.2: 発話音声をopus 24kbps（Ogg）に圧縮して登録するよう変更（wavの約1/10、実測3.6〜13KB）。MediaCodecでエンコードし、失敗時はwavへフォールバックします。ワーカー側もopus対応が必要です。Pixel 8aで受信・文字起こしまで確認済みです（2026-12-20）。端末によってはMediaCodecのcsd-0がAndroid独自のAOPUSHDR形式で、そのままOggへ入れるとffmpegで開けないため、csd-0から素のOpusHeadを取り出してから詰めます。ワーカー側にも同じ正規化が入っているので、旧アプリからの発話も受けられます。

v0.1.1: Voice Gatewayのendpointパス（チャンネルID）を保持するよう修正し、接続時404を解消。ログの保存・共有ボタン追加、画面復帰時にトークン表示を自動で隠すようにしました。

成果物: `dist/discord-muse-voice-v0.1.3.apk`
(リリース署名、minSdk 26 / targetSdk 34)

## v0.1（初版）

初版に含まれる主な仕様・対策は以下のとおりです。


- **冪等キー契約を HA統合・Python版relay と統一**: `client_id` と
  `idempotency_key` / `Idempotency-Key` は同じキー空間として扱い、
  再送時に綴りを変えても重複しない (保存時は両綴りに同じ値)。
  複数付けて食い違う場合は400。キーの形式は1〜128文字の
  `[A-Za-z0-9._~:-]` で、長すぎる・空白/制御/非ASCIIを含むキーは
  切り詰め/破棄せず400 (旧版は256文字まで・文字種無制限で、
  `client_id` は100文字で切り詰めていた)。event の数値キーは
  整数のみ受け付ける (小数は400)。


- **idempotency_key 冪等**: reply / utterance / event のPOSTで
  `idempotency_key` フィールドと `Idempotency-Key` ヘッダーを受け付ける
  (ワーカーは両方に同じ値を送る。片方だけでも可、食い違えば400)。
  同じキーの再送は既存項目を返し、二重保存しないため返答の二重再生も
  起きない。キーは公開JSON・event payload に出さない。
  (キー空間・形式の扱いは HA統合と統一している)


- **ログのIPv6伏せ字漏れ**: `::ffff:0:192.0.2.1` のように `::` の
  後にグループを挟むIPv4埋め込み形式が伏せられていなかったのを修正。


- **wavヘッダー検証**: 発話・返答の保存前に fmt/data チャンクを検証し、
  チャンネル数 (1-2)・サンプルレート (8000-192000Hz)・サンプル幅
  (PCM 8/16/24/32bit / float32)・長さ (48kHz化後約341秒まで) が
  範囲外の細工wavを弾く (再生側 ReplyAudio の対応範囲と同一)。
- **FLAG_SECURE**: 設定画面のスクリーンショットと最近使ったアプリの
  サムネイルを禁止した (トークン入力欄・IP・ログが映るため)。
- **ログのIPv6伏せ字**: 画面ログで IPv4 に加え IPv6 アドレス
  (圧縮表記・IPv4埋め込み・ゾーンID付き) も伏せる。


- **返答キュー満杯時の再取得**: 返答キュー (32件) が満杯で入らな
  かった返答は、カーソルを進めずに取得を保留し、空き次第
  次回ポーリングで再取得する (旧版はカーソルだけ進んで返答が
  消失した)。割り込み発話の破棄対象には、満杯で未取得の保留分も
  含める (割り込み後に再取得されて再生されない)。
- **メンバー判定キャッシュの prune 順序**: GUILD_CREATE は
  voice_states を2周し、対象VCメンバーを確定してからメンバー
  情報を覚える。VOICE_STATE_UPDATE でも参加者を voiceMembers へ
  先に入れてから覚える。キャッシュ上限 (5000件) 超過時の prune で、
  VCメンバー自身の Bot/人間判定が消えなくなった。
- **Voice READY の遷移アドレス拒否**: 6to4 (`2002::/16`)・
  Teredo (`2001::/32`)・ベンチマーク (`2001:2::/48`)・
  LISP EID・ORCHID/ORCHIDv2・Drone Remote ID・文書用
  (`2001:db8::/32` / `3fff::/20`) へはUDPを送らない
  (埋め込みIPv4経由で私的アドレスへ到達しうる遷移方式を含む)。
- **認証失敗レート制限を10回へ整合**: 60秒窓で10回目の失敗で
  429になり、以後は制限中として正しいトークンでも429
  (旧版は11回目でようやく制限していた。Python版 relay と同一)。
- **bridge_token 検証をワーカーと整合**: 16文字以上に加え、
  空白・非ASCII・プレースホルダ (`change-me-...` 等)・同じ文字の
  弱い反復 (`aaaa...` / `abab...`) を、設定保存 (稼働中)・開始・
  サービス起動・APIサーバー生成の各段で拒否する。定型句を部分的に
  含むだけのランダム文字列は従来どおり通る。弱いトークンを
  保存済みの場合は起動しないため、生成ボタン等で強い値へ
  置き換えること。


- **event本文上限を読み取り前に適用**: `POST .../event` は経路が
  分かった時点で本文読み取り自体を16KB+4KBで絞る。Content-Length
  超過は本文を読まずに413、chunked は上限を超えるチャンクを読む
  前に413 (旧版は11MBまで読み切ってから判定していた)。
- **build.sh の個人環境依存を除去**: 個人ワークスペース前提の
  JDK/SDK探索パスを削除し、JDKは PATH / `JAVA_HOME`、SDKは
  `ANDROID_HOME` / `ANDROID_SDK_ROOT` → ローカル `.android-sdk`
  ダウンロードの順にした。`.android-sdk/` は `.gitignore` 対象。
- **WsClient接続全体期限**: TCP接続・TLS・WebSocketハンドシェイク
  だけでなく、最初のデータフレーム (Gateway / Voice Gateway の
  HELLO) が届くまでを接続期限 (15秒) に含める。期限を過ぎたら
  watchdog がソケットを閉じる (1バイトずつ垂らす相手・HELLOを
  送らない相手に無期限に掴まれない)。
- **メンバー判定キャッシュ**: GUILD_CREATE では対象VCメンバーを
  先に確定してから members を覚える。大規模サーバーで判定
  キャッシュが5000件を超えて prune が走っても、VCメンバーの
  Bot/人間判定は消えない (旧版は判定が消えて未確定になり、人が
  いても参加しなくなることがあった)。他サーバーの
  VOICE_STATE_UPDATE ではメンバーを覚えない。DAVE roster
  (recognized users) には対象VCの実際の参加者全員を入れる
  (Bot/未確定含む。MLS roster の一部であり、音声を処理するかは
  確定した人間かで別に判定する)。GUILD_CREATE 再構築で増えた
  参加者も roster へ追加する。
- **孤児掃除の範囲と seq 検証順序**: `cleanupOrphans` は自分が
  生成した名前 (`<id>.wav` / replies は `.ogg` / `.opus` も)
  だけを削除し、無関係なファイルは消さない。ID走査も生成名だけ
  数える。seq ファイルは掃除より先に検証し、破損時はファイルを
  消さずに fail-close で止まる。
- **Voice READY の私的IP拒否**: READY の `ip` が公開IPリテラル
  でなければ切断し、UDPを送らない。loopback・LAN (私的
  アドレス)・リンクローカル・CGNAT・マルチキャスト・予約/文書用
  アドレス、IPv4射影IPv6の私的アドレスも拒否する。正規の
  Discord ボイスサーバーは公開IPで待ち受ける前提。


- **発話者IDの送信**: utterance に `user_id`、joined イベントに
  `names` と `user_ids` を必ず含める (名前が取れなくてもIDは送る)。
  ストア公開項目にも `user_id` / `user_ids` が出るため、ワーカー側の
  `allowed_user_ids` 許可リストがAndroid中継でも機能する。HTTP投稿でも
  utterance の `user_id` フィールドを受け付ける (数字以外は400)。
- **latest_id 高水位**: 種別ごとの発行済みID高水位を保持し、項目が
  期限切れ・上限で全て消えても `latest_id` が `0` へ巻き戻らない
  (空の一覧でも高水位を返す)。再起動時は seq 下限で初期化する。
- **client_id 冪等**: utterance / reply / event の `client_id` 再送は
  既存項目を返し二重登録しない (Python版と同一。公開JSONには出さない)。
  不正な `after` / `wait` は全件返却・待ちなしに落とさず400。
  eventペイロード上限を Python版と同一の16KBへ整合 (旧64KB)。
- **multipart末尾 `--`**: 区切りを CRLF 込みで判定し、ファイル・
  フィールド末尾の `--` を切り詰めない。複数 file フィールドは400。
- **未確定メンバー**: Bot/人間が未確定のメンバーは人間として数えず、
  他Bot・未確定だけでは参加しない。READY (新規セッション) では旧guild・
  旧メンバー・旧ボイス接続を捨てて再発見する。他サーバーのメンバーは
  覚えない。
- **Voice Gateway heartbeat ACK監視**: ACKが返らない接続は閉じて
  resume 経路で繋ぎ直す (メインGatewayと同方式)。
- **返答カーソル競合**: 参加セッション世代で照合し、退出→再参加を
  跨いだポーリング結果が `lastReplyId` を上書きしない。
- **本文期限・ログ抑制**: 本文読み取り全体に60秒期限、chunked の
  チャンク数上限 (100000)、Content-Length と chunked の併記は400。
  通常リクエスト (2xx) は画面ログに出さず、エラーだけ抑制付きで出す。
- **build.sh**: SDKコマンドラインツールのダウンロードを SHA-256 で
  検証してから展開する (不一致・検証手段なしは中止)。


- **ロック順序統一**: 発話確定時の登録を audioLock の外へ出し、
  `stateLock > audioLock` に統一 (onPcm の audioLock→stateLock と
  退出処理の stateLock→audioLock の逆転デッドロックを解消)。
  DAVE のコールバックも DaveManager のロック外で実行する。
  WebSocket送信は有界キュー+専用スレッド化し、状態ロック保持中の
  ネットワーク書き込みで固まらないようにした。
- **レート制限を認証前判定へ**: 制限中IPはトークンを照合せず429
  (正しいトークンでも429)。制限中の試行は数え直さないので締め出しは
  最後の失敗から60秒で解ける。認証成功でも失敗履歴を消さない。
  保持IP数が上限を超えても全消去せず、期限切れ→古い順に個別退避
  する (制限中IPの履歴は優先して残す)。設定変更再起動でも履歴を引き継ぐ。
- **設定切替は検証してから**: 新設定が不正なら旧設定のまま稼働継続。
  新設定で起動失敗したら旧設定で再起動を試みる。稼働中に
  bridge_token を短くする保存は設定画面でも止める。
- **SecretStore の復号失敗を区別**: 「未設定」と「保存済みだが
  復号不能」を分け、復号不能トークンは空欄保存で消さない
  (再入力で置き換え)。平文移行失敗時も平文を消さない。
  復号時に鍵を新規生成しない。鍵生成・移行は直列化。
- **wss必須+Discordホスト検証**: WsClient は `wss://` かつ
  discord.gg / discord.com / discord.media / discordapp.com
  (サブドメイン含む) 以外へ接続しない。resume_gateway_url と
  voice endpoint も検証し、不正なら通常Gatewayへフォールバック /
  切断する (Botトークンを第三者・平文へ送らない)。
  TLSは1.2以上、ハンドシェイク失敗時のソケット漏れ、フレーム検証
  (RSV・マスク・制御フレーム・断片化) も強化。
- **ID単調性の永続化**: ID予約上限を `seq.txt` へブロック単位で
  先行永続化し、再起動・時計巻き戻りでも発行済みIDへ戻らない
  (欠番は出る)。seq破損時は黙って0へ戻さず起動失敗にする。
- **待ち受けアドレス設定**: 設定画面でIPリテラル指定可能
  (既定 `0.0.0.0` = 全IPv4、従来互換。`127.0.0.1` で端末内のみ、
  特定のLAN/Tailscaleアドレス指定も可。ホスト名は不可)。
  全IF待ち受け時は起動ログで警告する。既定を変えていないのは、
  別マシンのワーカーから繋ぐ既存運用を壊さないため。
  絞れる環境では絞ることを推奨。
- **再点検で直したもの**: ヘッダー全体の受信期限 (slowloris)、
  本文切り詰め・chunked不正の受理、multipart のコピー削減と
  boundary上限、event文字列の制御文字 (一覧JSON破壊)、重複ヘッダー
  先勝ち、不正クエリエンコーディングで400、未認証ログの抑制、
  shutdown時に処理中接続を閉じる、ロングポーリングのwait/notify化、
  Gateway heartbeat間隔の上下限、READYのUDP接続先IPリテラル検証、
  SSRC対応表・DAVE認識ユーザー・transition数の上限、返答PCM展開
  上限、診断ログの無変化時抑制、MediaCodec生成失敗時の解放、
  トークン欄のinstance state保存無効、待ち受けていないIP族の
  URLを画面に出さない、nonceカウンタ溢れ時の再接続。


- **トークン保存**: Botトークンと bridge_token を Android Keystore の
  AES-256-GCM 鍵で暗号化して保存 (`SecretStore`)。旧版の平文が
  残っていれば読み取り時に暗号化へ移行して平文を消す。復号・移行に
  失敗したら平文を残さず空にし、再入力を求める。
- **DAVE fail-close**: `dave_protocol_version=0` (E2EEなし) や未対応
  バージョンでは passthrough (平文Opus) に落とさず切断し、音声を
  送受信しない。鍵未確立の間も暗号化/復号を拒否する。
- **輸送暗号の検証**: `mode` は
  `aead_xchacha20_poly1305_rtpsize` / `aead_aes256_gcm_rtpsize`
  のみ許可し、READYで選んだモードと一致しなければ切断。
  `secret_key` は32バイト・各値0〜255でなければ切断。
  未知モードを黙ってXChaCha扱いしない。
- **usesCleartextTraffic=false**: アプリ発の平文HTTPは使わない
  (Discord は wss のみ)。ただしAPIサーバーの待ち受け自体は平文HTTP
  なので、この属性で暗号化されるわけではない。LAN / Tailscale 等の
  プライベート経路専用で、インターネットへ直接ポート開放しない。
  待ち受けは IPv4 全インターフェース (`0.0.0.0`)。
- **認証前読み取り・接続数・レート制限**: Bearer認証を本文を読む前に
  行い、未認証の本文は読まない。同時接続は16まで。認証失敗は
  IPごとに60秒で10回を超えると429 (正しいトークンは通る)。
  ヘッダー受信15秒タイムアウト、chunked行長・トレーラー行数上限。
- **FGS失敗・設定変更**: フォアグラウンド開始失敗でクラッシュせず
  ログして止まる。稼働中に設定を保存すると、差分があれば自動で
  再起動して反映する (同じ設定なら何もしない)。WakeLockは無期限に
  せず12時間期限＋6時間ごとに更新。
- **入力上限**: wavはチャンネル1〜2・サンプルレート8000〜192000・
  形式/ビット数整合・48kHz化後の長さ上限を検証し、細工wavのOOMを
  弾く。eventペイロードは16KBまで (Python版と整合)。
  JSONのネストは64段まで
  (StackOverflowで受信スレッドが死なない)。multipartのパーツ数、
  Oggパケット数/サイズにも上限。
- **float PCM正規化**: MediaCodec出力の判別をサイズではなく
  MediaFormat (channels / sampleRate / pcmEncoding) で行い、
  float32・モノラル・8bit・48kHz以外を48kHz/16bit/ステレオへ変換。
- **孤児ファイル掃除・期限切れ**: ストア生成時に前回起動分の
  到達不能ファイルを削除する。期限切れ (24時間) は一覧だけでなく
  ファイル取得・件数でも返さず削除する。種別ごとの合計容量上限
  (200MB、古いものから削除) も追加。
- **UDP送信元検証・リプレイ**: ボイスサーバー以外からのUDPは復号
  せず捨てる。IP discovery応答も送信元・種別・SSRC・IP形式を検証。
  RTPシーケンス番号のリプレイ検知 (SSRCごと、窓128) を復号成功後に
  行う。
- **競合・リーク・Bot判定**: デコーダ/エンコーダの decode/encode と
  close を同期化し、再参加後の別デコーダを誤って閉じない。
  READY再受信でソケットを増やさない。他Botと判定未確定の参加者の
  音声は処理しない (Bot単独では発話登録されない)。未対応SSRCの
  対応付けは、自分以外の参加者が確定した人間1人だけのときに限る。
  キュー・キャッシュ類に上限を設定。
- **ログの個人情報削減**: ユーザー名・ユーザーID・チャンネル名・
  返答文・IPアドレス・SSRCをログに出さない。念のため長い数字列と
  IPv4アドレスは LogStore でも伏せる。発話者の名前は utterance の
  メタデータとしては従来どおりワーカーへ渡る。
- **health/NaN**: health応答の `discord_voice` をJSONエスケープ。
  `seconds=NaN` や `wait=NaN` 等で不正JSONを出さない。

## 既知の制限

- APIサーバーは平文HTTP (TLS未対応)。Bearerトークンも音声も平文で
  流れるため、プライベート経路 + 強い bridge_token (16文字以上・ASCII印字可能・
  プレースホルダ/弱い反復不可) 必須。
  待ち受けアドレスは設定で絞れるが、既定は全IPv4インターフェース
  (`0.0.0.0`)。特定IPを指定した場合、そのIPが端末から消えると
  (DHCP変更等) 起動に失敗する (設定切替時は旧設定へ戻る)。
  レート制限中は同一IPの正規ワーカーも最大60秒429になる。
- ID seq ファイル (`data/seq.txt`) が壊れると、ID巻き戻り防止のため
  起動しない。復旧はアプリデータ削除 (保存済みトークンも消える) か、
  seq.txt へ十分大きい値を書くこと。
- ストアの index はメモリ内保持のみ。再起動で一覧は消え、残った
  ファイルは孤児として削除される。
- targetSdk 34。Android 15 (API 35) 以降では dataSync FGS に
  6時間/日の上限があるため、targetSdk を上げる際は要再検討。
- パッケージ名 `io.github.papadenkilab.discordmusevoice`。配布APKはリリース署名
- 配布APKはPlayストア外からのインストールになるため、端末によっては「危険なアプリ」等の警告が出ることがあります。不安な場合は、各自のMuseにソースコードのセキュリティチェックをしてもらったうえで、自分でコンパイルし直して使うのがおすすめです
  (`build.sh` の RELEASE_KEYSTORE 等の環境変数で指定。未設定時はデバッグ署名)。
- XChaCha20-Poly1305 の Poly1305 は BigInteger 実装で定数時間ではない。
- Voice Gateway READY の UDP送信先は公開IPのみ許可する。正規の
  Discord ボイスサーバーは公開IP前提で、loopback / LAN 内に立てた
  自前・モックのボイスサーバーへは接続できない (私的IPへのUDP送信
  によるLAN内機器への到達を防ぐため)。
- Android側に発話者の許可リストは無い。対象VCの確定した人間全員の
  発話がワーカーへ渡る (他Bot・未確定は除外)。ただし utterance の
  `user_id` と joined の `user_ids` を送るため、ワーカー側の
  `allowed_user_ids` で絞れる。絞らない場合はVCに入れる人を
  信頼できる範囲に限ること。

## 使い方

1. `dist/discord-muse-voice-v0.1.3.apk` を端末へ入れる
   (`adb install -r` 等)。v0.1.2からの上書き更新可 (同じリリース鍵)。
   ワーカー側 `reply_delivery` は既定で `"text"`（音声配送に戻す場合は `"audio"`）
   (戻す場合は `"audio"`)。
2. アプリで Botトークン / 対象VC ID / bridge_token (16文字以上、
   生成ボタンあり) / ポート / 待ち受けアドレスを設定して保存する。
   待ち受けアドレスは既定 `0.0.0.0` (全IPv4)。ワーカーが同一端末
   なら `127.0.0.1`、経路が決まっているならそのIPへ絞ると安全。
   トークンは
   Keystore暗号化で保存される。旧版の平文保存分は初回読み取り時に
   自動移行する。
3. 「開始」を押す。通知が出て状態が「稼働中」になればAPIサーバー
   稼働中。画面に端末のIPv4/IPv6アドレスが表示され、タップで
   コピーできる。
4. 同一LANのPCから確認:
   `curl -H "Authorization: Bearer <bridge_token>" http://<端末IP>:8765/api/voice_bridge/health`
5. ワーカー側 `relay_base_url` を `http://<端末IP>:8765` に向ける。
   稼働中に設定を変更して保存すると、検証のうえ自動で再起動して
   反映される (不正な設定では旧設定のまま稼働を続ける)。

Botには対象サーバーでの閲覧・接続・発言権限が必要。特権intentは不要。

## API (voice_bridge互換)

経路・形式・Bearer認証・ロングポーリング (最大30秒) は Python版
`../relay/` と同一。`/api` の有無どちらでも可。1リクエスト=1接続、
multipart と chunked 転送の両対応。ファイル10MB / 100件 / 24時間上限。

- `GET /api/voice_bridge/health` (追加項目 `discord_voice` あり)
- `POST /api/voice_bridge/utterance` / `GET .../utterances` /
  `GET .../utterance/<id>`
- `POST /api/voice_bridge/reply` / `GET .../replies` /
  `GET .../reply/<id>`
- `POST /api/voice_bridge/event` / `GET .../events`
  (eventペイロードは16KBまで)

utterance は `user_id` フィールドを受け付け、一覧にも `user_id` が出る。
joined イベントの payload には `names` と `user_ids` が入る
(公開項目のトップレベルにも `user_ids`)。utterance / reply / event は
`client_id` または `idempotency_key` フィールド / `Idempotency-Key`
ヘッダーで冪等化できる (同じキーの再送は既存項目を返し二重登録しない)。
reply は `delivery=text`（fileなし、空文は400）も受け付け、一覧には
`delivery`（`text` / `audio`）が出ます（HA統合0.1.2と同一契約。
text返答の `filename` は null、`content_type` は `text/plain` で、
音声ファイル取得は404）。不正な `after` / `wait` は400。
`latest_id` は種別ごとの高水位で、空でも `0` へ巻き戻らない。

## ビルドとテスト

```bash
./build.sh   # Gradle不要。JDK17 + Android SDK (platform 34 / build-tools 34)
```

- JDK は PATH か `$JAVA_HOME`。SDK は `$ANDROID_HOME` /
  `$ANDROID_SDK_ROOT` → ローカル `.android-sdk` へダウンロード、
  の順で探す (`.android-sdk/` は git 管理外)。ダウンロード
  するコマンドラインツールzipは固定SHA-256で検証してから展開する
  (platform/build-tools は sdkmanager が公式チェックサムで検証)。
- **バージョンは APK を作るたびに必ず上げる。**
  `AndroidManifest.xml` の `versionCode` と `versionName` を両方更新してから
  実行する。成果物は `dist/discord-muse-voice-v<versionName>.apk`。
  画面表示バージョンも実バージョンに追随する。
- `debug.keystore` は更新インストールのため保持する (消すと上書き更新不可)。

デスクトップ単体テスト (APK外):

```bash
# 音声まわり純Java部分
javac -encoding UTF-8 -d /tmp/vt \
  src/io/github/papadenkilab/discordmusevoice/{Json,WsClient,VoiceIp,XChaCha20Poly1305,TransportCrypto,Vad,ReplyAudio,Rtp,PcmNormalize,RtpReplay,LogStore,OggOpusMuxer,ChibiVoice}.java \
  tests/stubs/android/util/Log.java tests/VoiceUnitTest.java
java -cp /tmp/vt io.github.papadenkilab.discordmusevoice.VoiceUnitTest

# APIサーバー
javac -encoding UTF-8 -d /tmp/vrtest \
  src/io/github/papadenkilab/discordmusevoice/BridgeStore.java \
  src/io/github/papadenkilab/discordmusevoice/BridgeServer.java \
  tests/BridgeServerTest.java
java -cp /tmp/vrtest BridgeServerTest
```

注: このビルド環境では Java クライアントの loopback 接続が通らず、
`BridgeServerTest` のHTTP部分は実行できない。ストア単体部分だけなら
`java -cp /tmp/vrtest BridgeServerTest store-only` で実行できる。
HTTP部分の同等項目は Python クライアントで確認している。
通常環境では上記で通る想定。

## 構成

```
AndroidManifest.xml     versionCode/versionName はここ
build.sh                Gradle不要ビルド
src/io/github/papadenkilab/discordmusevoice/
  MainActivity.java     設定画面・開始/停止・ログ表示
  RelayService.java     フォアグラウンドサービス (設定変更で再起動)
  SecretStore.java      トークンのKeystore暗号化保存・平文移行
  BridgeServer.java     voice_bridge互換API (純Java、Android非依存)
  BridgeStore.java      ストア (孤児掃除・期限切れ・上限)
  DiscordVoiceClient.java  Gateway/Voice Gateway/UDP/RTP/DAVE連携
  DaveManager.java      DAVE E2EE (fail-close)
  TransportCrypto.java  輸送暗号 (mode/鍵長検証)
  XChaCha20Poly1305.java   純Java AEAD
  OpusCodec.java        MediaCodec Opus (MediaFormat判別で正規化)
  PcmNormalize.java     PCM正規化 (純Java)
  ReplyAudio.java       返答wav/Ogg Opusデコード補助 (妥当性検証)
  ChibiTtsRuntime.java  text返答の端末内合成 (不可視WebView + WASM)
  ChibiVoice.java       chibi声設定・PCM変換 (純Java)
  Vad.java              エネルギーVAD
  WsClient.java         RFC6455 WebSocketクライアント (接続全体期限)
  VoiceIp.java          Voice READY送信先の公開IP検証 (純Java)
  Json.java             最小JSON (深さ上限あり)
  Rtp.java / RtpReplay.java  RTP判定 / リプレイ検知
  LogStore.java         画面用ログ (ID/IP伏せ字)
src/moe/kyokobot/libdave/  libdave-jvm vendoring (Apache-2.0)
libs/arm64-v8a/         libdave-jvm.so (入手元は同フォルダREADME)
assets/chibi/           chibi-runtime 0.2.0 WASM + 公式モデル (Apache-2.0、NOTICE.md)
tests/                  デスクトップ単体テスト (APK外)
dist/                   成果物APK
```

## 過去の経緯 (要約)

- v0.1: 初版。設定UI・常駐サービス・voice_bridge互換API、Discord VC参加
  (Gateway/Voice Gateway/UDP/DAVE)、冪等キー対応までを含む。