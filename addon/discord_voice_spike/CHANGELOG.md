# Changelog

## 0.1.12

- 0.1.11でアドオンが `ModuleNotFoundError: loglevel` で起動しない問題を修正: DockerfileのCOPY一覧に新規モジュール `loglevel.py` が漏れていた。あわせて、ローカルモジュールのimportが全てDockerfileのCOPYに含まれることを検証するテストを追加し、再発を防ぐ

## 0.1.11

- ログ量設定 `log_level`（quiet / normal 既定 / verbose）を追加: quietは警告・エラーと参加/退出のみ、normalは主要イベント（参加・発話/transcript送信・返答再生）と計測サマリ、verboseはライブラリINFOと詳細診断も出す。従来normalでも出ていたdiscord.py / voice_recvのINFO（WS payloadのextra keys警告、RTCP通知、ハンドシェイク行）はverboseのときだけ出すようにし、切断などのWARNING以上は全レベルで残す。エラー・トレースバックは全レベルで出す。文字起こし内容の出力可否は従来どおり `debug_log_content` が別に制御する。Python中継も環境変数 `LOG_LEVEL` で同様に切り替えられる
- 宅内文字起こしは発話終了（VAD確定）後に発話全体を処理するオフライン方式で、ストリーミング（部分）文字起こしは未対応である旨をREADMEに明記

## 0.1.10

- `stt_location: ha` のtranscript送信がHTTP 400で拒否される問題を修正: aiohttpのFormDataはファイルpartが無いと `application/x-www-form-urlencoded` になり、統合のmultipart必須チェックに弾かれていた。MultipartWriterで明示的にmultipart/form-dataを組み立てるようにした。あわせてHTTPエラー時に統合のエラー理由（静的メッセージのみ）をログへ出すようにした。統合0.1.4ではurlencodedのtext配送も受け付ける（旧アドオン互換）

## 0.1.9

- アドオン側Haas-ja-v1.5をONNX Runtime方式へ置き換えた: 非公式ONNX変換 `basyauma-tech/Haas-ja-v1.5-onnx` int8（リビジョン固定・全ファイルSHA256検証、合計約628MBを初回に `/data` へダウンロード）と推論パッケージ `haas-ja-local[onnx]`（コミット固定、Apache-2.0）を使う。`haas_mode: intended`（既定、フィラー除去）は `decoder_joint_intended.onnx` への差し替えで実現する。ONNX Runtime公式wheelは実行時にCPU機能を判定するため、AVX2のないPentium J4205でも公式配布のまま動き、実測はint8 intendedでRTF 0.62〜0.82（threads=4、メモリ約1.5GB）でした。aarch64でも使えます。0.1.8のspeech.cpp SSE4.2ソースビルド併載は廃止し、イメージ再ビルドも速くなります。`haas_threads`（既定0=自動で最大4）を追加。`haas_quant` はアドオン側では使われなくなりました（既存設定は無視されます。ワーカー側Haasでは従来どおり有効）。旧GGUFキャッシュは自動削除の対象です。読み込み時にウォームアップ推論を1回行います。**イメージ再ビルドが必要です**

## 0.1.8

- Haas-ja-v1.5 を AVXなしCPU（Pentium J4205等、SSE4.2まで）でも使えるようにした: speech.cpp公式バイナリは AVX2/FMA/F16C 必須（Haswell以降）で J4205 では不正命令で落ちるため、同じ v0.20.0 ソースを SSE4.2 のみでビルドした `speech-sse42` をイメージに併載し、起動時にCPUフラグで公式/SSE4.2を自動選択する（選択結果は `[stt] speech.cppバイナリ:` ログ）。どちらも使えない場合は明示エラーにして音声送信（ワーカー文字起こし）へフォールバックする。**イメージ再ビルドが必要です（初回はspeech.cppのソースビルド分だけ構築時間が伸びます）**。SSE4.2版はAVX2版よりかなり遅く（VM実測: 6.7秒音声を約13秒、q4_k）、J4205級では会話用途には厳しい可能性があります。精度・intended優先で試す場合は `haas_quant: q4_k` から測定し、遅ければ宅内SenseVoice（J4205実測RTF 0.28〜0.43）かワーカー側Haas（`stt_engine: "haas"`、VM実測6.7秒音声を約2.3秒）へ切り替えてください

## 0.1.7

