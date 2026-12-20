package io.github.papadenkilab.discordmusevoice;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;

/**
 * MediaCodec 出力 PCM を 48kHz / 16bit / ステレオへ正規化する (純Java)。
 * 形式判別はサイズではなく MediaFormat 由来の
 * channels / sampleRate / pcmEncoding で行うこと。サイズ判別では
 * float32 ステレオ (7680B/20ms) が int16 ステレオ 2 フレーム分と
 * 区別できず、float 変換に到達しなかった (レビュー指摘)。
 *
 * pcmEncoding は android.media.AudioFormat の定数値:
 * ENCODING_PCM_16BIT=2、ENCODING_PCM_8BIT=3、ENCODING_PCM_FLOAT=4。
 */
final class PcmNormalize {
    static final int ENCODING_PCM_16BIT = 2;
    static final int ENCODING_PCM_8BIT = 3;
    static final int ENCODING_PCM_FLOAT = 4;
    static final int TARGET_RATE = 48000;
    /** 出力上限 (約341秒分)。暴走・細工入力でのOOM防止。 */
    static final int MAX_OUTPUT_BYTES = 64 * 1024 * 1024;

    private PcmNormalize() { }

    /**
     * @return 48kHz/16bit/ステレオPCM。形式が想定外・長さ不整合なら null。
     */
    static byte[] normalize(byte[] pcm, int channels, int sampleRate,
                            int pcmEncoding) {
        if (pcm == null || pcm.length == 0) return pcm;
        if (channels < 1 || channels > 2) return null;
        if (sampleRate < 8000 || sampleRate > 192000) return null;
        int bytesPerSample;
        switch (pcmEncoding) {
            case ENCODING_PCM_16BIT: bytesPerSample = 2; break;
            case ENCODING_PCM_8BIT: bytesPerSample = 1; break;
            case ENCODING_PCM_FLOAT: bytesPerSample = 4; break;
            default: return null;
        }
        int frameBytes = bytesPerSample * channels;
        if (pcm.length % frameBytes != 0) return null;
        int frames = pcm.length / frameBytes;
        long outFramesLong = Math.round((double) frames * TARGET_RATE / sampleRate);
        if (outFramesLong < 1 || outFramesLong * 4L > MAX_OUTPUT_BYTES) {
            return null;
        }
        int outFrames = (int) outFramesLong;

        // まず int16 ステレオ (入力レートのまま) へ
        short[] stereo = new short[frames * 2];
        ByteBuffer buf = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN);
        for (int i = 0; i < frames; i++) {
            int left = readSample(buf, pcm, (i * channels) * bytesPerSample,
                    pcmEncoding);
            int right = channels >= 2
                    ? readSample(buf, pcm, (i * channels + 1) * bytesPerSample,
                            pcmEncoding)
                    : left;
            stereo[i * 2] = (short) left;
            stereo[i * 2 + 1] = (short) right;
        }
        short[] resampled = sampleRate == TARGET_RATE
                ? stereo : resampleLinear(stereo, sampleRate, outFrames);
        byte[] out = new byte[resampled.length * 2];
        for (int i = 0; i < resampled.length; i++) {
            out[i * 2] = (byte) resampled[i];
            out[i * 2 + 1] = (byte) (resampled[i] >> 8);
        }
        return out;
    }

    private static int readSample(ByteBuffer buf, byte[] pcm, int off,
                                  int pcmEncoding) {
        switch (pcmEncoding) {
            case ENCODING_PCM_FLOAT: {
                float f = buf.getFloat(off);
                if (Float.isNaN(f)) return 0;
                if (f > 1.0f) f = 1.0f;
                if (f < -1.0f) f = -1.0f;
                return Math.round(f * 32767f);
            }
            case ENCODING_PCM_8BIT:
                // Android の 8bit PCM は符号なし
                return ((pcm[off] & 0xFF) - 128) << 8;
            default: // 16bit
                return (pcm[off] & 0xFF) | (pcm[off + 1] << 8);
        }
    }

    private static short[] resampleLinear(short[] stereo, int srcRate,
                                          int outFrames) {
        int frames = stereo.length / 2;
        short[] out = new short[outFrames * 2];
        double ratio = (double) srcRate / TARGET_RATE;
        for (int i = 0; i < outFrames; i++) {
            double pos = i * ratio;
            int idx = Math.min((int) pos, frames - 1);
            double frac = pos - (int) pos;
            int nxt = Math.min(idx + 1, frames - 1);
            for (int ch = 0; ch < 2; ch++) {
                int a = stereo[idx * 2 + ch];
                int b = stereo[nxt * 2 + ch];
                out[i * 2 + ch] = (short) (a + (b - a) * frac);
            }
        }
        return out;
    }
}
