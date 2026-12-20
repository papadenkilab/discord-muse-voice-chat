FROM python:3.12-slim

# libopus0: discord.py が受信音声を Opus デコードするのに必要。
# ffmpeg: edge-tts の mp3 を再生するのに必要 (irodori は wav なので不要だが代替用)。
# curl/ca-certificates: irodori-cpu バイナリの取得用。
RUN apt-get update \
 && apt-get install -y --no-install-recommends libopus0 ffmpeg curl ca-certificates \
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
RUN pip install --no-cache-dir -r requirements.txt
COPY spike.py voice_bot.py vad.py silero_vad.py silero_vad.onnx dave_patch.py stt.py tts.py cleanup.py voice_bridge.py test_tone.wav run_addon.py run.sh ./
RUN chmod +x run.sh

CMD ["/app/run.sh"]
