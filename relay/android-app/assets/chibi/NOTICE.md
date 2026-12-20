# chibi-tts Android assets

このフォルダーには、chibi-runtime 0.2.0 のJavaScript/WebAssembly実行ファイルと、Apache License 2.0で公開されたchibi-tts・chibi-yomiのint4重み、chibi-yomiの英語語彙辞書を同梱しています。text返答の文は端末内で処理し、重みと辞書もAPK内から読み込みます。外部への送信はありません。

バージョン選択: HAアドオン (addon/discord_voice_spike) がイメージ構築時に取得する chibi-runtime 0.2.0 (npm固定) と揃えました。公式npm配布物のWebビルド (dist/tts・dist/yomi の simd / relaxed) と js/ の必要ファイルだけを変更せず同梱しています (`.d.ts` 型定義と asr / llm / mecari は除く)。取得元 tarball `chibi-runtime-0.2.0.tgz` のSHA-256は `84d35bed5483a762f103d247095cb7b6b78c976309bcb18d0f1ef3adcd44235f` です。モデルはHAアドオンのDockerfileが固定する公式リビジョンと同一ファイル (SHA-256一致) です。

|同梱ファイル|公開元・固定リビジョン|サイズ|SHA-256|
|---|---|---:|---|
|`models/chibi-tts/chibi-runtime/chibi-tts-int4.gguf`|[simulacra-inc/chibi-tts](https://huggingface.co/simulacra-inc/chibi-tts/tree/dbf18c4be44f3f77beb3187d861aacb60336462f) `dbf18c4be44f3f77beb3187d861aacb60336462f`|3,100,096 bytes|`1679d028b8a70e3fe5838b1b96be94ec3f97dd375dfd7122b038b9cdd1004fe2`|
|`models/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf`|[simulacra-inc/chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi/tree/d76d99c3c193db5bdd3086cb1723e80fb70749fd) `d76d99c3c193db5bdd3086cb1723e80fb70749fd`|6,764,960 bytes|`a3257c28c7c8666c9918bcd59e9865098d94382af58bb515198816bade85a873`|
|`models/chibi-yomi/words.tsv`|[simulacra-inc/chibi-yomi](https://huggingface.co/simulacra-inc/chibi-yomi/tree/d76d99c3c193db5bdd3086cb1723e80fb70749fd) `d76d99c3c193db5bdd3086cb1723e80fb70749fd`|193,974 bytes|`81fe65501b38d1428b8b23b721163d4cd80a2add9789f30fa1b66f799c0e5c3e`|

モデルカードは重みと辞書をApache-2.0と明記しています。ライセンス本文は `LICENSE.chibi-runtime` / `LICENSE.chibi-tts` / `LICENSE.chibi-yomi` に同梱しています。コードと重みの各配布元:

- [simulacra-inc/chibi-runtime](https://github.com/simulacra-inc/chibi-runtime), npm `chibi-runtime@0.2.0` (Apache-2.0)
- [simulacra-inc/chibi-tts](https://github.com/simulacra-inc/chibi-tts) / [モデルカード](https://huggingface.co/simulacra-inc/chibi-tts) (Apache-2.0)
- [simulacra-inc/chibi-yomi](https://github.com/simulacra-inc/chibi-yomi) / [モデルカード](https://huggingface.co/simulacra-inc/chibi-yomi) (Apache-2.0、`words.tsv`を含む)

|同梱ファイル (chibi-runtime 0.2.0)|サイズ|SHA-256|
|---|---:|---|
|`dist/tts/web/simd/chibi_tts.js` / `dist/tts/web/relaxed/chibi_tts.js`|13,671 bytes|`b22962bfc8fb0df841a06e41be32a27eae778c447ac946225c4b7e9b00532c72`|
|`dist/tts/web/simd/chibi_tts_bg.wasm`|181,105 bytes|`b167491f258bf1a12493842a919d1a2ff9a46ab7334948e08bce759f34867327`|
|`dist/tts/web/relaxed/chibi_tts_bg.wasm`|182,717 bytes|`4b64f5a393befc4a55faae462c1779041dd515c5d774cba310dd8a785077c391`|
|`dist/yomi/web/simd/chibi_yomi.js` / `dist/yomi/web/relaxed/chibi_yomi.js`|12,440 bytes|`f153a0acee3e57b97b34c2341e8a8c726ef8472a01ca49b1025e1ec2391a44fb`|
|`dist/yomi/web/simd/chibi_yomi_bg.wasm`|229,173 bytes|`45e7af793182cd15bff2228f68c7072bb25a28f70096d4963dc4af5996d0585f`|
|`dist/yomi/web/relaxed/chibi_yomi_bg.wasm`|230,700 bytes|`da469c7ad05fd09d17d74dfc63ae5a3868f228a9229c6eef6245c751afac0e26`|
|`js/catalog.mjs`|3,902 bytes|`a648ee335c27f1e3c2baca7695d0a84604cc478d56aa7002fad9dc0a2e5bd3ec`|
|`js/fetch.mjs`|8,025 bytes|`eac8036ab21363d1f74c727cd738a40f202689978063c8aa80479159495a20e3`|
|`js/frontend.js`|11,325 bytes|`0eb2690c232e02c55dcde8a5f13c6d576f07545959025ddc845f7e7e1ecb5879`|
|`js/layer1.mjs`|6,752 bytes|`ba8f26aa6ab06c88286701c08977d997db3476bef2b55341b64b3c8f2079c5f2`|
|`js/load.mjs`|3,030 bytes|`cbab8f3ddf8072fe72a92d30b8dc5ab4db35fad7d0c1060ff9b8f4e71014192b`|
|`js/tts.mjs`|5,761 bytes|`6eb636d900978efcc5ba08f061c78e9fa97a4ab0bf6ee44a002bae6d801cdd62`|
|`js/yomi.mjs`|1,915 bytes|`ffc052c2c9fc9baf104e3e9e47283881f752c1e09b97bef19ba90698ebb44995`|

`index.html`・`worker.mjs`・`ui.mjs` はAndroidアプリ内の接続用コードです。声はモデルに含まれる `yamato` と `mio` を選べます。
