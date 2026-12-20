package io.github.papadenkilab.discordmusevoice;

import java.security.GeneralSecurityException;

import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * Discord 音声の輸送暗号 (SFU との間の暗号化。DAVE E2EE の外側)。
 * rtpsize 系モード: RTPヘッダ (拡張ヘッダ前置部まで) が平文のまま AAD になり、
 * 4バイトの nonce カウンタがパケット末尾に付く。
 * - aead_xchacha20_poly1305_rtpsize: nonce24 = カウンタBE + 20バイトのゼロ
 *   (discord.py と同一。優先モード)
 * - aead_aes256_gcm_rtpsize: nonce12 = カウンタBE + 8バイトのゼロ (JDA と同一)
 */
final class TransportCrypto {
    static final String MODE_XCHACHA = "aead_xchacha20_poly1305_rtpsize";
    static final String MODE_AES_GCM = "aead_aes256_gcm_rtpsize";
    /** secret_key はどちらのモードでも32バイト。 */
    static final int KEY_BYTES = 32;

    private TransportCrypto() { }

    static boolean isSupportedMode(String mode) {
        return MODE_XCHACHA.equals(mode) || MODE_AES_GCM.equals(mode);
    }

    /** 未知モードを黙ってXChaCha扱いしない。鍵長も検証する。 */
    private static void validate(String mode, byte[] key)
            throws GeneralSecurityException {
        if (!isSupportedMode(mode)) {
            throw new GeneralSecurityException(
                    "unsupported transport mode: " + mode);
        }
        if (key == null || key.length != KEY_BYTES) {
            throw new GeneralSecurityException(
                    "secret_key must be " + KEY_BYTES + " bytes, got "
                            + (key == null ? "null" : key.length));
        }
    }

static byte[] encrypt(String mode, byte[] key, byte[] header,
                               byte[] payload, int nonceCounter)
        throws GeneralSecurityException {
    validate(mode, key);
    if (header == null || payload == null) {
        throw new GeneralSecurityException("null header/payload");
    }
    byte[] trailer = new byte[4];
    putBe32(trailer, 0, nonceCounter);
    byte[] ciphertext;
    if (MODE_AES_GCM.equals(mode)) {
        byte[] nonce = new byte[12];
        System.arraycopy(trailer, 0, nonce, 0, 4);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"),
                new GCMParameterSpec(128, nonce));
        cipher.updateAAD(header);
        ciphertext = cipher.doFinal(payload);
    } else {
        byte[] nonce = new byte[24];
        System.arraycopy(trailer, 0, nonce, 0, 4);
        ciphertext = XChaCha20Poly1305.encrypt(key, nonce, payload, header);
    }
    byte[] packet = new byte[header.length + ciphertext.length + 4];
    System.arraycopy(header, 0, packet, 0, header.length);
    System.arraycopy(ciphertext, 0, packet, header.length, ciphertext.length);
    System.arraycopy(trailer, 0, packet,
            header.length + ciphertext.length, 4);
    return packet;
}

static byte[] decrypt(String mode, byte[] key, byte[] header,
                               byte[] ciphertext, byte[] nonceTrailer)
        throws GeneralSecurityException {
    validate(mode, key);
    if (header == null || ciphertext == null
            || nonceTrailer == null || nonceTrailer.length != 4) {
        throw new GeneralSecurityException("bad decrypt input");
    }
    if (MODE_AES_GCM.equals(mode)) {
        byte[] nonce = new byte[12];
        System.arraycopy(nonceTrailer, 0, nonce, 0, 4);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"),
                new GCMParameterSpec(128, nonce));
        cipher.updateAAD(header);
        return cipher.doFinal(ciphertext);
    }
    byte[] nonce = new byte[24];
    System.arraycopy(nonceTrailer, 0, nonce, 0, 4);
    return XChaCha20Poly1305.decrypt(key, nonce, ciphertext, header);
}

    private static void putBe32(byte[] b, int off, int v) {
        b[off] = (byte) (v >> 24);
        b[off + 1] = (byte) (v >> 16);
        b[off + 2] = (byte) (v >> 8);
        b[off + 3] = (byte) v;
    }
}
