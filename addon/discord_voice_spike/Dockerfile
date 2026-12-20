FROM node:22-slim AS node
FROM python:3.12-slim

# chibi-tts (tts_engine=chibi) 用 Node 22。python:3.12-slim と同じ
# Debian/glibc 系のためバイナリをそのまま持ち込める
COPY --from=node /usr/local/bin/node /usr/local/bin/node

# libopus0: discord.py が受信音声を Opus デコードするのに必要。
# ffmpeg: edge-tts の mp3 を再生するのに必要 (irodori は wav なので不要だが代替用)。
# curl/ca-certificates: irodori-cpu バイナリの取得用。
RUN apt-get update \
 && apt-get install -y --no-install-recommends libopus0 libgomp1 ffmpeg curl ca-certificates git \
 && rm -rf /var/lib/apt/lists/*

# irodori-cpu: 公式リリース v0.2.0 をバージョン固定で取得し、SHA256 で検証する。
# (SHA256 は公式リリースの SHA256SUMS / GitHub API の digest と一致確認済み)
ARG TARGETARCH
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) IRODORI_ARCH=x64; IRODORI_SHA256=8aed51f6419d0510b4c0e318039138c20f334a30371776168053483a963a049b ;; \
      arm64) IRODORI_ARCH=arm64; IRODORI_SHA256=505e38f8b30a212db0dd019772c8a81b687457601a4caa5df806055e74c7ddf8 ;; \
      *) echo "unsupported arch: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --max-time 900 -o /tmp/irodori.tar.gz \
      "https://github.com/nyosegawa/irodori-cpu/releases/download/v0.2.0/irodori-cpu-0.2.0-linux-${IRODORI_ARCH}.tar.gz"; \
    echo "${IRODORI_SHA256}  /tmp/irodori.tar.gz" | sha256sum -c -; \
    tar xzf /tmp/irodori.tar.gz -C /tmp; \
    install -m 0755 "/tmp/irodori-cpu-0.2.0-linux-${IRODORI_ARCH}/irodori-cpu" /usr/local/bin/irodori-cpu; \
    rm -rf /tmp/irodori.tar.gz "/tmp/irodori-cpu-0.2.0-linux-${IRODORI_ARCH}"; \
    /usr/local/bin/irodori-cpu --version

WORKDIR /app
COPY requirements.txt ./
# git は haas-ja-local (git+https 固定) の取得用。導入後は除去する
RUN pip install --no-cache-dir -r requirements.txt \
 && apt-get purge -y git \
 && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*
COPY spike.py voice_bot.py duplex.py reflex.py ws_proto.py ws_client.py loglevel.py vad.py silero_vad.py silero_vad.onnx dave_patch.py stt.py tts.py cleanup.py voice_bridge.py test_tone.wav run_addon.py run.sh ./

# chibi-tts: chibi-runtime 0.2.0 (Apache-2.0、npm固定) と公式モデル
# (Hugging Face、リビジョン固定・SHA256検証)。合計約10MB。
# npm 本体は入れず tarball を直接展開する (イメージを小さく保つ)
COPY chibi_worker.mjs chibi-package.json /app/chibi/
RUN set -eu; \
    mkdir -p /app/chibi/node_modules \
      /app/chibi/models/chibi/chibi-tts/chibi-runtime \
      /app/chibi/models/chibi/chibi-yomi/chibi-runtime; \
    curl -fsSL --max-time 300 -o /tmp/chibi-runtime.tgz \
      "https://registry.npmjs.org/chibi-runtime/-/chibi-runtime-0.2.0.tgz"; \
    tar xzf /tmp/chibi-runtime.tgz -C /app/chibi/node_modules; \
    mv /app/chibi/node_modules/package /app/chibi/node_modules/chibi-runtime; \
    rm /tmp/chibi-runtime.tgz; \
    curl -fsSL --max-time 300 -o /app/chibi/models/chibi/chibi-tts/chibi-runtime/chibi-tts-int4.gguf \
      "https://huggingface.co/simulacra-inc/chibi-tts/resolve/dbf18c4be44f3f77beb3187d861aacb60336462f/chibi-runtime/chibi-tts-int4.gguf"; \
    curl -fsSL --max-time 300 -o /app/chibi/models/chibi/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf \
      "https://huggingface.co/simulacra-inc/chibi-yomi/resolve/d76d99c3c193db5bdd3086cb1723e80fb70749fd/chibi-runtime/chibi-yomi-int4.gguf"; \
    curl -fsSL --max-time 300 -o /app/chibi/models/chibi/chibi-yomi/words.tsv \
      "https://huggingface.co/simulacra-inc/chibi-yomi/resolve/d76d99c3c193db5bdd3086cb1723e80fb70749fd/words.tsv"; \
    echo "1679d028b8a70e3fe5838b1b96be94ec3f97dd375dfd7122b038b9cdd1004fe2  /app/chibi/models/chibi/chibi-tts/chibi-runtime/chibi-tts-int4.gguf" | sha256sum -c -; \
    echo "a3257c28c7c8666c9918bcd59e9865098d94382af58bb515198816bade85a873  /app/chibi/models/chibi/chibi-yomi/chibi-runtime/chibi-yomi-int4.gguf" | sha256sum -c -; \
    echo "81fe65501b38d1428b8b23b721163d4cd80a2add9789f30fa1b66f799c0e5c3e  /app/chibi/models/chibi/chibi-yomi/words.tsv" | sha256sum -c -; \
    node --version
RUN chmod +x run.sh

CMD ["/app/run.sh"]
