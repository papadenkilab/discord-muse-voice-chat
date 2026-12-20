package io.github.papadenkilab.discordmusevoice;

/**
 * chibi-tts の声設定とPCM変換 (純Java、デスクトップで単体テスト可能)。
 * 声は同梱モデルに含まれる mio / yamato の2種のみ。既定は mio
 * (HAアドオン chibi_voice・ワーカー chibi_voice の既定と同一)。
 */
final class ChibiVoice {
    static final String DEFAULT_VOICE = "mio";
    static final String[] VOICES = {"mio", "yamato"};
    /** chibi-tts 出力サンプルレート。 */
    static final int SAMPLE_RATE = 24000;

    private ChibiVoice() { }

    /** 不明・空の値は既定 mio に落とす (HAアドオン normalize_chibi_voice と同一)。 */
    static String normalize(String voice) {
        if (voice != null) {
            String v = voice.trim();
            for (String known : VOICES) {
                if (known.equals(v)) return v;
            }
        }
        return DEFAULT_VOICE;
    }

    /**
     * 24kHzモノラル16bit PCM を再生用 48kHzステレオ16bit PCM へ。
     * 2倍アップサンプルはサンプル複製 (線形補間なし)。chibi出力は
     * 帯域が24kHz以下に収まるため複製で高域ノイズは出ない。
     * 入力が奇数バイト・空なら空配列。
     */
    static byte[] pcm24MonoTo48Stereo(byte[] pcm24Mono) {
        if (pcm24Mono == null || pcm24Mono.length < 2) return new byte[0];
        int samples = pcm24Mono.length / 2;
        byte[] out = new byte[samples * 8];
        for (int i = 0; i < samples; i++) {
            byte lo = pcm24Mono[i * 2];
            byte hi = pcm24Mono[i * 2 + 1];
            int o = i * 8;
            // 48kHz化: 同じサンプルを2フレーム分、左右同じ値で置く
            out[o] = lo; out[o + 1] = hi; out[o + 2] = lo; out[o + 3] = hi;
            out[o + 4] = lo; out[o + 5] = hi; out[o + 6] = lo; out[o + 7] = hi;
        }
        return out;
    }
}
