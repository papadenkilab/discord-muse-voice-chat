package io.github.papadenkilab.discordmusevoice;

import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Build;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.ArrayList;
import java.util.List;

/**
 * Opus エンコード/デコード (Android MediaCodec の audio/opus)。
 * libopus を同梱しない代わりにプラットフォームコーデックを使う。
 * audio/opus は API 29 (Android 10) 以降。それ未満の端末では
 * VC 参加自体を行わない (呼び出し側で isAvailable を確認する)。
 *
 * Discord の音声は 48kHz / ステレオ / 20ms フレーム。
 */
final class OpusCodec {
    static final int SAMPLE_RATE = 48000;
    static final int CHANNELS = 2;
    static final int FRAME_PCM_BYTES = 960 * CHANNELS * 2; // 20ms
    private static final String MIME = "audio/opus";

    private OpusCodec() { }

    static boolean isAvailable() {
        return Build.VERSION.SDK_INT >= 29;
    }

    /**
     * 話者1人分のデコーダ。decode/close は同期化してあり、退出処理の
     * close と受信スレッドの decode が競合しても壊れない。
     * 出力は MediaFormat (channels/sampleRate/pcmEncoding) で判別して
     * 48kHz/16bit/ステレオへ正規化して返す (サイズ判別はしない)。
     */
    static final class Decoder {
        private MediaCodec codec;
        private long ptsUs = 0;
        private boolean broken = false;
        private boolean loggedFormat = false;
        // MediaFormat 由来の出力形式。未通知の間は設定値どおりとみなす。
        private int outChannels = CHANNELS;
        private int outSampleRate = SAMPLE_RATE;
        private int outPcmEncoding = PcmNormalize.ENCODING_PCM_16BIT;

        Decoder() throws IOException {
            MediaFormat format = MediaFormat.createAudioFormat(
                    MIME, SAMPLE_RATE, CHANNELS);
            format.setByteBuffer("csd-0", ByteBuffer.wrap(opusHead()));
            format.setByteBuffer("csd-1", uint64Native(0L));            // pre-skip ns
            format.setByteBuffer("csd-2", uint64Native(80_000_000L));   // seek pre-roll ns
            codec = MediaCodec.createDecoderByType(MIME);
            try {
                codec.configure(format, null, null, 0);
                codec.start();
            } catch (Exception e) {
                // 生成途中で失敗したらコーデック資源を解放する
                try { codec.release(); } catch (Exception ignored) { }
                codec = null;
                throw e instanceof IOException ? (IOException) e
                        : new IOException(e);
            }
        }

        private static byte[] opusHead() {
            byte[] head = new byte[19];
            byte[] magic = {'O', 'p', 'u', 's', 'H', 'e', 'a', 'd'};
            System.arraycopy(magic, 0, head, 0, 8);
            head[8] = 1;                    // version
            head[9] = (byte) CHANNELS;
            // pre-skip (10-11) = 0、入力レート (12-15) = 48000 LE
            head[12] = (byte) (SAMPLE_RATE & 0xFF);
            head[13] = (byte) ((SAMPLE_RATE >> 8) & 0xFF);
            head[14] = (byte) ((SAMPLE_RATE >> 16) & 0xFF);
            head[15] = (byte) ((SAMPLE_RATE >> 24) & 0xFF);
            // output gain (16-17) = 0、channel mapping family (18) = 0
            return head;
        }

        private static ByteBuffer uint64Native(long v) {
            ByteBuffer buf = ByteBuffer.allocate(8).order(ByteOrder.nativeOrder());
            buf.putLong(v);
            buf.flip();
            return buf;
        }

        /**
         * Opus パケット1つを PCM (48kHz/16bit/ステレオ) へ。
         * コーデック内部バッファリングで出力が遅れる場合は空を返すことがある。
         * 失敗時は null。
         */
        synchronized byte[] decode(byte[] packet) {
            if (broken || codec == null) return null;
            try {
                int inIndex = codec.dequeueInputBuffer(10_000);
                if (inIndex < 0) return new byte[0];
                ByteBuffer in = codec.getInputBuffer(inIndex);
                in.clear();
                in.put(packet);
                codec.queueInputBuffer(inIndex, 0, packet.length, ptsUs, 0);
                ptsUs += 20_000;
                return drain();
            } catch (Exception e) {
                broken = true;
                return null;
            }
        }

