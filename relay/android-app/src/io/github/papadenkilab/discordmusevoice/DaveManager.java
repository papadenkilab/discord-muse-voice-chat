package io.github.papadenkilab.discordmusevoice;

import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;

import moe.kyokobot.libdave.Codec;
import moe.kyokobot.libdave.CommitResult;
import moe.kyokobot.libdave.DaveFactory;
import moe.kyokobot.libdave.Decryptor;
import moe.kyokobot.libdave.Encryptor;
import moe.kyokobot.libdave.KeyRatchet;
import moe.kyokobot.libdave.MediaType;
import moe.kyokobot.libdave.NativeDaveFactory;
import moe.kyokobot.libdave.RosterMap;
import moe.kyokobot.libdave.Session;
import moe.kyokobot.libdave.callbacks.MLSFailureCallback;

/**
 * DAVE (E2EE) セッション管理。libdave-jvm の adapter-jda に含まれる
 * DAVEManager (Apache-2.0) の状態遷移を、JDA 依存を外して移植したもの。
 * MLS 本体は vendoring した libdave-jvm (公式 libdave C++ の JNI) が担う。
 *
 * Voice Gateway とのやり取りは Callbacks 経由で呼び出し側が行う:
 * - op 25 external sender / 27 proposals / 29 commit / 30 welcome (binary)
 * - op 21 prepare transition / 22 execute / 24 prepare epoch (JSON)
 * - こちらから送る op 26 key package / 28 commit+welcome (binary)、
 *   op 23 transition ready / 31 invalid commit welcome (JSON)
 *
 * fail-close: DAVE が無効 (protocol version 0)・鍵未確立・未対応
 * バージョンのときは passthrough (平文Opus) に落とさず、音声の
 * 暗号化/復号を拒否する (encrypt/decrypt が null を返す)。
 */
final class DaveManager implements AutoCloseable {
    interface Callbacks {
        void sendBinary(int opcode, byte[] payload);
        void sendTransitionReady(int transitionId);
        void sendInvalidCommitWelcome(int transitionId);
    }

    private static final long MLS_NEW_GROUP_EPOCH = 1L;
    private static final int INIT_TRANSITION_ID = 0;

    private final Object lock = new Object();
    /** lock 保持中に発生したコールバック。lock を離してから実行する
     *  (コールバック先の送信失敗 -> 切断処理 -> stateLock 取得と、
     *  stateLock 保持中の addUser -> この lock 取得が逆順になって
     *  デッドロックするのを防ぐ)。 */
    private final java.util.List<Runnable> pendingCallbacks =
            new java.util.ArrayList<>();
    /** 認識ユーザー数上限 (Decryptor は native 資源のため)。 */
    private static final int MAX_RECOGNIZED_USERS = 256;
    /** 未実行 transition 数上限。 */
    private static final int MAX_PENDING_TRANSITIONS = 64;
    private final DaveFactory factory;
    private final Session session;
    private final Encryptor selfEncryptor;
    private final Callbacks callbacks;
    private final long channelId;
    private final long selfUserId;
    private final String selfUserIdString;
    private final int maxProtocolVersion;

    private final Map<Long, Decryptor> decryptors = new HashMap<>();
    private final Set<Long> recognizedUserIds = new HashSet<>();
    private final Map<Long, byte[]> activeE2EEUsers = new HashMap<>();
    /** key ratchet を設定済み (復号してよい) ユーザー。 */
    private final Set<Long> ratchetUsers = new HashSet<>();
    private final Map<Integer, Integer> pendingTransitions = new HashMap<>();

    private KeyRatchet selfKeyRatchet = null;
    private int currentProtocolVersion = 0;
    private boolean sessionInitialized = false;
    private byte[] lastExternalSender = null;
    private volatile boolean closed = false;

