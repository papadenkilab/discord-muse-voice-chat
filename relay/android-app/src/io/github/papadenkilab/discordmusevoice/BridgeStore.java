package io.github.papadenkilab.discordmusevoice;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * voice_bridge 互換ストア。Python版 relay/storage.py の仕様を移植したもの。
 * ID・形式・上限 (10MB / 100件 / 24時間) は同一。
 *
 * Python版との差分: index.json による一覧の永続化は行わず、メモリ内
 * 保持のみ (アプリ再起動で一覧は消える)。再起動時に残っていた
 * ファイルは到達不能な孤児なので、生成時に掃除する
 * (発話音声を無期限に残さない)。
 *
 * ID の単調性: 次に使う ID の上限 (予約済み高水位) を seq ファイルへ
 * ブロック単位で先行永続化する。プロセスが落ちても、再起動後の ID は
 * 予約済み高水位より後から始まるため、発行済み ID へ巻き戻らない
 * (欠番は出るが単調増加は保たれる)。初回 (seq ファイル無し) は
 * 旧版互換のため現在時刻 (epoch秒) を下限にする。時計が巻き戻っても
 * 永続化済み高水位が優先される。seq を永続化できない場合は、巻き戻る
 * ID を発行しないよう生成・発行を失敗させる (fail-close)。
 */
public class BridgeStore {
    public static final int MAX_FILE_BYTES = 10 * 1024 * 1024;
    public static final int MAX_ITEMS = 100;
    public static final long MAX_AGE_MS = 24L * 60 * 60 * 1000;
    public static final double MAX_WAIT_SECONDS = 30.0;
    /** event ペイロード上限。Python版 storage.py と同一の16KB
     *  (無制限だと100件でGB級になるため)。 */
    public static final int MAX_EVENT_PAYLOAD_BYTES = 16 * 1024;
    /** 種別ごとの合計容量上限 (古いものから削除)。 */
    public static final long MAX_TOTAL_BYTES_PER_KIND = 200L * 1024 * 1024;
    public static final int MAX_NAME_CHARS = 200;
    /** 冪等キーの最大長 (HA統合・Python版relayと同一契約)。
     *  超過・文字種不正は切り詰めず拒否する (切り詰めると別キーが
     *  衝突して誤って重複扱いになるため)。
     *  ワーカーのキーは "hybrid-" + 32桁hex = 39文字。 */
    public static final int MAX_IDEMPOTENCY_KEY_CHARS = 128;
    public static final int MAX_TEXT_CHARS = 2000;

    public static class StorageException extends Exception {
        public StorageException(String msg) { super(msg); }
    }

    public static class Item {
        public long id;
        public String createdAt;
        public long tsMs;
        public String filename;
        public String contentType;
        public long fileBytes;
        // utterances
        public String name;
        public double seconds;
        /** 発話者のDiscordユーザーID (数字文字列)。ワーカー側の
         *  許可リスト (allowed_user_ids) 判定用。無ければ null。 */
        public String userId;
        /** events (joined等) の参加者ユーザーID一覧。無ければ null。 */
        public List<String> userIds;
        /** 冪等性キー (旧名 client_id)。公開JSONには出さない。 */
        public String clientId;
        /** 冪等性キー (idempotency_key / Idempotency-Key ヘッダー)。
         *  client_id と同じキー空間で、保存時は両方に同じ値を入れる
         *  (HA統合・Python版relayと同一)。公開JSONには出さない。 */
        public String idempotencyKey;
        // replies
        public String text;
        public String inReplyTo;
        /** 返答の配送方式。"text" は音声ファイルなしで text を
         *  端末内 chibi-tts で合成する (HA統合 0.1.2 と同一契約)。
         *  音声返答は null (公開JSONでは "audio")。 */
        public String delivery;
        // events
        public String type;
        public String payloadJson; // 生JSON (null可)
    }

    /** seq ファイル名 (baseDir 直下)。孤児掃除の対象外。 */
    static final String SEQ_FILE_NAME = "seq.txt";
    /** 1回に予約する ID ブロック。発行のたびに書かずに済む大きさ。 */
    static final long SEQ_BLOCK = 1000L;

