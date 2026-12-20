package io.github.papadenkilab.discordmusevoice;

import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * トークン類の保存。Android Keystore の AES-256-GCM 鍵でラップ (暗号化)
 * してから SharedPreferences へ "<key>_enc" として置く。平文のまま
 * 保存しない。旧版 (v0.5 以前) の平文が残っていれば、読み取り時に
 * 暗号化へ移行して平文を消す。
 *
 * 「未設定」と「保存済みだが復号できない」を区別する。復号できない
 * 場合に空文字として扱うと、設定画面の保存で暗号化済みトークンを
 * 消してしまい永久に失われるため、unreadable として返し、呼び出し側は
 * 空欄保存で上書きしない (再入力された場合だけ置き換える)。
 * 平文移行に失敗した場合も平文を消さない (唯一のコピーを失わない。
 * 次回読み取りで再試行する)。
 */
final class SecretStore {
    private static final String KEY_ALIAS = "voice_relay_secret_wrap_v1";
    private static final String PREFIX = "v1:";
    private static final int GCM_TAG_BITS = 128;
    private static final int IV_BYTES = 12;

    private SecretStore() { }

    /** 読み取り結果。unreadable=true は「保存済みだが復号できない」。 */
    static final class Result {
        final String value;
        final boolean unreadable;

        Result(String value, boolean unreadable) {
            this.value = value == null ? "" : value;
            this.unreadable = unreadable;
        }
    }

    static String encKey(String key) {
        return key + "_enc";
    }

    /** 暗号化した保存文字列を作る。空文字は null (削除扱い)。 */
    static synchronized String encryptValue(String value) throws Exception {
        if (value == null || value.isEmpty()) return null;
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey());
        byte[] iv = cipher.getIV();
        byte[] ct = cipher.doFinal(value.getBytes(StandardCharsets.UTF_8));
        byte[] blob = new byte[iv.length + ct.length];
        System.arraycopy(iv, 0, blob, 0, iv.length);
        System.arraycopy(ct, 0, blob, iv.length, ct.length);
        return PREFIX + Base64.encodeToString(blob, Base64.NO_WRAP);
    }

    private static String decryptValue(String stored) throws Exception {
        if (stored == null || !stored.startsWith(PREFIX)) {
            throw new IllegalArgumentException("unknown secret format");
        }
        byte[] blob = Base64.decode(
                stored.substring(PREFIX.length()), Base64.NO_WRAP);
        if (blob.length <= IV_BYTES) {
            throw new IllegalArgumentException("secret blob too short");
        }
        byte[] iv = new byte[IV_BYTES];
        System.arraycopy(blob, 0, iv, 0, IV_BYTES);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, getExistingKey(),
                new GCMParameterSpec(GCM_TAG_BITS, iv));
        byte[] pt = cipher.doFinal(blob, IV_BYTES, blob.length - IV_BYTES);
        return new String(pt, StandardCharsets.UTF_8);
    }

    /**
     * トークンを読む。暗号化済みがあれば復号し、平文だけが残っていれば
     * 暗号化へ移行してから返す。復号できない保存済みトークンは
     * unreadable=true で返し、保存データ自体は消さない。
     *
     * 鍵生成と移行の競合 (設定画面とサービスの同時読み取り) で
     * 鍵が二重生成されて復号不能にならないよう直列化する。
     */
    static synchronized Result load(SharedPreferences prefs, String key) {
        String stored = prefs.getString(encKey(key), null);
        String plain = prefs.getString(key, null);
        if (stored != null) {
            try {
                String value = decryptValue(stored);
                if (plain != null) {
                    // 暗号化済みがあるのに平文が残っていたら平文だけ消す
                    prefs.edit().remove(key).commit();
                }
                return new Result(value, false);
            } catch (Exception e) {
                if (plain != null && !plain.isEmpty()) {
                    // 平文が残っている場合はそれで復旧を試みる
                    Result migrated = migratePlain(prefs, key, plain);
                    if (migrated != null) return migrated;
                }
                LogStore.add("[secret] 保存済みトークンを復号できません。"
                        + "保存データは消していません。再入力すると"
                        + "置き換えます");
                return new Result("", true);
            }
        }
        if (plain == null || plain.isEmpty()) return new Result("", false);
        Result migrated = migratePlain(prefs, key, plain);
        if (migrated != null) return migrated;
        // 移行失敗時は平文を消さず、そのまま使える形で返す
        // (次回読み取りで再試行。設定画面で保存すれば暗号化される)。
        LogStore.add("[secret] トークンの暗号化移行に失敗しました。"
                + "平文は消さず、次回再試行します");
        return new Result(plain, false);
    }

    /** @return 移行できたら結果、失敗したら null (平文は残す) */
    private static Result migratePlain(SharedPreferences prefs, String key,
                                       String plain) {
        try {
            String enc = encryptValue(plain);
            boolean ok = prefs.edit()
                    .putString(encKey(key), enc)
                    .remove(key)
                    .commit();
            if (ok) {
                LogStore.add("[secret] トークンをKeystore暗号化保存へ移行しました");
                return new Result(plain, false);
            }
        } catch (Exception ignored) { }
        return null;
    }

    /** 旧API互換。復号不能でも空文字になるため、新規コードは load を使う。 */
    static String get(SharedPreferences prefs, String key) {
        return load(prefs, key).value;
    }

    /** 既存鍵だけを返す (復号用)。鍵が無ければ例外 = 復号不能として扱う。
     *  復号のたびに新しい鍵を作ると、旧暗号文は永久に読めなくなる。 */
    private static SecretKey getExistingKey() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        if (!ks.containsAlias(KEY_ALIAS)) {
            throw new IllegalStateException("keystore key missing");
        }
        KeyStore.Entry entry = ks.getEntry(KEY_ALIAS, null);
        if (entry instanceof KeyStore.SecretKeyEntry) {
            return ((KeyStore.SecretKeyEntry) entry).getSecretKey();
        }
        throw new IllegalStateException("keystore entry is not a secret key");
    }

    private static SecretKey getOrCreateKey() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        if (ks.containsAlias(KEY_ALIAS)) {
            return getExistingKey();
        }
        KeyGenerator gen = KeyGenerator.getInstance(
                KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        gen.init(new KeyGenParameterSpec.Builder(KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build());
        return gen.generateKey();
    }
}