    DaveManager(long selfUserId, long channelId, Callbacks callbacks) {
        this.factory = new NativeDaveFactory();
        this.selfUserId = selfUserId;
        this.selfUserIdString = Long.toUnsignedString(selfUserId);
        this.channelId = channelId;
        this.callbacks = callbacks;
        this.session = factory.createSession("", "", new MLSFailureCallback() {
            @Override public void onFailure(String source, String reason) {
                // reason にはID等が混ざりうるため出さない
                LogStore.add("[dave] MLS失敗 source=" + source);
            }
        });
        this.selfEncryptor = factory.createEncryptor();
        // 鍵が無い間は平文で送らず、encrypt 側で拒否する (fail-close)
        this.selfEncryptor.setPassthroughMode(false);
        this.maxProtocolVersion = factory.maxSupportedProtocolVersion();
    }

    /** native ライブラリが読めるか (arm64 以外では false)。 */
    static boolean isNativeAvailable() {
        try {
            NativeDaveFactory.ensureAvailable();
            return true;
        } catch (Throwable t) {
            LogStore.add("[dave] nativeライブラリを読み込めません: " + t
                    + " (arm64-v8a端末専用です)");
            return false;
        }
    }

    /** lock 保持前提でコールバックを積む。実行は drainCallbacks。 */
    private void queueCallback(final Runnable callback) {
        pendingCallbacks.add(callback);
    }

    /** 積まれたコールバックを lock の外で順に実行する。 */
    private void drainCallbacks() {
        java.util.List<Runnable> pending;
        synchronized (lock) {
            if (pendingCallbacks.isEmpty()) return;
            pending = new java.util.ArrayList<>(pendingCallbacks);
            pendingCallbacks.clear();
        }
        for (Runnable callback : pending) {
            try {
                callback.run();
            } catch (Exception ignored) {
                // 送信失敗は呼び出し側 (WsClient) が切断として処理する
            }
        }
    }

    int maxProtocolVersion() {
        return maxProtocolVersion;
    }

    int currentProtocolVersion() {
        synchronized (lock) {
            return currentProtocolVersion;
        }
    }

    void assignSsrcToCodec(int ssrc) {
        synchronized (lock) {
            if (!closed) selfEncryptor.assignSsrcToCodec(ssrc, Codec.OPUS);
        }
    }

    void addUser(long userId) {
        synchronized (lock) {
            if (closed || userId == selfUserId) return;
            if (!recognizedUserIds.contains(userId)
                    && recognizedUserIds.size() >= MAX_RECOGNIZED_USERS) {
                return;
            }
            recognizedUserIds.add(userId);
            Decryptor decryptor = decryptors.get(userId);
            if (decryptor == null) {
                decryptor = factory.createDecryptor();
                decryptors.put(userId, decryptor);
                decryptor.transitionToPassthroughMode(false);
            }
        }
    }

    void removeUser(long userId) {
        synchronized (lock) {
            recognizedUserIds.remove(userId);
            activeE2EEUsers.remove(userId);
            ratchetUsers.remove(userId);
            Decryptor decryptor = decryptors.remove(userId);
            if (decryptor != null) {
                try { decryptor.close(); } catch (Exception ignored) { }
            }
        }
    }

    /** DAVE 有効かつ自分の鍵が確立しているか。 */
    boolean isE2eeReady() {
        synchronized (lock) {
            return !closed && currentProtocolVersion > 0
                    && selfKeyRatchet != null;
        }
    }

    /** Opus フレームを DAVE 暗号化する。鍵未確立・DAVE無効時は null
     *  (平文では送らない)。 */
    byte[] encrypt(int ssrc, byte[] opusFrame) {
        synchronized (lock) {
            if (closed || currentProtocolVersion <= 0
                    || selfKeyRatchet == null) {
                return null;
            }
            int maxSize = selfEncryptor.getMaxCiphertextByteSize(
                    MediaType.AUDIO, opusFrame.length);
            if (maxSize <= 0 || maxSize > 1024 * 1024) return null;
            byte[] out = new byte[maxSize];
            int n = selfEncryptor.encrypt(MediaType.AUDIO, ssrc, opusFrame, out);
            if (n < 0 || n > out.length) return null;
            byte[] result = new byte[n];
            System.arraycopy(out, 0, result, 0, n);
            return result;
        }
    }