    private final File baseDir;
    private final Map<String, List<Item>> index = new LinkedHashMap<>();
    /** 種別ごとの発行済みID高水位。項目が期限切れ・上限で全て消えても
     *  latest_id が 0 へ巻き戻らないようにする (消費側が巻き戻りを
     *  再起動と誤検知してカーソルを戻すのを防ぐ)。再起動時は seq の
     *  下限 (発行済みID以上) で初期化する。 */
    private final Map<String, Long> latestByKind = new LinkedHashMap<>();
    /** 最後に発行した ID (未発行時は予約開始値)。 */
    private long seq;
    /** 永続化済みの予約上限。この値までの ID は発行してよい。 */
    private long seqReservedUntil;

    public BridgeStore(File baseDir) {
        this.baseDir = baseDir;
        for (String kind : new String[]{"utterances", "replies", "events"}) {
            index.put(kind, new ArrayList<Item>());
        }
        // seq を最初に検証する。破損していたら fail-close で止まるが、
        // その前に孤児掃除でファイルを消してしまわないため
        // (掃除 -> seq破損で起動失敗、だと復旧前に音声だけ消える)。
        long persisted = readPersistedSeq();
        //noinspection ResultOfMethodCallIgnored
        new File(baseDir, "utterances").mkdirs();
        //noinspection ResultOfMethodCallIgnored
        new File(baseDir, "replies").mkdirs();
        // 孤児ファイル名からも最大 ID を拾う (seq ファイル破損時の保険。
        // Python版 storage.py と同じ考え方)。掃除より前に読む。
        long scanned = scanMaxFileId();
        cleanupOrphans();
        long floor = Math.max(persisted,
                Math.max(scanned, System.currentTimeMillis() / 1000L));
        this.seq = floor;
        this.seqReservedUntil = floor;
        for (String kind : index.keySet()) {
            latestByKind.put(kind, floor);
        }
        reserveSeqBlock(); // 失敗時は IllegalStateException (fail-close)
    }

    private long scanMaxFileId() {
        long max = 0;
        for (String kind : new String[]{"utterances", "replies"}) {
            File[] files = new File(baseDir, kind).listFiles();
            if (files == null) continue;
            for (File f : files) {
                // 自分が生成した名前だけを ID として数える
                // (無関係な "123.txt" 等で下限を吊り上げない)
                long id = generatedFileId(kind, f.getName());
                if (id > 0) max = Math.max(max, id);
            }
        }
        return max;
    }

    /** seq ファイルを読む。無ければ 0、読めない/壊れていれば例外。 */
    private long readPersistedSeq() {
        File file = new File(baseDir, SEQ_FILE_NAME);
        if (!file.isFile()) return 0;
        byte[] buf = new byte[64];
        int n;
        try (FileInputStream in = new FileInputStream(file)) {
            n = in.read(buf);
            if (n < 0) throw new IOException("empty seq file");
            if (in.read() >= 0) throw new IOException("seq file too large");
        } catch (IOException e) {
            throw new IllegalStateException(
                    "ID seq ファイルを読めません: " + e.getMessage(), e);
        }
        try {
            long value = Long.parseLong(
                    new String(buf, 0, n, StandardCharsets.US_ASCII).trim());
            if (value < 0) throw new NumberFormatException("negative");
            return value;
        } catch (NumberFormatException e) {
            // 壊れた seq を 0 に戻すと ID が巻き戻る。黙って復旧しない。
            throw new IllegalStateException(
                    "ID seq ファイルが壊れています (ID巻き戻り防止のため停止)", e);
        }
    }

    /**
     * 次の ID ブロックを予約して永続化する (tmp 書き込み + fsync +
     * 原子的 rename)。呼び出し側は this のロック保持前提
     * (生成時は単一スレッド)。
     */
    private void reserveSeqBlock() {
        long until = seq + SEQ_BLOCK;
        if (until < seq) { // long 溢れ (到達不能だが念のため)
            throw new IllegalStateException("ID seq が上限に達しました");
        }
        File tmp = new File(baseDir, SEQ_FILE_NAME + ".tmp");
        File dst = new File(baseDir, SEQ_FILE_NAME);
        try (FileOutputStream out = new FileOutputStream(tmp)) {
            out.write(Long.toString(until)
                    .getBytes(StandardCharsets.US_ASCII));
            out.flush();
            out.getFD().sync();
        } catch (IOException e) {
            throw new IllegalStateException(
                    "ID seq を永続化できません: " + e.getMessage(), e);
        }
        if (!tmp.renameTo(dst)) {
            // rename できない環境向けフォールバック (上書き書き込み)。
            // 途中で落ちると seq が壊れて次回 fail-close になるが、
            // 巻き戻りはしない。
            try (FileOutputStream out = new FileOutputStream(dst)) {
                out.write(Long.toString(until)
                        .getBytes(StandardCharsets.US_ASCII));
                out.flush();
                out.getFD().sync();
            } catch (IOException e) {
                throw new IllegalStateException(
                        "ID seq を永続化できません: " + e.getMessage(), e);
            }
            //noinspection ResultOfMethodCallIgnored
            tmp.delete();
        }
        seqReservedUntil = until;
    }

