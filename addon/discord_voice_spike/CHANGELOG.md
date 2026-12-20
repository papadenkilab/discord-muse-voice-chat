# Changelog

## 0.1.1

- 発話音声をOpus 24kbpsに圧縮して送信（設定 `utterance_format`: auto/opus/wav、既定auto。圧縮できない場合はwavへフォールバック）
- 統合 `voice_bridge` もopus発話の保存・受け渡しに対応（統合も0.1.1）
- ワーカー側もopus対応版への更新が必要です（旧ワーカーはopus発話を読めません）。更新順序はワーカー先行

## 0.1

- 初版
