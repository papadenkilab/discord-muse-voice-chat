package io.github.papadenkilab.discordmusevoice;

import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * 返答音声 (wav / Ogg Opus) のデコード補助。Python版 relay/audio_decode.py
 * の移植。wav はここで 48kHz/16bit/ステレオPCM化し、Ogg Opus は
 * Opus パケット列を取り出して OpusCodec (MediaCodec) へ渡す。
 */
final class ReplyAudio {
    /** 妥当なサンプルレート範囲。低レート指定でリサンプル先が
     *  巨大化する細工wav (OOM) を弾く。 */
    static final int MIN_SAMPLE_RATE = 8000;
    static final int MAX_SAMPLE_RATE = 192000;
    /** 48kHzステレオPCM化後の上限 (約341秒分)。 */
    static final long MAX_OUTPUT_FRAMES = 16L * 1024 * 1024;
    static final int MAX_OGG_PACKETS = 200_000;
    static final int MAX_OGG_PACKET_BYTES = 1024 * 1024;

    private ReplyAudio() { }

    static final class DecodeException extends Exception {
        DecodeException(String msg) { super(msg); }
    }

    static boolean isWav(byte[] d) {
        return d.length >= 12
                && d[0] == 'R' && d[1] == 'I' && d[2] == 'F' && d[3] == 'F'
                && d[8] == 'W' && d[9] == 'A' && d[10] == 'V' && d[11] == 'E';
    }

    static boolean isOgg(byte[] d) {
        return d.length >= 4 && d[0] == 'O' && d[1] == 'g' && d[2] == 'g' && d[3] == 'S';
    }

    /** wav (PCM 8/16/24/32bit、float32、モノラル/ステレオ、任意レート) を
     *  48kHz/16bit/ステレオPCMへ。 */
    static byte[] wavToPcm48Stereo(byte[] data) throws DecodeException {
        if (!isWav(data)) throw new DecodeException("wav として読めません");
        int channels = -1;
        int sampleRate = -1;
        int bitsPerSample = -1;
        int audioFormat = 1;
        byte[] pcmData = null;

        int pos = 12;
        while (pos + 8 <= data.length) {
            String id = ascii(data, pos, 4);
            long size = le32u(data, pos + 4);
            int body = pos + 8;
            if (size > data.length - body) {
                // 宣言サイズが実データを超える = 切り詰め/細工
                throw new DecodeException("wav チャンクが途中で切れています");
            }
            if ("fmt ".equals(id) && size >= 16 && channels < 0) {
                audioFormat = le16(data, body);
                channels = le16(data, body + 2);
                sampleRate = (int) le32u(data, body + 4);
                bitsPerSample = le16(data, body + 14);
                // WAVE_FORMAT_EXTENSIBLE の SubFormat 先頭2バイトが実形式
                if (audioFormat == 0xFFFE && size >= 40) {
                    audioFormat = le16(data, body + 24);
                }
            } else if ("data".equals(id) && pcmData == null) {
                pcmData = new byte[(int) size];
                System.arraycopy(data, body, pcmData, 0, (int) size);
            }
            long next = (long) body + size + ((size & 1) != 0 ? 1 : 0);
            if (next <= pos || next > data.length) break;
            pos = (int) next;
        }
        if (channels < 1 || channels > 2) {
            throw new DecodeException("未対応のチャンネル数です: " + channels);
        }
        if (sampleRate < MIN_SAMPLE_RATE || sampleRate > MAX_SAMPLE_RATE) {
            throw new DecodeException("未対応のサンプルレートです: " + sampleRate);
        }
        if (pcmData == null || pcmData.length == 0) {
            throw new DecodeException("wav の data がありません");
        }
        boolean isFloat = audioFormat == 3;
        if (audioFormat != 1 && !isFloat) {
            throw new DecodeException("未対応の wav 形式です: format=" + audioFormat);
        }
        if (isFloat && bitsPerSample != 32) {
            throw new DecodeException("float wav は32bitのみ対応です: "
                    + bitsPerSample + "bit");
        }
        if (!isFloat && bitsPerSample != 8 && bitsPerSample != 16
                && bitsPerSample != 24 && bitsPerSample != 32) {
            throw new DecodeException("未対応のサンプル幅です: " + bitsPerSample + "bit");
        }
        int sampwidth = bitsPerSample / 8;

        int frames = pcmData.length / (sampwidth * channels);
        long outFrames = Math.round((double) frames * 48000 / sampleRate);
        if (frames == 0 || outFrames > MAX_OUTPUT_FRAMES) {
            throw new DecodeException("wav が長すぎます (48kHz化後 "
                    + outFrames + "フレーム)");
        }
        short[] stereo = new short[frames * 2];
        for (int i = 0; i < frames; i++) {
            int left = readSample(pcmData, (i * channels) * sampwidth, sampwidth, isFloat);
            int right = channels >= 2
                    ? readSample(pcmData, (i * channels + 1) * sampwidth, sampwidth, isFloat)
                    : left;
            stereo[i * 2] = (short) left;
            stereo[i * 2 + 1] = (short) right;
        }
        short[] resampled = resampleLinear(stereo, 2, sampleRate, 48000);
        byte[] out = new byte[resampled.length * 2];
        for (int i = 0; i < resampled.length; i++) {
            out[i * 2] = (byte) resampled[i];
            out[i * 2 + 1] = (byte) (resampled[i] >> 8);
        }
        return out;
    }