    /**
     * 自分が生成するファイル名か (utterances/replies とも
     * "<id>.wav" / ".ogg" / ".opus"。id は先行ゼロなしの
     * 正の10進数)。孤児掃除と ID 走査はこの名前だけを対象にする。
     * 保存先に無関係なファイルが置かれていても消さないため。
     * @return 生成名なら ID、それ以外は -1
     */
    static long generatedFileId(String kind, String name) {
        if (name == null) return -1;
        int dot = name.lastIndexOf('.');
        if (dot <= 0) return -1;
        String ext = name.substring(dot + 1);
        boolean extOk = "wav".equals(ext) || "ogg".equals(ext)
                || "opus".equals(ext);
        if (!extOk) return -1;
        String digits = name.substring(0, dot);
        if (digits.length() > 19 || digits.charAt(0) == '0') return -1;
        for (int i = 0; i < digits.length(); i++) {
            char c = digits.charAt(i);
            if (c < '0' || c > '9') return -1;
        }
        try {
            long id = Long.parseLong(digits);
            return id > 0 ? id : -1;
        } catch (NumberFormatException e) {
            return -1;
        }
    }

    /**
     * index に無い生成ファイルを削除する。生成直後は index が空なので
     * 前回起動分は全て孤児として消える。稼働中に呼ばれた場合は
     * index にあるファイルは残す。生成名でないファイル (利用者が
     * 置いたもの等) は対象外で、決して消さない。
     * @return 削除したファイル数
     */
    public synchronized int cleanupOrphans() {
        int removed = 0;
        for (String kind : new String[]{"utterances", "replies"}) {
            java.util.Set<String> keep = new java.util.HashSet<>();
            for (Item item : index.get(kind)) {
                if (item.filename != null) keep.add(item.filename);
            }
            File[] files = new File(baseDir, kind).listFiles();
            if (files == null) continue;
            for (File f : files) {
                if (f.isFile() && !keep.contains(f.getName())
                        && generatedFileId(kind, f.getName()) > 0) {
                    //noinspection ResultOfMethodCallIgnored
                    if (f.delete()) removed++;
                }
            }
        }
        return removed;
    }

    /** NaN / Infinity / 負数 / 過大な秒数を安全な値へ。 */
    public static double sanitizeSeconds(double seconds) {
        if (Double.isNaN(seconds) || Double.isInfinite(seconds)
                || seconds < 0) {
            return 0.0;
        }
        return Math.min(seconds, 3600.0);
    }

    private static String cap(String s, int maxChars) {
        if (s == null) return "";
        return s.length() > maxChars ? s.substring(0, maxChars) : s;
    }

    /** DiscordユーザーIDとして妥当か (数字のみ・20桁まで・0でない)。 */
    public static boolean isValidUserId(String s) {
        if (s == null) return false;
        String t = s.trim();
        if (t.isEmpty() || t.length() > 20) return false;
        boolean nonZero = false;
        for (int i = 0; i < t.length(); i++) {
            char c = t.charAt(i);
            if (c < '0' || c > '9') return false;
            if (c != '0') nonZero = true;
        }
        return nonZero;
    }

    /** 不正なユーザーIDは保存しない (許可リスト判定を誤らせない)。 */
    static String sanitizeUserId(String s) {
        return isValidUserId(s) ? s.trim() : null;
    }

    static List<String> sanitizeUserIds(List<String> ids) {
        if (ids == null || ids.isEmpty()) return null;
        List<String> out = new ArrayList<>();
        for (String id : ids) {
            String v = sanitizeUserId(id);
            if (v != null && !out.contains(v)) out.add(v);
            if (out.size() >= 100) break;
        }
        return out.isEmpty() ? null : out;
    }