    /** DAVE 復号する。鍵未確立・DAVE無効時は null
     *  (平文として受け入れない)。 */
    byte[] decrypt(long userId, byte[] frame) {
        synchronized (lock) {
            if (closed || currentProtocolVersion <= 0
                    || !ratchetUsers.contains(userId)) {
                return null;
            }
            Decryptor decryptor = decryptors.get(userId);
            if (decryptor == null) return null;
            byte[] out = new byte[Math.max(frame.length, 1)];
            int n = decryptor.decrypt(MediaType.AUDIO, frame, out);
            if (n < 0 || n > out.length) return null;
            byte[] result = new byte[n];
            System.arraycopy(out, 0, result, 0, n);
            return result;
        }
    }

    /** op 4 Session Description の dave_protocol_version。 */
    void onSelectProtocolAck(int protocolVersion) {
        try {
        synchronized (lock) {
            if (closed) return;
            LogStore.add("[dave] protocol version=" + protocolVersion);
            if (!isSupportedVersion(protocolVersion)) {
                LogStore.add("[dave] DAVEが無効/未対応のため音声を"
                        + "送受信しません (fail-close)");
                enterFailClose();
                return;
            }
            daveProtocolInit(protocolVersion);
        }
        } finally {
            drainCallbacks();
        }
    }

    private boolean isSupportedVersion(int protocolVersion) {
        return protocolVersion > 0 && protocolVersion <= maxProtocolVersion;
    }

    /** passthrough に落とさず、鍵と状態を落として音声を止める。 */
    private void enterFailClose() {
        currentProtocolVersion = 0;
        sessionInitialized = false;
        activeE2EEUsers.clear();
        ratchetUsers.clear();
        pendingTransitions.clear();
        if (selfKeyRatchet != null) {
            try { selfKeyRatchet.close(); } catch (Exception ignored) { }
            selfKeyRatchet = null;
        }
        selfEncryptor.setPassthroughMode(false);
        for (Decryptor decryptor : decryptors.values()) {
            decryptor.transitionToPassthroughMode(false);
        }
        try { session.reset(); } catch (Exception ignored) { }
    }

    /** op 21 */
    void onPrepareTransition(int transitionId, int protocolVersion) {
        try {
        synchronized (lock) {
            if (closed) return;
            if (!isSupportedVersion(protocolVersion)) {
                LogStore.add("[dave] DAVE無効/未対応への遷移のため"
                        + "音声を止めます (fail-close)");
                enterFailClose();
                if (transitionId != INIT_TRANSITION_ID) {
                    queueCallback(() -> callbacks.sendTransitionReady(transitionId));
                }
                return;
            }
            prepareRatchets(transitionId, protocolVersion);
            if (transitionId != INIT_TRANSITION_ID) {
                queueCallback(() -> callbacks.sendTransitionReady(transitionId));
            }
        }
        } finally {
            drainCallbacks();
        }
    }

    /** op 22 */
    void onExecuteTransition(int transitionId) {
        synchronized (lock) {
            if (closed) return;
            executeTransition(transitionId);
        }
    }

    /** op 24 */
    void onPrepareEpoch(long epoch, int protocolVersion) {
        try {
        synchronized (lock) {
            if (closed) return;
            if (!isSupportedVersion(protocolVersion)) {
                LogStore.add("[dave] DAVE無効/未対応のepochのため"
                        + "音声を止めます (fail-close)");
                enterFailClose();
                return;
            }
            prepareEpoch(epoch, protocolVersion);
            if (epoch == MLS_NEW_GROUP_EPOCH) {
                sendKeyPackage();
            }
        }
        } finally {
            drainCallbacks();
        }
    }

