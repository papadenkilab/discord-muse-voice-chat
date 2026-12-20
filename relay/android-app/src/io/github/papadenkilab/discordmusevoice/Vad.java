package io.github.papadenkilab.discordmusevoice;

import java.io.ByteArrayOutputStream;
import java.util.ArrayDeque;

/**
 * エネルギーVADによる発話区切り。Python版 relay/vad.py の移植
 * (Silero は Android 向けモデル実行系が無いためエネルギーVAD固定。
 * パラメータは Python 版のエネルギーVAD既定値と同一)。
 * 入力は Discord 標準の 48kHz / 16bit / ステレオ PCM。
 */
final class Vad {
    static final int BYTES_PER_SECOND = 48000 * 2 * 2;

    private Vad() { }

    static double pcmRms(byte[] pcm) {
        int samples = pcm.length / 2;
        if (samples == 0) return 0.0;
        double sum = 0.0;
        for (int i = 0; i < samples; i++) {
            int s = (pcm[i * 2] & 0xFF) | (pcm[i * 2 + 1] << 8);
            sum += (double) s * s;
        }
        return Math.sqrt(sum / samples);
    }

    /** 1話者分の発話区切り (vad.py UtteranceSegmenter)。 */
    static final class Segmenter {
        static final double THRESHOLD = 150.0;
        private final double threshold = THRESHOLD;
        private final double silence = 0.45;
        static final double MIN_VOICED = 0.3;
        private final double minVoiced = MIN_VOICED;
        private final double maxSeconds = 15.0;
        private final int prerollMax = (int) (0.3 * BYTES_PER_SECOND);

        private final ArrayDeque<byte[]> preroll = new ArrayDeque<>();
        private int prerollBytes = 0;
        private final ByteArrayOutputStream buf = new ByteArrayOutputStream();
        private double voicedSeconds = 0.0;
        private double lastVoicedAt = -1.0;
        private boolean inSpeech = false;
        // 診断用統計 (reset では消さない)
        long totalFrames = 0;
        long voicedFrames = 0;
        double lastRms = 0.0;
        double maxRms = 0.0;
        long discardedShort = 0;
        double lastDiscardedVoiced = -1.0;
        long finalized = 0;

        synchronized boolean isInSpeech() { return inSpeech; }
        synchronized double currentVoicedSeconds() { return voicedSeconds; }
        synchronized double bufferedSeconds() {
            return (double) buf.size() / BYTES_PER_SECOND;
        }

        synchronized void reset() {
            preroll.clear();
            prerollBytes = 0;
            buf.reset();
            voicedSeconds = 0.0;
            lastVoicedAt = -1.0;
            inSpeech = false;
        }

        private byte[] finalizeUtterance() {
            byte[] pcm = buf.toByteArray();
            double voiced = voicedSeconds;
            reset();
            if (voiced < minVoiced || pcm.length == 0) {
                discardedShort++;
                lastDiscardedVoiced = voiced;
                return null;
            }
            finalized++;
            return pcm;
        }

        /** 確定した発話 (48kHzステレオPCM) があれば返す。now は単調秒。 */
        synchronized byte[] feed(byte[] pcm, double now) {
            if (pcm == null || pcm.length == 0) return null;
            double frameSeconds = (double) pcm.length / BYTES_PER_SECOND;
            lastRms = pcmRms(pcm);
            if (lastRms > maxRms) maxRms = lastRms;
            totalFrames++;
            boolean voiced = lastRms >= threshold;
            if (voiced) voicedFrames++;

            if (!inSpeech) {
                if (!voiced) {
                    preroll.addLast(pcm);
                    prerollBytes += pcm.length;
                    while (prerollBytes > prerollMax && !preroll.isEmpty()) {
                        prerollBytes -= preroll.pollFirst().length;
                    }
                    return null;
                }
                inSpeech = true;
                for (byte[] chunk : preroll) {
                    buf.write(chunk, 0, chunk.length);
                }
                preroll.clear();
                prerollBytes = 0;
            }

            buf.write(pcm, 0, pcm.length);
            if (voiced) {
                voicedSeconds += frameSeconds;
                lastVoicedAt = now;
            }
            if ((double) buf.size() / BYTES_PER_SECOND >= maxSeconds) {
                return finalizeUtterance();
            }
            if (lastVoicedAt >= 0 && now - lastVoicedAt >= silence) {
                return finalizeUtterance();
            }
            return null;
        }