    /** 冪等キーの検証 (HA統合・Python版relayと同一契約)。
     *  空は無し扱い。1〜128文字の [A-Za-z0-9._~:-] のみ受け付け、
     *  長すぎる・空白/制御/非ASCIIを含むものは切り詰め/破棄せず
     *  拒否する (破棄すると安全な再送が重複になり、切り詰めると
     *  別々の投稿が衝突しうる)。 */
    static String validateIdempotencyKey(String s, String field)
            throws StorageException {
        if (s == null || s.isEmpty()) return null;
        if (s.length() > MAX_IDEMPOTENCY_KEY_CHARS) {
            throw new StorageException("invalid " + field);
        }
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            boolean ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                    || (c >= '0' && c <= '9')
                    || c == '.' || c == '_' || c == '~'
                    || c == ':' || c == '-';
            if (!ok) throw new StorageException("invalid " + field);
        }
        return s;
    }

    static String sanitizeClientId(String s) throws StorageException {
        return validateIdempotencyKey(s, "client_id");
    }

    static String sanitizeIdempotencyKey(String s)
            throws StorageException {
        return validateIdempotencyKey(s, "idempotency_key");
    }

    /** client_id (旧名) と idempotency_key を1つのキーへまとめる。
     *  同じキー空間なので再送時に綴りを変えても重複しない。両方
     *  あって食い違う場合は曖昧なので拒否する (HA統合と同一)。 */
    static String resolveIdempotencyKey(String clientId,
                                        String idempotencyKey)
            throws StorageException {
        String legacy = sanitizeClientId(clientId);
        String key = sanitizeIdempotencyKey(idempotencyKey);
        if (legacy != null && key != null && !legacy.equals(key)) {
            throw new StorageException(
                    "client_id and idempotency_key differ; "
                    + "send only one key");
        }
        return key != null ? key : legacy;
    }

    /** 冪等性: 同じキーの再送は既存項目を返す (client_id /
     *  idempotency_key どちらの綴りで保存されていても一致する)。
     *  二重保存しないため返答の二重再生も起きない。期限切れ項目は
     *  返さないよう、先に prune してから探す。 */
    private Item findDuplicate(String kind, String key) {
        if (key == null) return null;
        prune(kind);
        for (Item item : index.get(kind)) {
            if (key.equals(item.clientId)
                    || key.equals(item.idempotencyKey)) {
                return item;
            }
        }
        return null;
    }

    // -- 検証 (storage.py と同一) --------------------------------------
    private static void checkSize(byte[] data) throws StorageException {
        if (data == null || data.length == 0) throw new StorageException("empty file");
        if (data.length > MAX_FILE_BYTES) throw new StorageException("file too large");
    }

    static boolean isWav(byte[] d) {
        return d.length >= 44
                && d[0] == 'R' && d[1] == 'I' && d[2] == 'F' && d[3] == 'F'
                && d[8] == 'W' && d[9] == 'A' && d[10] == 'V' && d[11] == 'E';
    }

    /** wav ヘッダー妥当性 (ReplyAudio の再生可能範囲と同一)。
     * RIFF/WAVE マジックだけでは異常なチャンネル数・レート・長さの
     * 細工wavを保存してしまうため、fmt/data チャンクまで検証する。
     * 対応は PCM 8/16/24/32bit と float32、1-2ch、8000-192000Hz、
     * 48kHz化後 16Mフレーム (約341秒) まで。 */
    static void validateWavHeader(byte[] data) throws StorageException {
        int channels = -1;
        int sampleRate = -1;
        int bitsPerSample = -1;
        int audioFormat = 1;
        long dataBytes = -1;
        int pos = 12;
        while (pos + 8 <= data.length) {
            String id = new String(data, pos, 4,
                    java.nio.charset.StandardCharsets.US_ASCII);
            long size = le32u(data, pos + 4);
            int body = pos + 8;
            if (size > data.length - body) {
                throw new StorageException("wav chunk is truncated");
            }
            if ("fmt ".equals(id) && channels < 0) {
                if (size < 16) {
                    throw new StorageException("wav fmt chunk is too small");
                }
                audioFormat = le16(data, body);
                channels = le16(data, body + 2);
                sampleRate = (int) le32u(data, body + 4);
                bitsPerSample = le16(data, body + 14);
                if (audioFormat == 0xFFFE && size >= 40) {
                    audioFormat = le16(data, body + 24);
                }
            } else if ("data".equals(id) && dataBytes < 0) {
                dataBytes = size;
            }
            long next = (long) body + size + ((size & 1) != 0 ? 1 : 0);
            if (next <= pos || next > data.length) break;
            pos = (int) next;
        }
        if (channels < 0) {
            throw new StorageException("wav fmt chunk is missing");
        }
        if (dataBytes < 0) {
            throw new StorageException("wav data chunk is missing");
        }
        if (channels < 1 || channels > 2) {
            throw new StorageException(
                    "invalid wav channel count: " + channels);
        }
        if (sampleRate < 8000 || sampleRate > 192000) {
            throw new StorageException(
                    "invalid wav sample rate: " + sampleRate);
        }
        boolean isFloat = audioFormat == 3;
        if (isFloat && bitsPerSample != 32) {
            throw new StorageException("float wav must be 32bit");
        }
        if (!isFloat && (audioFormat != 1
                || (bitsPerSample != 8 && bitsPerSample != 16
                    && bitsPerSample != 24 && bitsPerSample != 32))) {
            throw new StorageException("unsupported wav format: format="
                    + audioFormat + " bits=" + bitsPerSample);
        }
        long frames = dataBytes / (channels * (bitsPerSample / 8));
        if (frames <= 0) {
            throw new StorageException("wav has no audio data");
        }
        long outFrames = Math.round((double) frames * 48000 / sampleRate);
        if (outFrames > 16L * 1024 * 1024) {
            throw new StorageException("wav is too long");
        }
    }

    private static int le16(byte[] d, int off) {
        return (d[off] & 0xFF) | ((d[off + 1] & 0xFF) << 8);
    }

    private static long le32u(byte[] d, int off) {
        return (d[off] & 0xFFL) | ((d[off + 1] & 0xFFL) << 8)
                | ((d[off + 2] & 0xFFL) << 16)
                | ((d[off + 3] & 0xFFL) << 24);
    }

    static boolean isOggOpus(byte[] d) {
        if (d.length < 4 || d[0] != 'O' || d[1] != 'g' || d[2] != 'g' || d[3] != 'S') {
            return false;
        }
        String head = new String(d, 0, Math.min(d.length, 128),
                java.nio.charset.StandardCharsets.ISO_8859_1);
        return head.contains("OpusHead");
    }

    /** @return {ext, contentType} */
    static String[] detectReplyFormat(byte[] data, String filename)
            throws StorageException {
        checkSize(data);
        if (isWav(data)) {
            validateWavHeader(data);
            return new String[]{"wav", "audio/wav"};
        }
        if (isOggOpus(data)) {
            boolean ogg = filename != null
                    && filename.toLowerCase(java.util.Locale.US).endsWith(".ogg");
            return ogg ? new String[]{"ogg", "audio/ogg"}
                       : new String[]{"opus", "audio/opus"};
        }
        throw new StorageException("not a wav or ogg opus file");
    }

    // -- 追加 -----------------------------------------------------------
    public synchronized Item addUtterance(byte[] data, String name, double seconds)
            throws StorageException, IOException {
        return addUtterance(data, name, seconds, null, null);
    }

    public synchronized Item addUtterance(byte[] data, String name,
                                          double seconds, String userId,
                                          String clientId)
            throws StorageException, IOException {
        return addUtterance(data, name, seconds, userId, clientId, null);
    }

    public synchronized Item addUtterance(byte[] data, String name,
                                          double seconds, String userId,
                                          String clientId,
                                          String idempotencyKey)
            throws StorageException, IOException {
        return addUtterance(data, name, seconds, userId, clientId,
                idempotencyKey, null);
    }

    public synchronized Item addUtterance(byte[] data, String name,
                                          double seconds, String userId,
                                          String clientId,
                                          String idempotencyKey,
                                          String filename)
            throws StorageException, IOException {
        String key = resolveIdempotencyKey(clientId, idempotencyKey);
        // 重複判定は本文検証より先。再送本文が壊れていても既存を返す。
        Item existing = findDuplicate("utterances", key);
        if (existing != null) return existing;
        // 発話はwavに加えてOgg Opus (圧縮登録) も受け付ける
        String[] fmt = detectReplyFormat(data, filename);
        Item item = addFile("utterances", data, fmt[0], fmt[1]);
        item.name = cap(name, MAX_NAME_CHARS);
        item.seconds = sanitizeSeconds(seconds);
        item.userId = sanitizeUserId(userId);
        item.clientId = key;
        item.idempotencyKey = key;
        return item;
    }

    public synchronized Item addReply(byte[] data, String text, String inReplyTo,
                                      String filename)
            throws StorageException, IOException {
        return addReply(data, text, inReplyTo, filename, null);
    }

    public synchronized Item addReply(byte[] data, String text, String inReplyTo,
                                      String filename, String clientId)
            throws StorageException, IOException {
        return addReply(data, text, inReplyTo, filename, clientId, null);
    }

    public synchronized Item addReply(byte[] data, String text, String inReplyTo,
                                      String filename, String clientId,
                                      String idempotencyKey)
            throws StorageException, IOException {
        String key = resolveIdempotencyKey(clientId, idempotencyKey);
        // 重複判定は本文検証より先。再送本文が壊れていても既存を返す
        // (二重保存しないので再生側でも二重再生にならない)。
        Item existing = findDuplicate("replies", key);
        if (existing != null) return existing;
        String[] fmt = detectReplyFormat(data, filename);
        Item item = addFile("replies", data, fmt[0], fmt[1]);
        item.text = cap(text, MAX_TEXT_CHARS);
        item.inReplyTo = inReplyTo == null ? null : cap(inReplyTo, 64);
        item.clientId = key;
        item.idempotencyKey = key;
        return item;
    }

    /**
     * text-only 返答を保存する (HA統合 storage.add_reply_text と同一契約)。
     * 音声ファイルは作らず delivery="text"、filename=null、
     * content_type="text/plain"。再生側が text を端末内で合成する。
     * 空文は拒否する (ワーカーが audio へフォールバックできるよう
     * 400 にする)。冪等キーの重複は既存項目を返す。
     */
    public synchronized Item addReplyText(String text, String inReplyTo,
                                          String clientId,
                                          String idempotencyKey)
            throws StorageException {
        String trimmed = text == null ? "" : text.trim();
        if (trimmed.isEmpty()) {
            throw new StorageException("text reply is empty");
        }
        String key = resolveIdempotencyKey(clientId, idempotencyKey);
        Item existing = findDuplicate("replies", key);
        if (existing != null) return existing;
        Item item = newItem();
        item.filename = null;
        item.contentType = "text/plain";
        item.delivery = "text";
        item.text = cap(trimmed, MAX_TEXT_CHARS);
        item.inReplyTo = inReplyTo == null ? null : cap(inReplyTo, 64);
        item.fileBytes = item.text.getBytes(
                StandardCharsets.UTF_8).length;
        item.clientId = key;
        item.idempotencyKey = key;
        index.get("replies").add(item);
        latestByKind.put("replies",
                Math.max(latestByKind.get("replies"), item.id));
        prune("replies");
        notifyAll(); // ロングポーリング起床用
        return item;
    }

    public synchronized Item addEvent(String type, String payloadJson)
            throws StorageException {
        return addEvent(type, payloadJson, null, null);
    }

    public synchronized Item addEvent(String type, String payloadJson,
                                      String clientId, List<String> userIds)
            throws StorageException {
        return addEvent(type, payloadJson, clientId, userIds, null);
    }

    public synchronized Item addEvent(String type, String payloadJson,
                                      String clientId, List<String> userIds,
                                      String idempotencyKey)
            throws StorageException {
        if (type == null || type.isEmpty() || type.length() > 100) {
            throw new StorageException("type is required");
        }
        String key = resolveIdempotencyKey(clientId, idempotencyKey);
        Item existing = findDuplicate("events", key);
        if (existing != null) return existing;
        if (payloadJson != null && payloadJson.getBytes(
                java.nio.charset.StandardCharsets.UTF_8).length
                > MAX_EVENT_PAYLOAD_BYTES) {
            throw new StorageException("event payload too large");
        }
        Item item = newItem();
        item.type = type;
        item.payloadJson = payloadJson;
        item.clientId = key;
        item.idempotencyKey = key;
        item.userIds = sanitizeUserIds(userIds);
        index.get("events").add(item);
        latestByKind.put("events",
                Math.max(latestByKind.get("events"), item.id));
        prune("events");
        notifyAll(); // ロングポーリング起床用
        return item;
    }

    private Item newItem() {
        if (seq >= seqReservedUntil) {
            // 予約ブロックを使い切ったら、発行前に次を永続化する。
            // 失敗したら ID を発行しない (巻き戻り防止)。
            reserveSeqBlock();
        }
        Item item = new Item();
        item.id = ++seq;
        item.createdAt = Instant.now().toString();
        item.tsMs = System.currentTimeMillis();
        return item;
    }

    /** テスト用: 最後に発行した ID (未発行時は開始値)。 */
    synchronized long lastIssuedId() {
        return seq;
    }

    private Item addFile(String kind, byte[] data, String ext, String contentType)
            throws IOException {
        Item item = newItem();
        item.filename = item.id + "." + ext;
        item.contentType = contentType;
        item.fileBytes = data.length;
        File out = new File(new File(baseDir, kind), item.filename);
        try (FileOutputStream fos = new FileOutputStream(out)) {
            fos.write(data);
        } catch (IOException e) {
            // 書きかけファイルを残さない (到達不能な孤児になるため)
            //noinspection ResultOfMethodCallIgnored
            out.delete();
            throw e;
        }
        index.get(kind).add(item);
        latestByKind.put(kind,
                Math.max(latestByKind.get(kind), item.id));
        prune(kind);
        notifyAll(); // ロングポーリング起床用
        return item;
    }

    private void prune(String kind) {
        List<Item> items = index.get(kind);
        long cutoff = System.currentTimeMillis() - MAX_AGE_MS;
        List<Item> kept = new ArrayList<>();
        for (Item item : items) {
            if (item.tsMs < cutoff) {
                unlink(kind, item);
            } else {
                kept.add(item);
            }
        }
        while (kept.size() > MAX_ITEMS) {
            unlink(kind, kept.remove(0));
        }
        long total = 0;
        for (Item item : kept) total += item.fileBytes;
        while (total > MAX_TOTAL_BYTES_PER_KIND && kept.size() > 1) {
            Item removed = kept.remove(0);
            total -= removed.fileBytes;
            unlink(kind, removed);
        }
        index.put(kind, kept);
    }

    private void unlink(String kind, Item item) {
        if ("events".equals(kind) || item.filename == null) return;
        //noinspection ResultOfMethodCallIgnored
        new File(new File(baseDir, kind), item.filename).delete();
    }

    // -- 読み取り -------------------------------------------------------
    public static class ListResult {
        public final List<Item> items;
        public final String latestId;
        ListResult(List<Item> items, String latestId) {
            this.items = items;
            this.latestId = latestId;
        }
    }

    /**
     * after カーソルの検証 (Python版 parse_after_id と同一)。
     * 数値IDでない値は 0 へ黙って落とさず拒否する
     * (旧実装は after=garbage で全件返していた)。
     * 19桁で long を超える値は「全てより新しい」として飽和させる。
     */
    public static long parseAfterId(String after) {
        if (after == null || after.isEmpty() || after.length() > 19) {
            throw new IllegalArgumentException("invalid after id");
        }
        for (int i = 0; i < after.length(); i++) {
            char c = after.charAt(i);
            if (c < '0' || c > '9') {
                throw new IllegalArgumentException("invalid after id");
            }
        }
        try {
            return Long.parseLong(after);
        } catch (NumberFormatException e) {
            return Long.MAX_VALUE;
        }
    }

    /** after=null は空リスト + latest_id のみ (Python版・HA統合と同じ)。
     *  latest_id は種別ごとの高水位で、空でも 0 へ巻き戻らない。
     *  不正な after は IllegalArgumentException (サーバーは400)。 */
    public synchronized ListResult listAfter(String kind, String after) {
        long afterNum = after == null ? -1 : parseAfterId(after);
        if (!index.containsKey(kind)) {
            return new ListResult(new ArrayList<Item>(),
                    String.valueOf(seq));
        }
        prune(kind);
        List<Item> items = index.get(kind);
        long latest = latestByKind.get(kind);
        if (!items.isEmpty()) {
            latest = Math.max(latest, items.get(items.size() - 1).id);
        }
        List<Item> out = new ArrayList<>();
        if (after != null) {
            for (Item item : items) {
                if (item.id > afterNum) out.add(item);
            }
        }
        return new ListResult(out, String.valueOf(latest));
    }

    /**
     * after より新しい項目が来るか、期限が切れるまで待つ
     * (ロングポーリング用)。50ms ポーリングで電池とロックを浪費しない
     * よう、追加時の notifyAll で起きる。期限切れ削除だけでは起きない
     * (新着ではないため)。呼び出し側がサーバー停止を検知できるよう、
     * 待ちは最大1秒刻みに区切る。
     *
     * @return 待った後の listAfter 結果
     */
    public synchronized ListResult waitAfter(String kind, String after,
                                             long deadlineMs) {
        ListResult result = listAfter(kind, after);
        while (result.items.isEmpty()) {
            long remaining = deadlineMs - System.currentTimeMillis();
            if (remaining <= 0) break;
            try {
                wait(Math.min(remaining, 1000L));
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                break;
            }
            result = listAfter(kind, after);
        }
        return result;
    }

    /** @return {file, filename, contentType} 相当。無ければ null。 */
    public synchronized Object[] fileInfo(String kind, String itemId) {
        if (!index.containsKey(kind)) return null;
        prune(kind); // 期限切れは返さず、ファイルも消す
        if (itemId == null || itemId.isEmpty()) return null;
        for (int i = 0; i < itemId.length(); i++) {
            if (!Character.isDigit(itemId.charAt(i))) return null;
        }
        long id;
        try {
            id = Long.parseLong(itemId);
        } catch (NumberFormatException e) {
            return null;
        }
        for (Item item : index.get(kind)) {
            if (item.id == id) {
                // text返答は音声ファイルを持たない (HA統合と同一)
                if (item.filename == null) return null;
                File f = new File(new File(baseDir, kind), item.filename);
                if (!f.isFile()) return null;
                return new Object[]{f, item.filename, item.contentType};
            }
        }
        return null;
    }

    public synchronized Map<String, Integer> counts() {
        for (String kind : new String[]{"utterances", "replies", "events"}) {
            prune(kind);
        }
        Map<String, Integer> c = new LinkedHashMap<>();
        for (Map.Entry<String, List<Item>> e : index.entrySet()) {
            c.put(e.getKey(), e.getValue().size());
        }
        return c;
    }

    // -- JSON (storage.py _public と同一形式) ---------------------------
    public static String publicJson(String kind, Item item) {
        StringBuilder sb = new StringBuilder();
        sb.append("{\"id\":").append(jsonString(String.valueOf(item.id)));
        sb.append(",\"created_at\":").append(jsonString(item.createdAt));
        if ("utterances".equals(kind)) {
            sb.append(",\"name\":").append(jsonString(item.name == null ? "" : item.name));
            sb.append(",\"seconds\":").append(jsonNumber(item.seconds));
            sb.append(",\"filename\":").append(jsonString(
                    item.filename == null ? item.id + ".wav" : item.filename));
            sb.append(",\"content_type\":").append(jsonString(
                    item.contentType == null ? "audio/wav" : item.contentType));
            if (item.userId != null) {
                sb.append(",\"user_id\":").append(jsonString(item.userId));
            }
        } else if ("replies".equals(kind)) {
            sb.append(",\"text\":").append(jsonString(item.text == null ? "" : item.text));
            sb.append(",\"in_reply_to\":")
              .append(item.inReplyTo == null ? "null" : jsonString(item.inReplyTo));
            if ("text".equals(item.delivery)) {
                sb.append(",\"delivery\":\"text\"");
                sb.append(",\"filename\":null");
                sb.append(",\"content_type\":\"text/plain\"");
            } else {
                sb.append(",\"delivery\":\"audio\"");
                sb.append(",\"filename\":").append(jsonString(item.filename));
                sb.append(",\"content_type\":").append(jsonString(item.contentType));
            }
        } else if ("events".equals(kind)) {
            sb.append(",\"type\":").append(jsonString(item.type == null ? "" : item.type));
            if (item.userIds != null && !item.userIds.isEmpty()) {
                sb.append(",\"user_ids\":[");
                for (int i = 0; i < item.userIds.size(); i++) {
                    if (i > 0) sb.append(',');
                    sb.append(jsonString(item.userIds.get(i)));
                }
                sb.append(']');
            }
            if (item.payloadJson != null) {
                sb.append(",\"payload\":").append(item.payloadJson);
            }
        }
        sb.append('}');
        return sb.toString();
    }

    public static String jsonString(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 2);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
        return sb.toString();
    }

    private static String jsonNumber(double v) {
        v = sanitizeSeconds(v); // NaN/Infinity を不正JSONとして出さない
        if (v == Math.floor(v)) {
            // Python の json は 1.0 を "1.0" と出す。数値として等価だが形を寄せる。
            return String.format(java.util.Locale.US, "%.1f", v);
        }
        return String.valueOf(v);
    }
}