    private static int readSample(byte[] d, int off, int sampwidth, boolean isFloat) {
        if (isFloat && sampwidth == 4) {
            int bits = (int) le32u(d, off);
            float f = Float.intBitsToFloat(bits);
            if (Float.isNaN(f)) return 0;
            if (f > 1.0f) f = 1.0f;
            if (f < -1.0f) f = -1.0f;
            return (int) (f * 32767);
        }
        switch (sampwidth) {
            case 1:
                return ((d[off] & 0xFF) - 128) << 8;
            case 2:
                return (d[off] & 0xFF) | (d[off + 1] << 8);
            case 3: {
                int v = (d[off] & 0xFF) | ((d[off + 1] & 0xFF) << 8) | (d[off + 2] << 16);
                return v >> 8;
            }
            case 4:
                return (int) (le32u(d, off) >> 16);
            default:
                return 0;
        }
    }

    private static short[] resampleLinear(short[] samples, int channels,
                                          int srcRate, int dstRate) {
        if (srcRate == dstRate || samples.length == 0) return samples;
        int frames = samples.length / channels;
        long outFramesLong = Math.round((double) frames * dstRate / srcRate);
        if (outFramesLong > MAX_OUTPUT_FRAMES) {
            // 呼び出し側で検証済みのはずだが、単体でも溢れさせない
            outFramesLong = MAX_OUTPUT_FRAMES;
        }
        int outFrames = Math.max(1, (int) outFramesLong);
        short[] out = new short[outFrames * channels];
        double ratio = (double) srcRate / dstRate;
        for (int i = 0; i < outFrames; i++) {
            double pos = i * ratio;
            int idx = (int) pos;
            double frac = pos - idx;
            int nxt = Math.min(idx + 1, frames - 1);
            for (int ch = 0; ch < channels; ch++) {
                int a = samples[idx * channels + ch];
                int b = samples[nxt * channels + ch];
                out[i * channels + ch] = (short) (a + (b - a) * frac);
            }
        }
        return out;
    }

    /** Ogg Opus から音声 Opus パケット列を取り出す (audio_decode.py と同一)。 */
    static List<byte[]> oggOpusPackets(byte[] data) throws DecodeException {
        List<byte[]> packets = new ArrayList<>();
        ByteArrayOutputStream current = new ByteArrayOutputStream();
        int pos = 0;
        boolean foundPage = false;
        while (true) {
            int idx = indexOfOggS(data, pos);
            if (idx < 0) break;
            if (idx + 27 > data.length) break;
            foundPage = true;
            int nSegments = data[idx + 26] & 0xFF;
            int segStart = idx + 27;
            int segEnd = segStart + nSegments;
            if (segEnd > data.length) {
                throw new DecodeException("Ogg ページが途中で切れています");
            }
            int bodyLen = 0;
            for (int i = segStart; i < segEnd; i++) bodyLen += data[i] & 0xFF;
            if (segEnd + bodyLen > data.length) {
                throw new DecodeException("Ogg ページ本文が途中で切れています");
            }
            int offset = segEnd;
            for (int i = segStart; i < segEnd; i++) {
                int segLen = data[i] & 0xFF;
                if (current.size() + segLen > MAX_OGG_PACKET_BYTES) {
                    throw new DecodeException("Ogg パケットが大きすぎます");
                }
                current.write(data, offset, segLen);
                offset += segLen;
                if (segLen < 255) {
                    packets.add(current.toByteArray());
                    current.reset();
                    if (packets.size() > MAX_OGG_PACKETS) {
                        throw new DecodeException("Ogg パケット数が多すぎます");
                    }
                }
            }
            pos = segEnd + bodyLen;
        }
        if (!foundPage) throw new DecodeException("Ogg コンテナではありません");
        List<byte[]> audio = new ArrayList<>();
        for (byte[] p : packets) {
            if (p.length == 0) continue;
            if (startsWith(p, "OpusHead") || startsWith(p, "OpusTags")) continue;
            audio.add(p);
        }
        if (audio.isEmpty()) {
            throw new DecodeException("Ogg Opus の音声パケットがありません");
        }
        return audio;
    }

    private static int indexOfOggS(byte[] data, int from) {
        for (int i = from; i + 4 <= data.length; i++) {
            if (data[i] == 'O' && data[i + 1] == 'g'
                    && data[i + 2] == 'g' && data[i + 3] == 'S') {
                return i;
            }
        }
        return -1;
    }

    private static boolean startsWith(byte[] data, String prefix) {
        if (data.length < prefix.length()) return false;
        for (int i = 0; i < prefix.length(); i++) {
            if (data[i] != (byte) prefix.charAt(i)) return false;
        }
        return true;
    }

    private static String ascii(byte[] d, int off, int len) {
        StringBuilder sb = new StringBuilder(len);
        for (int i = 0; i < len; i++) sb.append((char) (d[off + i] & 0xFF));
        return sb.toString();
    }

    private static int le16(byte[] d, int off) {
        return (d[off] & 0xFF) | ((d[off + 1] & 0xFF) << 8);
    }

    private static long le32u(byte[] d, int off) {
        return (d[off] & 0xFFL)
                | ((d[off + 1] & 0xFFL) << 8)
                | ((d[off + 2] & 0xFFL) << 16)
                | ((d[off + 3] & 0xFFL) << 24);
    }
}