        private byte[] drain() {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            for (int i = 0; i < 4; i++) {
                int outIndex = codec.dequeueOutputBuffer(info, i == 0 ? 10_000 : 0);
                if (outIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    updateOutputFormat();
                    continue;
                }
                if (outIndex == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                    continue;
                }
                if (outIndex < 0) break;
                ByteBuffer buf = codec.getOutputBuffer(outIndex);
                if (buf != null && info.size > 0) {
                    byte[] chunk = new byte[info.size];
                    buf.position(info.offset);
                    buf.get(chunk);
                    out.write(chunk, 0, chunk.length);
                }
                codec.releaseOutputBuffer(outIndex, false);
            }
            byte[] raw = out.toByteArray();
            if (raw.length == 0) return raw;
            byte[] normalized = PcmNormalize.normalize(
                    raw, outChannels, outSampleRate, outPcmEncoding);
            if (normalized == null) {
                LogStore.add("[voice] Opus出力形式を正規化できません (channels="
                        + outChannels + " rate=" + outSampleRate
                        + " encoding=" + outPcmEncoding
                        + " bytes=" + raw.length + ")");
                broken = true;
                return null;
            }
            return normalized;
        }

        private void updateOutputFormat() {
            try {
                MediaFormat format = codec.getOutputFormat();
                if (format.containsKey(MediaFormat.KEY_CHANNEL_COUNT)) {
                    outChannels = format.getInteger(
                            MediaFormat.KEY_CHANNEL_COUNT);
                }
                if (format.containsKey(MediaFormat.KEY_SAMPLE_RATE)) {
                    outSampleRate = format.getInteger(
                            MediaFormat.KEY_SAMPLE_RATE);
                }
                // KEY_PCM_ENCODING は API 24+。無い端末は16bit前提。
                if (Build.VERSION.SDK_INT >= 24
                        && format.containsKey(MediaFormat.KEY_PCM_ENCODING)) {
                    outPcmEncoding = format.getInteger(
                            MediaFormat.KEY_PCM_ENCODING);
                }
                if (!loggedFormat) {
                    loggedFormat = true;
                    LogStore.add("[voice] Opusデコーダ出力形式: channels="
                            + outChannels + " rate=" + outSampleRate
                            + " pcmEncoding=" + outPcmEncoding);
                }
            } catch (Exception ignored) { }
        }

        synchronized void close() {
            broken = true;
            if (codec != null) {
                try { codec.stop(); } catch (Exception ignored) { }
                try { codec.release(); } catch (Exception ignored) { }
                codec = null;
            }
        }
    }

