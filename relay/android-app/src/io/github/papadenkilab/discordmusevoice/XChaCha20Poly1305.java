package io.github.papadenkilab.discordmusevoice;

import java.math.BigInteger;
import java.security.GeneralSecurityException;

/**
 * XChaCha20-Poly1305 AEAD (RFC 8439 + draft-irtf-cfrg-xchacha)。
 * Discord 音声の輸送暗号モード aead_xchacha20_poly1305_rtpsize 用。
 * Android 標準 Cipher には XChaCha が無いため純 Java 実装。
 * libsodium (discord.py が使う PyNaCl) の出力と一致することを
 * tests/VoiceUnitTest.java の既知ベクトルで確認している。
 * 注意: Poly1305 は BigInteger 実装で定数時間ではない (既知の制限)。
 */
final class XChaCha20Poly1305 {
    private XChaCha20Poly1305() { }

    private static void validateKeyNonce(byte[] key, byte[] nonce24) {
        if (key == null || key.length != 32) {
            throw new IllegalArgumentException("key must be 32 bytes");
        }
        if (nonce24 == null || nonce24.length != 24) {
            throw new IllegalArgumentException("nonce must be 24 bytes");
        }
    }

    /** 戻り値は ciphertext || tag(16)。 */
    static byte[] encrypt(byte[] key, byte[] nonce24, byte[] plaintext, byte[] aad) {
        validateKeyNonce(key, nonce24);
        byte[] subkey = hchacha20(key, nonce24);
        byte[] nonce12 = new byte[12];
        System.arraycopy(nonce24, 16, nonce12, 4, 8);
        byte[] polyKey = chacha20Block(subkey, nonce12, 0);
        byte[] ciphertext = chacha20Xor(subkey, nonce12, 1, plaintext);
        byte[] tag = poly1305Tag(polyKey, aad, ciphertext);
        byte[] out = new byte[ciphertext.length + 16];
        System.arraycopy(ciphertext, 0, out, 0, ciphertext.length);
        System.arraycopy(tag, 0, out, ciphertext.length, 16);
        return out;
    }

    /** 入力は ciphertext || tag(16)。認証失敗時は例外。 */
    static byte[] decrypt(byte[] key, byte[] nonce24, byte[] ciphertextAndTag,
                          byte[] aad) throws GeneralSecurityException {
        validateKeyNonce(key, nonce24);
        if (ciphertextAndTag == null || ciphertextAndTag.length < 16) {
            throw new GeneralSecurityException("ciphertext too short");
        }
        int ctLen = ciphertextAndTag.length - 16;
        byte[] ciphertext = new byte[ctLen];
        System.arraycopy(ciphertextAndTag, 0, ciphertext, 0, ctLen);
        byte[] subkey = hchacha20(key, nonce24);
        byte[] nonce12 = new byte[12];
        System.arraycopy(nonce24, 16, nonce12, 4, 8);
        byte[] polyKey = chacha20Block(subkey, nonce12, 0);
        byte[] expectedTag = poly1305Tag(polyKey, aad, ciphertext);
        int diff = 0;
        for (int i = 0; i < 16; i++) {
            diff |= expectedTag[i] ^ ciphertextAndTag[ctLen + i];
        }
        if (diff != 0) throw new GeneralSecurityException("Poly1305 tag mismatch");
        return chacha20Xor(subkey, nonce12, 1, ciphertext);
    }

    private static byte[] hchacha20(byte[] key, byte[] nonce24) {
        int[] state = initialState(key, nonce24, 0, true);
        rounds(state);
        byte[] out = new byte[32];
        int[] words = {0, 1, 2, 3, 12, 13, 14, 15};
        for (int i = 0; i < 8; i++) {
            putLe32(out, i * 4, state[words[i]]);
        }
        return out;
    }

    private static byte[] chacha20Block(byte[] key, byte[] nonce12, int counter) {
        int[] state = initialState(key, nonce12, counter, false);
        int[] work = state.clone();
        rounds(work);
        byte[] out = new byte[64];
        for (int i = 0; i < 16; i++) {
            putLe32(out, i * 4, work[i] + state[i]);
        }
        return out;
    }

    private static byte[] chacha20Xor(byte[] key, byte[] nonce12, int counter,
                                      byte[] data) {
        byte[] out = new byte[data.length];
        int offset = 0;
        int ctr = counter;
        while (offset < data.length) {
            byte[] block = chacha20Block(key, nonce12, ctr++);
            int n = Math.min(64, data.length - offset);
            for (int i = 0; i < n; i++) {
                out[offset + i] = (byte) (data[offset + i] ^ block[i]);
            }
            offset += n;
        }
        return out;
    }

