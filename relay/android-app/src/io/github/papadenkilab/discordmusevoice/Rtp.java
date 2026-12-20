package io.github.papadenkilab.discordmusevoice;

/**
 * RTP/RTCP ヘッダの最小判定 (純Java、単体テスト可能)。
 *
 * 注意: Java の byte は符号付き。RTP 先頭バイト 0x80..0xBF は負数に
 * なるため、符号拡張したまま >> 6 すると -2 になり、音声RTPが全て
 * 他PT扱いになる (v0.4 実機 diag: UDP受信329 / 音声RTP=0)。
 * 必ず 0xFF でマスクしてからビットを見ること。
 */
final class Rtp {
    /** Discord ボイスの Opus 音声ペイロードタイプ。 */
    static final int AUDIO_PAYLOAD_TYPE = 120; // 0x78

    private Rtp() { }

    /** RTP バージョン (上位2ビット)。長さ不足は -1。 */
    static int version(byte[] data, int length) {
        if (length < 1) return -1;
        return (data[0] & 0xFF) >> 6;
    }

    /**
     * ペイロードタイプ (第2バイトの下位7ビット、マーカービット除去)。
     * RTCP では第2バイト全体がパケットタイプ (200..204) なので、
     * この値は 72..76 になる。長さ不足は -1。
     */
    static int payloadType(byte[] data, int length) {
        if (length < 2) return -1;
        return data[1] & 0x7F;
    }

    /** RTCP か (PT 72..76 = パケットタイプ 200..204)。 */
    static boolean isRtcp(byte[] data, int length) {
        int pt = payloadType(data, length);
        return pt >= 72 && pt <= 76;
    }

    /** Discord の音声RTP か (バージョン2 かつ PT=120)。 */
    static boolean isAudio(byte[] data, int length) {
        return version(data, length) == 2
                && payloadType(data, length) == AUDIO_PAYLOAD_TYPE;
    }
}