    /** op 25 (binary payload、seq/opcode 除去済み) */
    void onExternalSender(byte[] payload) {
        synchronized (lock) {
            if (closed) return;
            // Session Description より先に届く場合があるため保持し、
            // init のたびに適用し直す (epoch再作成時も含む)
            lastExternalSender = payload;
            if (sessionInitialized) {
                session.setExternalSender(payload);
            }
        }
    }

    /** op 27 (binary payload、先頭1バイトは append/revoke 種別で libdave が解釈する) */
    void onProposals(byte[] payload) {
        try {
        synchronized (lock) {
            if (closed || !sessionInitialized) return;
            byte[] commitWelcome = session.processProposals(
                    payload, recognizedUserIdArray());
            if (commitWelcome != null && commitWelcome.length > 0) {
                queueCallback(() -> callbacks.sendBinary(28, commitWelcome));
            }
        }
        } finally {
            drainCallbacks();
        }
    }

    /** op 29 */
    void onAnnounceCommit(int transitionId, byte[] commit) {
        try {
        synchronized (lock) {
            if (closed || !sessionInitialized) return;
            CommitResult result = session.processCommit(commit);
            if (result.isIgnored()) {
                pendingTransitions.remove(transitionId);
                return;
            }
            if (result.isFailed()) {
                LogStore.add("[dave] commit処理に失敗。セッションを初期化し直します");
                queueCallback(() -> callbacks.sendInvalidCommitWelcome(transitionId));
                daveProtocolInit(session.getProtocolVersion());
                return;
            }
            updateActiveUsers(result.getRosterMap());
            prepareRatchets(transitionId, session.getProtocolVersion());
            if (transitionId != INIT_TRANSITION_ID) {
                queueCallback(() -> callbacks.sendTransitionReady(transitionId));
            }
        }
        } finally {
            drainCallbacks();
        }
    }

    /** op 30 */
    void onWelcome(int transitionId, byte[] welcome) {
        try {
        synchronized (lock) {
            if (closed || !sessionInitialized) return;
            RosterMap roster = session.processWelcome(
                    welcome, recognizedUserIdArray());
            if (roster == null) {
                LogStore.add("[dave] welcome処理に失敗。key packageを再送します");
                queueCallback(() -> callbacks.sendInvalidCommitWelcome(transitionId));
                sendKeyPackage();
                return;
            }
            updateActiveUsers(roster);
            prepareRatchets(transitionId, session.getProtocolVersion());
            if (transitionId != INIT_TRANSITION_ID) {
                queueCallback(() -> callbacks.sendTransitionReady(transitionId));
            }
        }
        } finally {
            drainCallbacks();
        }
    }

    private void daveProtocolInit(int protocolVersion) {
        if (isSupportedVersion(protocolVersion)) {
            prepareEpoch(MLS_NEW_GROUP_EPOCH, protocolVersion);
            sendKeyPackage();
        } else {
            enterFailClose();
        }
    }

    private void prepareEpoch(long epoch, int protocolVersion) {
        if (epoch == MLS_NEW_GROUP_EPOCH) {
            session.init(protocolVersion, channelId, selfUserIdString);
            sessionInitialized = true;
            if (lastExternalSender != null) {
                session.setExternalSender(lastExternalSender);
            }
        }
    }

    private void updateActiveUsers(RosterMap roster) {
        for (Map.Entry<Long, byte[]> entry : roster.entrySet()) {
            if (activeE2EEUsers.size() >= MAX_RECOGNIZED_USERS
                    && !activeE2EEUsers.containsKey(entry.getKey())) {
                continue;
            }
            byte[] key = entry.getValue();
            if (key == null || key.length == 0) {
                activeE2EEUsers.remove(entry.getKey());
            } else {
                activeE2EEUsers.put(entry.getKey(), key);
            }
        }
    }