    private static int[] initialState(byte[] key, byte[] nonce, int counter,
                                      boolean hchacha) {
        int[] state = new int[16];
        // "expand 32-byte k"
        state[0] = 0x61707865;
        state[1] = 0x3320646e;
        state[2] = 0x79622d32;
        state[3] = 0x6b206574;
        for (int i = 0; i < 8; i++) state[4 + i] = le32(key, i * 4);
        if (hchacha) {
            for (int i = 0; i < 4; i++) state[12 + i] = le32(nonce, i * 4);
        } else {
            state[12] = counter;
            for (int i = 0; i < 3; i++) state[13 + i] = le32(nonce, i * 4);
        }
        return state;
    }

    private static void rounds(int[] s) {
        for (int i = 0; i < 10; i++) {
            quarter(s, 0, 4, 8, 12);
            quarter(s, 1, 5, 9, 13);
            quarter(s, 2, 6, 10, 14);
            quarter(s, 3, 7, 11, 15);
            quarter(s, 0, 5, 10, 15);
            quarter(s, 1, 6, 11, 12);
            quarter(s, 2, 7, 8, 13);
            quarter(s, 3, 4, 9, 14);
        }
    }

    private static void quarter(int[] s, int a, int b, int c, int d) {
        s[a] += s[b]; s[d] ^= s[a]; s[d] = Integer.rotateLeft(s[d], 16);
        s[c] += s[d]; s[b] ^= s[c]; s[b] = Integer.rotateLeft(s[b], 12);
        s[a] += s[b]; s[d] ^= s[a]; s[d] = Integer.rotateLeft(s[d], 8);
        s[c] += s[d]; s[b] ^= s[c]; s[b] = Integer.rotateLeft(s[b], 7);
    }

    private static int le32(byte[] b, int off) {
        return (b[off] & 0xFF)
                | ((b[off + 1] & 0xFF) << 8)
                | ((b[off + 2] & 0xFF) << 16)
                | ((b[off + 3] & 0xFF) << 24);
    }

    private static void putLe32(byte[] b, int off, int v) {
        b[off] = (byte) v;
        b[off + 1] = (byte) (v >> 8);
        b[off + 2] = (byte) (v >> 16);
        b[off + 3] = (byte) (v >> 24);
    }

    // Poly1305 (RFC 8439 2.5)。パケットが小さいため BigInteger で十分速い。
    private static final BigInteger P =
            BigInteger.ONE.shiftLeft(130).subtract(BigInteger.valueOf(5));

    private static byte[] poly1305Tag(byte[] polyKey, byte[] aad, byte[] ciphertext) {
        byte[] rBytes = new byte[16];
        System.arraycopy(polyKey, 0, rBytes, 0, 16);
        // clamp
        rBytes[3] &= 0x0F; rBytes[7] &= 0x0F; rBytes[11] &= 0x0F; rBytes[15] &= 0x0F;
        rBytes[4] &= (byte) 0xFC; rBytes[8] &= (byte) 0xFC; rBytes[12] &= (byte) 0xFC;
        BigInteger r = leToBig(rBytes);
        BigInteger s = leToBig(java.util.Arrays.copyOfRange(polyKey, 16, 32));

        // MAC 入力は aad || pad16 || ciphertext || pad16 || len(aad) || len(ct)
        // を連続したバイト列として 16 バイトずつ処理する (RFC 8439 2.8)
        int aadLen = aad == null ? 0 : aad.length;
        int aadPad = (16 - (aadLen % 16)) % 16;
        int ctPad = (16 - (ciphertext.length % 16)) % 16;
        byte[] macData = new byte[aadLen + aadPad + ciphertext.length + ctPad + 16];
        if (aadLen > 0) System.arraycopy(aad, 0, macData, 0, aadLen);
        System.arraycopy(ciphertext, 0, macData, aadLen + aadPad, ciphertext.length);
        putLe64(macData, macData.length - 16, aadLen);
        putLe64(macData, macData.length - 8, ciphertext.length);
        BigInteger acc = polyUpdate(BigInteger.ZERO, r, macData);

        BigInteger tag = acc.add(s).mod(BigInteger.ONE.shiftLeft(128));
        byte[] out = new byte[16];
        byte[] big = tag.toByteArray(); // big-endian, 符号バイト付きの場合あり
        for (int i = 0; i < big.length && i < 16; i++) {
            out[i] = big[big.length - 1 - i];
        }
        return out;
    }

    private static BigInteger polyUpdate(BigInteger acc, BigInteger r, byte[] data) {
        if (data == null) return acc;
        int offset = 0;
        while (offset < data.length) {
            int n = Math.min(16, data.length - offset);
            byte[] block = new byte[n + 1];
            System.arraycopy(data, offset, block, 0, n);
            block[n] = 1;
            acc = acc.add(leToBig(block)).multiply(r).mod(P);
            offset += n;
        }
        return acc;
    }

    private static BigInteger leToBig(byte[] le) {
        byte[] be = new byte[le.length + 1];
        for (int i = 0; i < le.length; i++) {
            be[le.length - i] = le[i];
        }
        return new BigInteger(be);
    }

    private static void putLe64(byte[] b, int off, long v) {
        for (int i = 0; i < 8; i++) b[off + i] = (byte) (v >> (8 * i));
    }
}