    /**
     * 発話 (16kHz/16bit/モノラルPCM) をopus 24kbpsのOggバイト列にする。
     * wav (約32KB/秒) が約3KB/秒になり、ワーカーのダウンロードが
     * 約1/10になる。API 29未満・失敗時はnull (呼び出し側がwavで登録)。
     * 発話確定後に呼ぶ想定で、録音・VADのタイミングには影響しない。
     */
    static byte[] encodeUtterance16kMono(byte[] pcm16kMono) {
        if (!isAvailable() || pcm16kMono == null
                || pcm16kMono.length < 640) {
            return null;
        }
        final int frameBytes = 320 * 2; // 20ms @16kHz mono
        MediaCodec codec = null;
        try {
            MediaFormat format = MediaFormat.createAudioFormat(
                    MIME, 16000, 1);
            format.setInteger(MediaFormat.KEY_BIT_RATE, 24_000);
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, frameBytes);
            codec = MediaCodec.createEncoderByType(MIME);
            codec.configure(format, null, null,
                    MediaCodec.CONFIGURE_FLAG_ENCODE);
            codec.start();
            List<byte[]> packets = new ArrayList<>();
            byte[] opusHead = null;
            int preSkip = 312; // libopus標準のエンコーダ遅延 (48kHz換算)
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            int offset = 0;
            boolean inputDone = false;
            boolean outputDone = false;
            long deadline = System.nanoTime() + 10_000_000_000L;
            while (!outputDone) {
                if (System.nanoTime() > deadline) return null;
                if (!inputDone) {
                    int inIndex = codec.dequeueInputBuffer(10_000);
                    if (inIndex >= 0) {
                        ByteBuffer in = codec.getInputBuffer(inIndex);
                        in.clear();
                        if (offset >= pcm16kMono.length) {
                            codec.queueInputBuffer(inIndex, 0, 0,
                                    (long) offset / 2 * 1_000_000L / 16000,
                                    MediaCodec.BUFFER_FLAG_END_OF_STREAM);
                            inputDone = true;
                        } else {
                            int chunk = Math.min(frameBytes,
                                    pcm16kMono.length - offset);
                            // 最終フレームは無音で20msに揃える
                            byte[] frame = new byte[frameBytes];
                            System.arraycopy(pcm16kMono, offset, frame, 0,
                                    chunk);
                            in.put(frame);
                            codec.queueInputBuffer(inIndex, 0, frameBytes,
                                    (long) offset / 2 * 1_000_000L / 16000, 0);
                            offset += chunk;
                        }
                    }
                }
                int outIndex = codec.dequeueOutputBuffer(info, 10_000);
                if (outIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    MediaFormat outFormat = codec.getOutputFormat();
                    ByteBuffer csd0 = outFormat.getByteBuffer("csd-0");
                    if (csd0 != null && csd0.remaining() >= 19) {
                        byte[] rawCsd0 = new byte[csd0.remaining()];
                        csd0.get(rawCsd0);
                        // 端末によってはcsd-0がAOPUSHDR形式。そのまま
                        // Oggへ入れるとffmpegで開けないため、素の
                        // OpusHeadを取り出してから使う。
                        opusHead = OggOpusMuxer.normalizeOpusHead(rawCsd0);
                        if (opusHead != null) {
                            preSkip = (opusHead[10] & 0xFF)
                                    | ((opusHead[11] & 0xFF) << 8);
                        }
                    }
                    continue;
                }
                if (outIndex < 0) continue;
                ByteBuffer buf = codec.getOutputBuffer(outIndex);
                if (buf != null && info.size > 0
                        && (info.flags
                                & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                    byte[] packet = new byte[info.size];
                    buf.position(info.offset);
                    buf.get(packet);
                    packets.add(packet);
                }
                if ((info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0) {
                    outputDone = true;
                }
                codec.releaseOutputBuffer(outIndex, false);
            }
            if (packets.isEmpty()) return null;
            if (opusHead == null) {
                opusHead = OggOpusMuxer.opusHead16kMono(preSkip);
            }
            long totalSamples48k = (long) pcm16kMono.length / 2 * 3;
            byte[] ogg = OggOpusMuxer.mux(opusHead, packets, 960, preSkip,
                    totalSamples48k);
            // wavより小さくならないなら圧縮の意味がない
            if (ogg == null || ogg.length >= pcm16kMono.length + 44) {
                return null;
            }
            return ogg;
        } catch (Exception e) {
            LogStore.add("[discord] 発話opus圧縮に失敗したためwavで"
                    + "登録します: " + e.getMessage());
            return null;
        } finally {
            if (codec != null) {
                try { codec.stop(); } catch (Exception ignored) { }
                try { codec.release(); } catch (Exception ignored) { }
            }
        }
    }

    /** 返答再生用のエンコーダ。20ms PCM を入れて Opus パケットを取り出す。 */
    static final class Encoder {
        private MediaCodec codec;
        private long ptsUs = 0;
        private boolean broken = false;

        Encoder() throws IOException {
            MediaFormat format = MediaFormat.createAudioFormat(
                    MIME, SAMPLE_RATE, CHANNELS);
            format.setInteger(MediaFormat.KEY_BIT_RATE, 96_000);
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, FRAME_PCM_BYTES);
            if (Build.VERSION.SDK_INT >= 30) {
                // 低遅延化 (対応コーデックのみ有効。無視されても害はない)
                try { format.setInteger("latency", 0); } catch (Exception ignored) { }
            }
            codec = MediaCodec.createEncoderByType(MIME);
            try {
                codec.configure(format, null, null,
                        MediaCodec.CONFIGURE_FLAG_ENCODE);
                codec.start();
            } catch (Exception e) {
                try { codec.release(); } catch (Exception ignored) { }
                codec = null;
                throw e instanceof IOException ? (IOException) e
                        : new IOException(e);
            }
        }

        /**
         * 20ms 分の PCM (3840 バイト) を入れる。出力パケットは通常0〜1個
         * (初期バッファリングで遅れる場合がある)。失敗時は null。
         */
        synchronized List<byte[]> encode(byte[] pcmFrame) {
            if (broken || codec == null) return null;
            try {
                int inIndex = codec.dequeueInputBuffer(10_000);
                if (inIndex < 0) return new ArrayList<>();
                ByteBuffer in = codec.getInputBuffer(inIndex);
                in.clear();
                in.put(pcmFrame, 0, Math.min(pcmFrame.length, in.capacity()));
                codec.queueInputBuffer(inIndex, 0,
                        Math.min(pcmFrame.length, in.capacity()), ptsUs, 0);
                ptsUs += 20_000;
                List<byte[]> packets = new ArrayList<>();
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                for (int i = 0; i < 4; i++) {
                    int outIndex = codec.dequeueOutputBuffer(info, i == 0 ? 10_000 : 0);
                    if (outIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED
                            || outIndex == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                        continue;
                    }
                    if (outIndex < 0) break;
                    ByteBuffer buf = codec.getOutputBuffer(outIndex);
                    if (buf != null && info.size > 0
                            && (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                        byte[] packet = new byte[info.size];
                        buf.position(info.offset);
                        buf.get(packet);
                        packets.add(packet);
                    }
                    codec.releaseOutputBuffer(outIndex, false);
                }
                return packets;
            } catch (Exception e) {
                broken = true;
                return null;
            }
        }

        synchronized void close() {
            broken = true;
            if (codec != null) {
                try { codec.stop(); } catch (Exception ignored) { }
                try { codec.release(); } catch (Exception ignored) { }
                codec = null;
            }
        }
    }
}