    private void prepareRatchets(int transitionId, int protocolVersion) {
        if (!isSupportedVersion(protocolVersion)) {
            enterFailClose();
            return;
        }
        {
            for (Long userId : recognizedUserIds) {
                if (userId == selfUserId) continue;
                if (activeE2EEUsers.containsKey(userId)) {
                    setupKeyRatchetForUser(Long.toUnsignedString(userId),
                            protocolVersion);
                } else {
                    // E2EE対象でないユーザーの音声は平文で受けない
                    ratchetUsers.remove(userId);
                    Decryptor decryptor = decryptors.get(userId);
                    if (decryptor != null) {
                        decryptor.transitionToPassthroughMode(false);
                    }
                }
            }
        }
        if (transitionId == INIT_TRANSITION_ID) {
            setupKeyRatchetForUser(selfUserIdString, protocolVersion);
        } else {
            if (pendingTransitions.size() >= MAX_PENDING_TRANSITIONS
                    && !pendingTransitions.containsKey(transitionId)) {
                // execute されない transition が溜まり続ける場合は
                // 古いものから捨てる (無制限に増やさない)
                java.util.Iterator<Integer> it =
                        pendingTransitions.keySet().iterator();
                if (it.hasNext()) { it.next(); it.remove(); }
            }
            pendingTransitions.put(transitionId, protocolVersion);
        }
        currentProtocolVersion = protocolVersion;
    }

    private void executeTransition(int transitionId) {
        Integer protocolVersion = pendingTransitions.remove(transitionId);
        if (protocolVersion == null && transitionId != INIT_TRANSITION_ID) {
            return;
        }
        int version = protocolVersion != null
                ? protocolVersion : currentProtocolVersion;
        if (!isSupportedVersion(version)) {
            enterFailClose();
            return;
        }
        setupKeyRatchetForUser(selfUserIdString, version);
    }

    private void setupKeyRatchetForUser(String uid, int protocolVersion) {
        KeyRatchet keyRatchet = protocolVersion == 0
                ? null : session.getKeyRatchet(uid);
        if (selfUserIdString.equals(uid)) {
            if (selfKeyRatchet != null) {
                try { selfKeyRatchet.close(); } catch (Exception ignored) { }
            }
            selfKeyRatchet = keyRatchet;
            if (keyRatchet == null) {
                selfEncryptor.setPassthroughMode(false);
            } else {
                selfEncryptor.setKeyRatchet(keyRatchet);
                selfEncryptor.setPassthroughMode(false);
            }
        } else {
            long userId = Long.parseUnsignedLong(uid);
            Decryptor decryptor = decryptors.get(userId);
            if (decryptor == null) {
                decryptor = factory.createDecryptor();
                decryptors.put(userId, decryptor);
            }
            if (keyRatchet != null) {
                decryptor.transitionToKeyRatchet(keyRatchet);
                decryptor.transitionToPassthroughMode(false);
                ratchetUsers.add(userId);
            } else {
                decryptor.transitionToPassthroughMode(false);
                ratchetUsers.remove(userId);
            }
        }
    }

    private void sendKeyPackage() {
        final byte[] keyPackage = session.getMarshalledKeyPackage();
        if (keyPackage != null && keyPackage.length > 0) {
            queueCallback(() -> callbacks.sendBinary(26, keyPackage));
        }
    }

    private String[] recognizedUserIdArray() {
        String[] userIds = new String[recognizedUserIds.size() + 1];
        int i = 0;
        for (Long uid : recognizedUserIds) {
            userIds[i++] = Long.toUnsignedString(uid);
        }
        userIds[i] = selfUserIdString;
        return userIds;
    }

    @Override
    public void close() {
        synchronized (lock) {
            if (closed) return;
            closed = true;
            try { session.close(); } catch (Exception ignored) { }
            if (selfKeyRatchet != null) {
                try { selfKeyRatchet.close(); } catch (Exception ignored) { }
                selfKeyRatchet = null;
            }
            try { selfEncryptor.close(); } catch (Exception ignored) { }
            for (Decryptor decryptor : decryptors.values()) {
                try { decryptor.close(); } catch (Exception ignored) { }
            }
            decryptors.clear();
            ratchetUsers.clear();
            activeE2EEUsers.clear();
            recognizedUserIds.clear();
        }
    }
}