- `stt_location: ha` を追加: hybrid時に宅内で文字起こしし、transcript（テキスト）だけを voice_bridge へ送る。ワーカー側のダウンロード・STTを省ける。**統合 `voice_bridge` 0.1.3以上＋ワーカー更新が必要です（ワーカー `stt_location: "ha"` 推奨）。更新順序は統合→アドオン→ワーカー設定変更**。旧統合ではHTTP 400を検知して音声送信へフォールバックし、発話を失いません。既定は従来どおり `worker`
- `stt_engine: haas` を追加: Haas-ja-v1.5（speech.cpp GGUF、Apache-2.0）を `haas_mode: intended`（既定、フィラー除去）/ `verbatim` で使える。sherpa-onnx変換はverbatim固定のためspeech.cpp方式を採用。モデルは初回に379〜684MB（`haas_quant`、既定q8_0）を `/data` へダウンロードしSHA256検証。speech.cpp公式バイナリはlinux x64のみのため **amd64のみ**（aarch64では起動ログで案内し音声送信へフォールバック）。イメージ再ビルドが必要です
- 文字起こしログにエンジン名・秒数・文字数を出す（宅内文字起こし時）。モデルキャッシュ自動削除にHaasを追加

## 0.1.6

- 退出→再入室すると前の回答が再生される問題を修正: 全員退出時に未再生の返答（キュー・再生待ち・宅内合成中）と現セッション発話への遅延回答を破棄し、返答カーソルをリセットして再入室後は挨拶など再入室後の返答だけを再生する。返答セッション世代を導入し、キャンセルが効かず生き残った旧ポーリング/合成/再生タスクの結果が新セッションへ投入・再生されないようにした（Python中継も同様。人が残っている切断では従来どおりキューとカーソルを保持し、left/joinedも送り直さない）
- 割り込みで破棄した返答が、合成中・未取得分を含めて後から再生されないようにした
- 全員退出→再入室が短時間で起きて退出検知が間に合わなかった場合も、退出として扱って未再生返答を破棄する
- 参加イベント（joined）送信前に返答カーソルの初回取得を待つようにし、挨拶が読み飛ばされる競合を避けた

## 0.1.5

- ワーカーの `reply_delivery` 既定が `text` になったことに合わせ、hybridで `tts_engine` が chibi 以外の場合に起動ログで警告（text返答を再生できないため、`tts_engine: chibi` にするかワーカーを `reply_delivery: "audio"` にしてください）

## 0.1.4

- `tts_engine: chibi` を追加: chibi-tts（chibi-runtime 0.2.0、Node 22、公式モデル同梱・SHA256検証）を宅内で合成。hybrid時はワーカーのtext返答（`reply_delivery: "text"`）を文単位で直列合成して再生し、ワーカー合成・opus変換・音声投稿を省ける。声は `chibi_voice`（mio/yamato）。**text返答には統合 `voice_bridge` 0.1.2以上が必要です。更新順序は統合→アドオン→ワーカー設定変更**。音声返答が届いた場合は従来どおり再生します（混在可）。イメージ再ビルド（アドオン更新）が必要です

## 0.1.3

- 音声接続が約10秒で切れる事象への対策: discord-ext-voice-recv 0.5.2a179 の UDP keepalive は `delay=5000` を `time.sleep` するため5000秒眠り、keepaliveが最初の1回しか送られていなかった。起動時に5秒間隔へ修正するパッチを追加（Python中継も同様）。追記（2026-12-20確認）: 11〜17秒周期の切断ループの真因は、同じBotトークンのAndroid中継アプリとの競合でした。keepaliveパッチは上流不具合の修正として維持しますが、この切断の原因ではありませんでした。HA版と中継版を同じトークンで同時起動しないでください
- 切断→再参加で挨拶が繰り返される問題への緩和: 人が残っている切断では left/joined を送り直さずセッションと返答カーソルを保持して再参加する。短命接続が続く場合は再参加間隔を5→10→20→40→60秒と伸ばし、60秒以上安定したらリセット。再参加できない状態が180秒続いたら left を送る
- opus発話がHTTP 400で拒否されたらwavで送り直し、以後はwavで送る（統合が旧版でも発話を失わない）。**opus発話には統合 `voice_bridge` 0.1.1以上が必要です。更新順序は統合→アドオン（ワーカーもopus対応版）**。統合更新後はアドオン再起動でopus送信に戻る
- 参加・切断ログに音声WSクローズコードとDAVEセッション状態を出すようにした

## 0.1.2

- 返答再生が毎回 `NotImplementedError` で失敗する不具合を修正（AudioSource の継承順で再生実装が隠れていた）。再生エラーログにトレースバックを出すようにした
- VC切断時の再接続を supervisor 一元管理に変更（discord.py の自動再接続と競合して二重ハンドシェイク・30秒タイムアウト・参加/退出イベント連発になっていた）。Python中継も同様
- 音声WSが接続約10秒後に1006で閉じる事象自体の根本原因は未特定。再発しても再接続が競合せず、イベント連発と長時間タイムアウトは避けられる

## 0.1.1

- 発話音声をOpus 24kbpsに圧縮して送信（設定 `utterance_format`: auto/opus/wav、既定auto。圧縮できない場合はwavへフォールバック）
- 統合 `voice_bridge` もopus発話の保存・受け渡しに対応（統合も0.1.1）
- ワーカー側もopus対応版への更新が必要です（旧ワーカーはopus発話を読めません）。更新順序はワーカー先行

## 0.1

- 初版