        /** パケットが止まっている間の確定チェック。 */
        synchronized byte[] poll(double now) {
            if (inSpeech && lastVoicedAt >= 0 && now - lastVoicedAt >= silence) {
                return finalizeUtterance();
            }
            return null;
        }
    }

    /** 再生中の割り込み発話検知 (vad.py BargeInDetector、エネルギー判定のみ)。 */
    static final class BargeInDetector {
        private final double threshold = 500.0;
        private final double minVoiced = 0.3;
        private final double grace = 0.5;
        private final double maxGap = 0.2;

        private double voicedSeconds = 0.0;
        private double lastVoicedAt = -1.0;
        private boolean triggered = false;

        synchronized void reset() {
            voicedSeconds = 0.0;
            lastVoicedAt = -1.0;
            triggered = false;
        }

        /** 割り込み確定の瞬間だけ true。 */
        synchronized boolean feed(byte[] pcm, double now, double playbackStartedAt) {
            if (triggered || pcm == null || pcm.length == 0) return false;
            if (now - playbackStartedAt < grace) return false;
            double frameSeconds = (double) pcm.length / BYTES_PER_SECOND;
            boolean voiced = pcmRms(pcm) >= threshold;
            if (voiced) {
                if (lastVoicedAt >= 0 && now - lastVoicedAt > maxGap + frameSeconds) {
                    voicedSeconds = 0.0;
                }
                voicedSeconds += frameSeconds;
                lastVoicedAt = now;
                if (voicedSeconds >= minVoiced) {
                    triggered = true;
                    return true;
                }
            } else if (lastVoicedAt >= 0 && now - lastVoicedAt > maxGap) {
                voicedSeconds = 0.0;
                lastVoicedAt = -1.0;
            }
            return false;
        }
    }

    /** 48kHz/16bit/ステレオPCM を 16kHz/16bit/モノラルPCM へ (voice_bot.py と同一)。 */
    static byte[] pcm48kStereoTo16kMono(byte[] pcm) {
        int frames = pcm.length / 4;
        int[] mono = new int[frames];
        for (int i = 0; i < frames; i++) {
            int l = sample(pcm, i * 4);
            int r = sample(pcm, i * 4 + 2);
            mono[i] = (l + r) / 2;
        }
        int outFrames = frames / 3;
        byte[] out = new byte[outFrames * 2];
        for (int i = 0; i < outFrames; i++) {
            int v = (mono[i * 3] + mono[i * 3 + 1] + mono[i * 3 + 2]) / 3;
            out[i * 2] = (byte) v;
            out[i * 2 + 1] = (byte) (v >> 8);
        }
        return out;
    }

    private static int sample(byte[] pcm, int off) {
        return (pcm[off] & 0xFF) | (pcm[off + 1] << 8);
    }

    /** 48kHzステレオPCM を 16kHzモノラル wav にする (発話登録用)。 */
    static byte[] pcmToWav16kMono(byte[] pcm48Stereo) {
        byte[] mono = pcm48kStereoTo16kMono(pcm48Stereo);
        byte[] wav = new byte[44 + mono.length];
        writeAscii(wav, 0, "RIFF");
        putLe32(wav, 4, 36 + mono.length);
        writeAscii(wav, 8, "WAVE");
        writeAscii(wav, 12, "fmt ");
        putLe32(wav, 16, 16);
        putLe16(wav, 20, 1);      // PCM
        putLe16(wav, 22, 1);      // mono
        putLe32(wav, 24, 16000);
        putLe32(wav, 28, 16000 * 2);
        putLe16(wav, 32, 2);
        putLe16(wav, 34, 16);
        writeAscii(wav, 36, "data");
        putLe32(wav, 40, mono.length);
        System.arraycopy(mono, 0, wav, 44, mono.length);
        return wav;
    }

    private static void writeAscii(byte[] b, int off, String s) {
        for (int i = 0; i < s.length(); i++) b[off + i] = (byte) s.charAt(i);
    }

    private static void putLe16(byte[] b, int off, int v) {
        b[off] = (byte) v;
        b[off + 1] = (byte) (v >> 8);
    }

    private static void putLe32(byte[] b, int off, int v) {
        for (int i = 0; i < 4; i++) b[off + i] = (byte) (v >> (8 * i));
    }
}
