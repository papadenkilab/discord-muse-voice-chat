package io.github.papadenkilab.discordmusevoice;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;


/**
 * Discord ボイスチャンネル参加の本体。Python版 relay/voice_bot.py
 * (discord.py + discord-ext-voice-recv + davey) の挙動をネイティブ実装したもの:
 *
 * - Gateway WebSocket (v10): 入退室検知。対象VCに Bot 以外がいる間だけ参加。
 *   ギルドIDは GUILD_CREATE のチャンネル一覧から VC ID で逆引きする
 *   (設定項目は Botトークンと VC ID のみ)。
 * - Voice Gateway WebSocket (v8) + UDP/RTP: 輸送暗号は
 *   aead_xchacha20_poly1305_rtpsize (優先、Python版と同一) /
 *   aead_aes256_gcm_rtpsize。
 * - DAVE E2EE: DaveManager (libdave-jvm / 公式 libdave) 経由。
 * - 受信: DAVE復号 -> Opusデコード (MediaCodec) -> エネルギーVADで区切り
 *   -> 16kHzモノラルopus (失敗時wav) を BridgeStore へ utterance 登録。
 * - 送信: BridgeStore の reply (wav / Ogg Opus) をデコードして再生。
 *   delivery=text の返答は端末内 chibi-tts で合成して再生する
 *   (ワーカー reply_delivery=text 用。音声返答との混在・ID順維持)。
 *   合成/デコードは単一の先読みスレッドで直列に行い、再生と並行する
 *   (HAアドオンの reply_download_loop / reply_play_loop と同じ構成)。
 *   再生中の割り込み発話で停止し、未再生・合成待ちの返答を破棄する。
 * - joined / left イベントを BridgeStore へ登録。
 *
 * Botトークンはこのクラス内と Gateway/Voice Gateway への送信以外に使わない
 * (ログにも出さない)。
 */
final class DiscordVoiceClient {
    interface StatusListener {
        void onStatus(String status);
    }

    /** text返答の端末内合成 (chibi-tts)。実装は RelayService 側。 */
    interface TextSynthesizer {
        /** 先行初期化。失敗しても例外を出さないこと。 */
        void warmUp();
        /**
         * 1文を合成して 48kHzステレオ16bit PCM を返す。
         * cancelled が真になったら速やかに中断すること。
         */
        byte[] synthesizePcm48Stereo(String text,
                java.util.function.BooleanSupplier cancelled) throws Exception;
    }

    /** 先読み済み返答 (合成/デコード済みPCM)。 */
    private static final class PreparedReply {
        final BridgeStore.Item item;
        final byte[] pcm;
        PreparedReply(BridgeStore.Item item, byte[] pcm) {
            this.item = item;
            this.pcm = pcm;
        }
    }

    private static final String GATEWAY_URL =
            "wss://gateway.discord.gg/?v=10&encoding=json";
    private static final int INTENTS_GUILDS = 1;
    private static final int INTENTS_GUILD_VOICE_STATES = 1 << 7;
    private static final byte[] OPUS_SILENCE = {(byte) 0xF8, (byte) 0xFF, (byte) 0xFE};
    private static final int PCM_FRAME_BYTES = OpusCodec.FRAME_PCM_BYTES;

    private final String botToken;
    private final long channelId;
    private final BridgeStore store;
    private final StatusListener statusListener;
    private final TextSynthesizer textSynthesizer;

    private volatile boolean running = false;
    private Thread gatewayThread;
    private Thread pollerThread;
    private Thread prepareThread;
    private Thread playbackThread;
    private Thread utteranceThread;

    // ロック順序 (デッドロック防止のため全経路で統一する):
    //   stateLock > audioLock > (Vad.Segmenter / OpusCodec.Decoder)
    //   stateLock > DaveManager.lock > WsClient送信キュー (非ブロッキング)
    //   audioLock 保持中に stateLock を取らない (発話の登録は
    //   audioLock を離してから行う)。DaveManager のコールバックも
    //   そのロックの外で呼ぶ。
    // Gateway 状態
    private final Object stateLock = new Object();
    private volatile WsClient gatewayWs;
    private volatile long selfUserId = 0;
    private volatile long guildId = 0;
    private String gatewaySessionId = null;
    private String resumeGatewayUrl = null;
    private volatile long gatewaySeq = -1;
    private volatile boolean gatewayReady = false;
    private boolean resumeRequested = false;
    private boolean fatalGatewayError = false;
    private String fatalGatewayDetail = "";
    private long guildSearchStartedAt = 0;
    private long lastGuildNotFoundLogAt = 0;
    private boolean staleSelfVoiceCleaned = false;

    // 対象VCのメンバー (userId -> 情報)。stateLock で守る
    private static final class MemberInfo {
        String name;
        boolean bot;
        /** bot か人間か確定しているか。未確定の音声は処理しない。 */
        boolean known;
    }
    private final Map<Long, MemberInfo> voiceMembers = new HashMap<>();
    private final Map<Long, String> userNames = new HashMap<>();
    private final Set<Long> botUsers = new HashSet<>();
    private final Set<Long> humanUsers = new HashSet<>();

    // 参加手続き
    private boolean joining = false;
    private long joinStartedAt = 0;
    private long nextJoinAllowedAt = 0;
    private int joinFailures = 0;
    private String pendingVoiceSessionId = null;
    private String pendingVoiceToken = null;
    private String pendingVoiceEndpoint = null;
    private VoiceConn voiceConn = null;
    private boolean joinedAnnounced = false;

    // 音声処理
    private final Object audioLock = new Object();
    private final Map<Long, Vad.Segmenter> segmenters = new HashMap<>();
    private final Map<Long, Vad.BargeInDetector> bargeDetectors = new HashMap<>();
    private final Map<Long, OpusCodec.Decoder> decoders = new HashMap<>();
    private final BlockingQueue<Object[]> utteranceQueue =
            new LinkedBlockingQueue<>(32);
    private volatile boolean playing = false;
    private volatile double playbackStartedAt = 0;
    private volatile boolean bargeTriggered = false;
    private volatile boolean stopPlayback = false;
    private boolean loggedEncoderPacketSize = false;
    private boolean loggedDecoderPcmSize = false;

    // 返答
    private final BlockingQueue<BridgeStore.Item> replyQueue =
            new LinkedBlockingQueue<>(32);
    /** 合成/デコード済み返答 (ID順)。先読みしすぎてメモリを圧迫
     *  しないよう小さめにし、満杯時は先読み側が待つ。 */
    private final BlockingQueue<PreparedReply> preparedQueue =
            new LinkedBlockingQueue<>(8);
    /** 先読み合成/デコード中の返答ID (割り込み破棄対象。-1=なし)。 */
    private volatile long preparingReplyId = -1;
    /** 再生中の返答ID (割り込み破棄対象。-1=なし)。 */
    private volatile long playingReplyId = -1;
    private final Set<String> discardedReplyIds =
            new java.util.LinkedHashSet<>();
    private String lastReplyId = null; // null = 参加直後、最新IDだけ拾う
    /** 返答キュー満杯をログ済みの reply id (stateLock で守る)。
     *  ポーリングは50ms周期のため、同じ満杯でログを繰り返さない。 */
    private String replyQueueFullLoggedId = null;
    /** 参加セッション世代 (stateLock で守る)。退出→再参加を跨いで
     *  ポーリング結果が lastReplyId を上書きしないための照合用。 */
    private long voiceGeneration = 0;

    DiscordVoiceClient(String botToken, String channelIdText, BridgeStore store,
                       StatusListener statusListener,
                       TextSynthesizer textSynthesizer) {
        this.botToken = botToken;
        this.channelId = Long.parseUnsignedLong(channelIdText);
        this.store = store;
        this.statusListener = statusListener;
        this.textSynthesizer = textSynthesizer;
    }

    void start() {
        if (running) return;
        running = true;
        setStatus("connecting");
        gatewayThread = daemonThread("discord-gateway", new Runnable() {
            @Override public void run() { gatewayLoop(); }
        });
        pollerThread = daemonThread("voice-poller", new Runnable() {
            @Override public void run() { pollerLoop(); }
        });
        prepareThread = daemonThread("voice-prepare", new Runnable() {
            @Override public void run() { prepareLoop(); }
        });
        playbackThread = daemonThread("voice-playback", new Runnable() {
            @Override public void run() { playbackLoop(); }
        });
        utteranceThread = daemonThread("voice-utterance", new Runnable() {
            @Override public void run() { utteranceLoop(); }
        });
        gatewayThread.start();
        pollerThread.start();
        prepareThread.start();
        playbackThread.start();
        utteranceThread.start();
        // text返答の初回合成を待たせないよう先に温める
        if (textSynthesizer != null) textSynthesizer.warmUp();
    }

    void stop() {
        running = false;
        synchronized (stateLock) {
            leaveVoiceLocked(true);
        }
        WsClient ws = gatewayWs;
        if (ws != null) ws.close(1000, "stopping");
        setStatus("stopped");
    }

    private static Thread daemonThread(String name, Runnable runnable) {
        Thread t = new Thread(runnable, name);
        t.setDaemon(true);
        return t;
    }

    private void setStatus(String status) {
        if (statusListener != null) statusListener.onStatus(status);
    }

    private static double nowSeconds() {
        return System.nanoTime() / 1_000_000_000.0;
    }

    // ================================================================
    // Gateway
    // ================================================================

    private static String gatewayCloseMeaning(int code) {
        switch (code) {
            case 4004: return "認証失敗。Botトークンが違う可能性";
            case 4010: return "不正なshard";
            case 4011: return "shard分割が必要";
            case 4012: return "不正なAPIバージョン";
            case 4013: return "不正なintent";
            case 4014: return "許可されていないintent。Developer Portalで特権intent設定を確認";
            default: return "不明";
        }
    }

    /**
     * resume_gateway_url を検証して接続URL化する。不正なら null
     * (呼び出し側は通常Gatewayへ接続し直す)。
     */
    private static String validatedResumeUrl(String raw) {
        if (raw == null || raw.isEmpty()) return null;
        String candidate = raw.endsWith("/")
                ? raw + "?v=10&encoding=json"
                : raw + "/?v=10&encoding=json";
        try {
            WsClient.validateDiscordWsUrl(candidate);
            return candidate;
        } catch (Exception e) {
            LogStore.add("[discord] resume_gateway_url が不正なため"
                    + "通常Gatewayへ接続します");
            return null;
        }
    }

    private void gatewayLoop() {
        long backoffMs = 1000;
        while (running) {
            final Object closeLatch = new Object();
            final boolean[] closedFlag = {false};
            final int[] closeCode = {1006};
            boolean resume = false;
            synchronized (stateLock) {
                resume = resumeRequested && gatewaySessionId != null;
                resumeRequested = false;
            }
            String url = resume && resumeGatewayUrl != null
                    ? resumeGatewayUrl
                    : GATEWAY_URL;
            GatewayHandler handler = new GatewayHandler(resume, closeLatch,
                    closedFlag, closeCode);
            WsClient ws = new WsClient(handler);
            handler.ws = ws;
            gatewayWs = ws;
            try {
                ws.connect(url, 15_000);
                LogStore.add("[discord] Gateway接続しました"
                        + (resume ? " (resume)" : ""));
                synchronized (closeLatch) {
                    while (!closedFlag[0] && running) {
                        closeLatch.wait(1000);
                    }
                }
            } catch (Exception e) {
                LogStore.add("[discord] Gateway接続失敗: " + e.getMessage());
            } finally {
                if (gatewayReady) backoffMs = 1000;
                gatewayReady = false;
                if (gatewayWs == ws) gatewayWs = null;
                ws.close(1000, "reconnect");
            }
            if (!running) break;
            synchronized (stateLock) {
                if (fatalGatewayError) {
                    LogStore.add("[discord] Gateway致命的エラー: " + fatalGatewayDetail
                            + "。再接続しません。Botトークンと Bot の権限 "
                            + "(GUILD_VOICE_STATES intent) を確認してください");
                    setStatus("error:gateway_fatal:" + fatalGatewayDetail);
                    break;
                }
            }
            LogStore.add("[discord] Gateway切断 (code=" + closeCode[0] + ")。"
                    + (backoffMs / 1000) + "秒後に再接続します");
            setStatus("gateway_disconnected");
            sleepQuietly(backoffMs);
            backoffMs = Math.min(backoffMs * 2, 60_000);
        }
    }

    private final class GatewayHandler implements WsClient.Listener {
        private final boolean resume;
        private final Object closeLatch;
        private final boolean[] closedFlag;
        private final int[] closeCode;
        WsClient ws;
        private Thread heartbeatThread;
        private volatile long heartbeatIntervalMs = 0;
        private volatile long lastHeartbeatSentAt = 0;
        private volatile long lastAckAt = 0;
        private volatile boolean handlerClosed = false;

        GatewayHandler(boolean resume, Object closeLatch,
                       boolean[] closedFlag, int[] closeCode) {
            this.resume = resume;
            this.closeLatch = closeLatch;
            this.closedFlag = closedFlag;
            this.closeCode = closeCode;
        }

        @Override public void onText(String text) {
            try {
                Map<String, Object> msg = Json.obj(Json.parse(text));
                if (msg == null) return;
                int op = Json.integer(msg, "op", -1);
                Object seq = msg.get("seq");
                if (seq instanceof Number) {
                    gatewaySeq = ((Number) seq).longValue();
                }
                Map<String, Object> d = Json.obj(msg, "d");
                switch (op) {
                    case 10: // HELLO
                        // サーバー指定値をそのまま使うと 0/負数で
                        // heartbeat 連打、巨大値で無応答検知不能になる
                        heartbeatIntervalMs = Math.max(1000,
                                Math.min(Json.lng(d, "heartbeat_interval",
                                        41250), 120_000));
                        startHeartbeat();
                        if (resume) {
                            sendGateway(Json.map("op", 6, "d", Json.map(
                                    "token", botToken,
                                    "session_id", gatewaySessionId,
                                    "seq", gatewaySeq >= 0 ? gatewaySeq : null)));
                        } else {
                            sendGateway(Json.map("op", 2, "d", Json.map(
                                    "token", botToken,
                                    "intents", INTENTS_GUILDS
                                            | INTENTS_GUILD_VOICE_STATES,
                                    "properties", Json.map(
                                            "os", "Android",
                                            "browser", "DiscordVoiceRelay",
                                            "device", "DiscordVoiceRelay"),
                                    "large_threshold", 250)));
                        }
                        break;
                    case 11: // HEARTBEAT_ACK
                        lastAckAt = System.currentTimeMillis();
                        break;
                    case 1: // HEARTBEAT 要求
                        sendHeartbeat();
                        break;
                    case 7: // RECONNECT
                        synchronized (stateLock) { resumeRequested = true; }
                        ws.close(4000, "reconnect requested");
                        break;
                    case 9: // INVALID_SESSION
                        boolean resumable = Boolean.TRUE.equals(msg.get("d"));
                        synchronized (stateLock) {
                            if (resumable) {
                                resumeRequested = true;
                            } else {
                                gatewaySessionId = null;
                                gatewaySeq = -1;
                            }
                        }
                        ws.close(4000, "invalid session");
                        break;
                    case 0: // DISPATCH
                        handleDispatch(Json.str(msg, "t"), d);
                        break;
                    default:
                        break;
                }
            } catch (Exception | StackOverflowError e) {
                LogStore.add("[discord] Gatewayメッセージ処理エラー: "
                        + e.getClass().getSimpleName());
            }
        }

        @Override public void onBinary(byte[] data) {
            // Gateway は JSON のみ (圧縮未要求)
        }

        @Override public void onClose(int code, String reason) {
            handlerClosed = true;
            closeCode[0] = code;
            synchronized (stateLock) {
                if (code == 4004 || code == 4010 || code == 4011
                        || code == 4012 || code == 4013 || code == 4014) {
                    // 認証失敗 / 不正な shard・intent 等。再接続しても直らない
                    fatalGatewayError = true;
                    fatalGatewayDetail = "code=" + code
                            + (reason == null || reason.isEmpty() ? "" : " reason=" + reason)
                            + " (" + gatewayCloseMeaning(code) + ")";
                    LogStore.add("[discord] Gateway切断詳細: " + fatalGatewayDetail);
                } else if (code == 4007 || code == 4009) {
                    // 不正な seq / セッションタイムアウト。再 identify
                    gatewaySessionId = null;
                    gatewaySeq = -1;
                } else if (running && gatewaySessionId != null) {
                    resumeRequested = true;
                }
            }
            synchronized (closeLatch) {
                closedFlag[0] = true;
                closeLatch.notifyAll();
            }
        }

        private void startHeartbeat() {
            lastAckAt = System.currentTimeMillis();
            heartbeatThread = daemonThread("gateway-heartbeat", new Runnable() {
                @Override public void run() {
                    // 初回は interval * 乱数だけ待つ (Discord の推奨)
                    sleepQuietly((long) (heartbeatIntervalMs * Math.random()));
                    while (!handlerClosed && running) {
                        long now = System.currentTimeMillis();
                        if (lastHeartbeatSentAt > 0
                                && lastAckAt < lastHeartbeatSentAt
                                && now - lastHeartbeatSentAt > heartbeatIntervalMs) {
                            LogStore.add("[discord] Gateway heartbeat ACK が"
                                    + "返らないため再接続します");
                            synchronized (stateLock) { resumeRequested = true; }
                            ws.close(4000, "heartbeat timeout");
                            return;
                        }
                        sendHeartbeat();
                        sleepQuietly(heartbeatIntervalMs);
                    }
                }
            });
            heartbeatThread.start();
        }

        private void sendHeartbeat() {
            lastHeartbeatSentAt = System.currentTimeMillis();
            sendGateway(Json.map("op", 1, "d",
                    gatewaySeq >= 0 ? gatewaySeq : null));
        }
    }

    private void sendGateway(Map<String, Object> payload) {
        WsClient ws = gatewayWs;
        if (ws == null) return;
        try {
            ws.sendText(Json.stringify(payload));
        } catch (IOException e) {
            LogStore.add("[discord] Gateway送信失敗: " + e.getMessage());
            ws.close(4000, "send failed");
        }
    }

    private void handleDispatch(String type, Map<String, Object> d) {
        if (type == null || d == null) return;
        switch (type) {
            case "READY": {
                Map<String, Object> user = Json.obj(d, "user");
                synchronized (stateLock) {
                    // 新規セッション (resume失敗後の再identify含む)。
                    // 旧guild・旧メンバー・旧ボイス接続を持ち越すと、
                    // 退出済みサーバーの人間がいるものとして参加を
                    // 試み続けるため、全て捨てて再発見から始める。
                    // GUILD_CREATE が続いて届き、メンバーは再構築される。
                    boolean wasJoined = joinedAnnounced;
                    teardownVoiceLocked();
                    if (wasJoined) postEvent("left", null);
                    guildId = 0;
                    voiceMembers.clear();
                    userNames.clear();
                    botUsers.clear();
                    humanUsers.clear();
                    pendingVoiceSessionId = null;
                    pendingVoiceToken = null;
                    pendingVoiceEndpoint = null;
                    staleSelfVoiceCleaned = false;
                    selfUserId = parseId(Json.str(user, "id"));
                    gatewaySessionId = Json.str(d, "session_id");
                    // resume先はサーバー応答由来。wss + Discordホスト
                    // 以外は採用せず、通常Gatewayへフォールバックする
                    // (Botトークンを第三者へ送らないため)。
                    resumeGatewayUrl = validatedResumeUrl(
                            Json.str(d, "resume_gateway_url"));
                    guildSearchStartedAt = System.currentTimeMillis();
                }
                gatewayReady = true;
                LogStore.add("[discord] ログインしました");
                setStatus("searching_channel");
                break;
            }
            case "RESUMED":
                gatewayReady = true;
                LogStore.add("[discord] Gatewayセッションを再開しました");
                evaluate();
                break;
            case "GUILD_CREATE":
                handleGuildCreate(d);
                break;
            case "GUILD_DELETE": {
                long gid = parseId(Json.str(d, "id"));
                synchronized (stateLock) {
                    if (gid == guildId && !Json.bool(d, "unavailable", false)) {
                        LogStore.add("[discord] Botがサーバーから退出/削除されました");
                        guildId = 0;
                        voiceMembers.clear();
                        leaveVoiceLocked(true);
                    }
                }
                break;
            }
            case "VOICE_STATE_UPDATE":
                handleVoiceStateUpdate(d);
                break;
            case "VOICE_SERVER_UPDATE":
                handleVoiceServerUpdate(d);
                break;
            case "CHANNEL_UPDATE":
                break;
            case "CHANNEL_DELETE": {
                if (parseId(Json.str(d, "id")) == channelId) {
                    LogStore.add("[discord] 対象ボイスチャンネルが削除されました");
                    synchronized (stateLock) {
                        guildId = 0;
                        voiceMembers.clear();
                        leaveVoiceLocked(true);
                    }
                    setStatus("error:channel_deleted");
                }
                break;
            }
            default:
                break;
        }
    }

    private void handleGuildCreate(Map<String, Object> d) {
        long gid = parseId(Json.str(d, "id"));
        List<Object> channels = Json.arr(d, "channels");
        boolean containsTarget = false;
        int foundType = -1;
        if (channels != null) {
            for (Object item : channels) {
                Map<String, Object> ch = Json.obj(item);
                if (ch != null && parseId(Json.str(ch, "id")) == channelId) {
                    containsTarget = true;
                    foundType = Json.integer(ch, "type", -1);
                    break;
                }
            }
        }
        if (!containsTarget) {
            List<Object> states0 = Json.arr(d, "voice_states");
            if (states0 != null) {
                for (Object item : states0) {
                    Map<String, Object> vs = Json.obj(item);
                    if (vs != null
                            && parseId(Json.str(vs, "channel_id")) == channelId) {
                        containsTarget = true;
                        break;
                    }
                }
            }
        }
        synchronized (stateLock) {
            // 対象VCを含まない他サーバーのメンバーは覚えない
            // (別サーバーのニックネームで表示名が汚れるため)
            if (!containsTarget && gid != guildId) return;
            if (containsTarget && gid != guildId) {
                if (guildId != 0) {
                    // 対象VCの所属サーバーが変わった (旧状態は捨てる)
                    boolean wasJoined = joinedAnnounced;
                    teardownVoiceLocked();
                    if (wasJoined) postEvent("left", null);
                    voiceMembers.clear();
                }
                guildId = gid;
                LogStore.add("[discord] 対象VCを見つけました");
                if (foundType != 2 && foundType != 13) {
                    LogStore.add("[discord] 警告: チャンネル種別 type=" + foundType
                            + " はボイスチャンネル (2) / ステージ (13) ではありません");
                }
            }
            if (gid != guildId) return;
            // voice_states から対象VCのメンバーを先に再構築する。
            // members の記憶はその後: 大規模サーバーでメンバー判定
            // キャッシュが上限 (5000) を超えると prune が
            // voiceMembers 以外を捨てるため、先に members を覚えると
            // VCメンバー自身の Bot/人間判定まで消えて未確定になり、
            // 人がいても参加しなくなる。
            voiceMembers.clear();
            boolean selfInTarget = false;
            boolean selfElsewhere = false;
            List<Object> states = Json.arr(d, "voice_states");
            if (states != null) {
                // 1周目: voiceMembers を先に確定させる。rememberMember は
                // キャッシュ上限超過時に prune (voiceMembers 以外を破棄)
                // を走らせるため、確定前に覚えると、まだ voiceMembers に
                // 入っていないVCメンバー自身の判定まで消えてしまう。
                for (Object item : states) {
                    Map<String, Object> vs = Json.obj(item);
                    if (vs == null) continue;
                    long uid = parseId(Json.str(vs, "user_id"));
                    long cid = parseId(Json.str(vs, "channel_id"));
                    if (uid == selfUserId) {
                        if (cid == channelId) selfInTarget = true;
                        else if (cid != 0) selfElsewhere = true;
                    }
                    if (cid == channelId && uid != 0) {
                        voiceMembers.put(uid, memberInfo(uid));
                    }
                }
                // 2周目: メンバー情報を覚える (prune が走っても
                // 確定済み voiceMembers 分は残る)
                for (Object item : states) {
                    Map<String, Object> vs = Json.obj(item);
                    if (vs == null) continue;
                    rememberMember(parseId(Json.str(vs, "user_id")),
                            Json.obj(vs, "member"));
                }
            }
            // members で Bot/人間判定と表示名を補う。rememberMember が
            // 既存 voiceMembers へも反映する。prune が走っても
            // voiceMembers 分は残る。
            List<Object> members = Json.arr(d, "members");
            if (members != null) {
                for (Object item : members) {
                    Map<String, Object> member = Json.obj(item);
                    Map<String, Object> user = Json.obj(member, "user");
                    if (user != null) {
                        rememberMember(parseId(Json.str(user, "id")), member);
                    }
                }
            }
            // 再構築で新たに分かった参加者を DAVE roster へも入れる
            // (VOICE_STATE_UPDATE を経ずに増えた分。削除は退出イベント側)
            if (voiceConn != null) {
                for (Long uid : voiceMembers.keySet()) {
                    addToDaveRosterLocked(uid);
                }
            }
            if (!staleSelfVoiceCleaned && (selfInTarget || selfElsewhere)
                    && voiceConn == null && !joining) {
                // 前回終了時の残留参加を掃除する (人がいれば evaluate が参加し直す)
                staleSelfVoiceCleaned = true;
                if (countHumansLocked() == 0 || selfElsewhere) {
                    LogStore.add("[discord] 前回の残留VC参加を解除します");
                    sendVoiceStateUpdateLocked(null);
                }
            }
        }
        evaluate();
    }

    private void handleVoiceStateUpdate(Map<String, Object> d) {
        long gid = parseId(Json.str(d, "guild_id"));
        long uid = parseId(Json.str(d, "user_id"));
        long cid = parseId(Json.str(d, "channel_id"));
        synchronized (stateLock) {
            if (guildId == 0 && cid == channelId && gid != 0) {
                guildId = gid;
                LogStore.add("[discord] 対象VCのサーバーを特定しました");
            }
            // 他サーバーのメンバーは覚えない (表示名・Bot判定の汚染と
            // キャッシュ圧迫を防ぐ)。判定は対象サーバー確定後に行う。
            if (gid != guildId) return;

            if (uid == selfUserId) {
                rememberMember(uid, Json.obj(d, "member"));
                if (cid == channelId) {
                    pendingVoiceSessionId = Json.str(d, "session_id");
                    maybeStartVoiceConnectionLocked();
                } else {
                    // 自分が退出/移動させられた
                    boolean wasJoined = joinedAnnounced;
                    if (voiceConn != null || joining) {
                        LogStore.add("[discord] BotがVCから退出/移動しました");
                        teardownVoiceLocked();
                        if (wasJoined) postEvent("left", null);
                        // 移動させられた場合は少し待ってから参加判定 (連打防止)
                        nextJoinAllowedAt = System.currentTimeMillis() + 5000;
                    }
                    pendingVoiceSessionId = null;
                }
                return;
            }

            if (cid == channelId && uid != 0) {
                // voiceMembers へ先に入れてから覚える。逆順だと
                // rememberMember 内の prune (上限超過時、voiceMembers
                // 以外を破棄) で、入ったばかりの本人のBot/人間判定が
                // 消えて未確定になり、参加・発話処理が止まる。
                if (!voiceMembers.containsKey(uid)) {
                    voiceMembers.put(uid, memberInfo(uid));
                }
                rememberMember(uid, Json.obj(d, "member"));
                addToDaveRosterLocked(uid);
            } else {
                boolean wasMember = voiceMembers.remove(uid) != null;
                // 退出者は確定後に覚える (上限超過時の prune で
                // 退出者分が捨てられるのはキャッシュ上限の意図どおり)
                rememberMember(uid, Json.obj(d, "member"));
                if (wasMember) {
                    if (voiceConn != null) voiceConn.dave.removeUser(uid);
                    cleanupAudioState(uid);
                }
            }
        }
        evaluate();
    }

    private void handleVoiceServerUpdate(Map<String, Object> d) {
        long gid = parseId(Json.str(d, "guild_id"));
        synchronized (stateLock) {
            if (gid != guildId) return;
            String endpoint = Json.str(d, "endpoint");
            String token = Json.str(d, "token");
            if (endpoint == null || token == null) {
                LogStore.add("[discord] Voice Server Update の endpoint/token "
                        + "が空のため待機します");
                return;
            }
            boolean changed = !endpoint.equals(pendingVoiceEndpoint)
                    || !token.equals(pendingVoiceToken);
            pendingVoiceEndpoint = endpoint;
            pendingVoiceToken = token;
            if (voiceConn != null && changed && !joining) {
                // サーバー移行。既存接続を切って新しい endpoint へ繋ぎ直す
                LogStore.add("[discord] ボイスサーバーが変更されました。再接続します");
                boolean wasJoined = joinedAnnounced;
                teardownVoiceLocked();
                if (wasJoined) postEvent("left", null);
                joining = true;
                joinStartedAt = System.currentTimeMillis();
                // session_id は既存のものを使う。無ければ op4 を送り直す
                if (pendingVoiceSessionId == null) {
                    sendVoiceStateUpdateLocked(channelId);
                }
            }
            maybeStartVoiceConnectionLocked();
        }
    }

    private void rememberMember(long uid, Map<String, Object> member) {
        if (uid == 0 || member == null) return;
        Map<String, Object> user = Json.obj(member, "user");
        if (user == null) return;
        String name = displayName(user, Json.str(member, "nick"));
        if (name != null && !name.isEmpty()) userNames.put(uid, name);
        // Discord の user オブジェクトは人間の場合 bot フィールド自体が
        // 無いことがある。user が取れている時点で、bot=true でなければ
        // 人間と確定する。user が取れない相手は未確定のまま音声を捨てる。
        if (Json.bool(user, "bot", false)) {
            botUsers.add(uid);
            humanUsers.remove(uid);
        } else {
            humanUsers.add(uid);
            botUsers.remove(uid);
        }
        // すでにVCメンバーとして保持している分にも反映する
        // (後からBotと判明した場合の取りこぼし防止)
        MemberInfo existing = voiceMembers.get(uid);
        if (existing != null) {
            existing.name = userNames.get(uid);
            existing.bot = botUsers.contains(uid);
            existing.known = botUsers.contains(uid)
                    || humanUsers.contains(uid);
        }
        pruneMemberCachesLocked();
    }

    /**
     * 対象VCの実際の参加者を DAVE roster (recognized users) へ入れる。
     * stateLock 保持前提。Bot/未確定でも参加者である以上 MLS roster の
     * 一部なので除外しない (除外すると roster 不一致で全員の DAVE が
     * 壊れうる)。音声を処理するかは isKnownHuman で別に判定する。
     * 逆に、対象VC参加者でない相手 (他サーバーのメンバー等) は入れない。
     */
    private void addToDaveRosterLocked(long uid) {
        if (voiceConn == null || uid == 0 || uid == selfUserId) return;
        if (!voiceMembers.containsKey(uid)) return;
        voiceConn.dave.addUser(uid);
    }

    /** 長時間常駐で名前/Bot判定キャッシュが無制限に増えないようにする。
     *  上限超過時は対象VCメンバー分だけ残す。呼び出し側は
     *  voiceMembers を先に確定させること (GUILD_CREATE 参照)。 */
    private void pruneMemberCachesLocked() {
        if (userNames.size() <= 5000 && botUsers.size() <= 5000
                && humanUsers.size() <= 5000) {
            return;
        }
        userNames.keySet().retainAll(voiceMembers.keySet());
        botUsers.retainAll(voiceMembers.keySet());
        humanUsers.retainAll(voiceMembers.keySet());
    }

    private MemberInfo memberInfo(long uid) {
        MemberInfo info = new MemberInfo();
        info.name = userNames.get(uid);
        info.bot = botUsers.contains(uid);
        info.known = botUsers.contains(uid) || humanUsers.contains(uid);
        return info;
    }

    /** 音声を処理してよい相手か (確定した人間だけ。Bot・未確定は除く)。 */
    private boolean isKnownHuman(long uid) {
        synchronized (stateLock) {
            return uid != selfUserId && humanUsers.contains(uid)
                    && !botUsers.contains(uid);
        }
    }

    private void cleanupAudioState(long uid) {
        synchronized (audioLock) {
            segmenters.remove(uid);
            bargeDetectors.remove(uid);
            OpusCodec.Decoder decoder = decoders.remove(uid);
            if (decoder != null) decoder.close();
        }
    }

    private static String displayName(Map<String, Object> user, String nick) {
        if (nick != null && !nick.isEmpty()) return nick;
        if (user == null) return null;
        String global = Json.str(user, "global_name");
        if (global != null && !global.isEmpty()) return global;
        return Json.str(user, "username");
    }

    private static long parseId(String text) {
        if (text == null || text.isEmpty()) return 0;
        try {
            return Long.parseUnsignedLong(text);
        } catch (NumberFormatException e) {
            return 0;
        }
    }

    private int countHumansLocked() {
        int count = 0;
        for (Map.Entry<Long, MemberInfo> e : voiceMembers.entrySet()) {
            if (e.getKey() == selfUserId) continue;
            // Bot/人間が未確定のメンバーは人間として数えない
            // (他Bot単独で参加し続けるのを防ぐ。確定すれば
            //  rememberMember 経由で数え直される)
            if (e.getValue() == null || !e.getValue().known
                    || e.getValue().bot) continue;
            count++;
        }
        return count;
    }

    /** 確定した人間のユーザーID一覧 (joined の user_ids 用)。 */
    private List<String> humanIdsLocked() {
        List<String> ids = new ArrayList<>();
        for (Map.Entry<Long, MemberInfo> e : voiceMembers.entrySet()) {
            if (e.getKey() == selfUserId) continue;
            if (e.getValue() == null || !e.getValue().known
                    || e.getValue().bot) continue;
            ids.add(Long.toUnsignedString(e.getKey()));
            if (ids.size() >= 100) break;
        }
        return ids;
    }

    private List<String> humanNamesLocked() {
        List<String> names = new ArrayList<>();
        for (Map.Entry<Long, MemberInfo> e : voiceMembers.entrySet()) {
            if (e.getKey() == selfUserId) continue;
            if (e.getValue() == null || e.getValue().bot
                    || !e.getValue().known) continue;
            String name = e.getValue() != null ? e.getValue().name : null;
            if (name != null && !name.isEmpty() && !names.contains(name)) {
                names.add(name.length() > 30 ? name.substring(0, 30) : name);
                if (names.size() >= 100) break; // event上限16KBに収める
            }
        }
        return names;
    }

    // ================================================================
    // 入退室判定 (supervise)
    // ================================================================

    private void evaluate() {
        synchronized (stateLock) {
            if (!running || guildId == 0 || selfUserId == 0 || !gatewayReady) {
                return;
            }
            int humans = countHumansLocked();
            if (humans > 0 && voiceConn == null && !joining) {
                if (System.currentTimeMillis() < nextJoinAllowedAt) return;
                joining = true;
                joinStartedAt = System.currentTimeMillis();
                pendingVoiceSessionId = null;
                pendingVoiceToken = null;
                pendingVoiceEndpoint = null;
                LogStore.add("[discord] 対象VCにメンバーを検知。参加します");
                setStatus("joining");
                sendVoiceStateUpdateLocked(channelId);
            } else if (humans == 0 && (voiceConn != null || joining)) {
                LogStore.add("[discord] 全員退出したためVCから退出します");
                leaveVoiceLocked(true);
                setStatus("waiting_for_members");
            } else if (humans == 0 && voiceConn == null) {
                setStatus("waiting_for_members");
            }
        }
    }

    private void sendVoiceStateUpdateLocked(Long targetChannelId) {
        Map<String, Object> d = new HashMap<>();
        d.put("guild_id", Long.toUnsignedString(guildId));
        d.put("channel_id", targetChannelId == null
                ? null : Long.toUnsignedString(targetChannelId));
        d.put("self_mute", false);
        d.put("self_deaf", false);
        sendGateway(Json.map("op", 4, "d", d));
    }

    /** session_id と token/endpoint が揃ったら Voice Gateway へ接続する。 */
    private void maybeStartVoiceConnectionLocked() {
        if (!joining || voiceConn != null) return;
        if (pendingVoiceSessionId == null || pendingVoiceToken == null
                || pendingVoiceEndpoint == null) {
            return;
        }
        VoiceConn conn = new VoiceConn(pendingVoiceEndpoint, pendingVoiceToken,
                pendingVoiceSessionId);
        voiceConn = conn;
        Thread t = daemonThread("voice-connect", new Runnable() {
            @Override public void run() { conn.connect(); }
        });
        t.start();
    }

    /** VCから退出する (op4 channel=null + 接続破棄)。stateLock 保持前提。 */
    private void leaveVoiceLocked(boolean postLeft) {
        boolean wasJoined = joinedAnnounced;
        boolean wasInVoice = voiceConn != null || joining;
        teardownVoiceLocked();
        if (wasInVoice && gatewayReady && guildId != 0) {
            sendVoiceStateUpdateLocked(null);
        }
        pendingVoiceSessionId = null;
        pendingVoiceToken = null;
        pendingVoiceEndpoint = null;
        if (postLeft && wasJoined) postEvent("left", null);
    }

    /** 接続だけ破棄する (op4 は送らない)。stateLock 保持前提。 */
    private void teardownVoiceLocked() {
        VoiceConn conn = voiceConn;
        voiceConn = null;
        joining = false;
        joinedAnnounced = false;
        stopPlayback = true;
        replyQueue.clear();
        preparedQueue.clear();
        // 合成中・再生中の返答も破棄対象にする (退出後に合成が
        // 終わって再参加セッションで再生されるのを防ぐ)
        synchronized (discardedReplyIds) {
            if (preparingReplyId >= 0) {
                discardedReplyIds.add(String.valueOf(preparingReplyId));
            }
            if (playingReplyId >= 0) {
                discardedReplyIds.add(String.valueOf(playingReplyId));
            }
            trimDiscardedLocked();
        }
        lastReplyId = null;
        replyQueueFullLoggedId = null;
        voiceGeneration++; // 進行中の返答ポーリング結果を無効化する
        synchronized (audioLock) {
            segmenters.clear();
            bargeDetectors.clear();
            for (OpusCodec.Decoder decoder : decoders.values()) decoder.close();
            decoders.clear();
        }
        if (conn != null) conn.close();
    }

    private void onVoiceJoined(VoiceConn conn) {
        synchronized (stateLock) {
            if (voiceConn != conn) return;
            joining = false;
            joinedAnnounced = true;
            joinFailures = 0;
            voiceGeneration++;
            lastReplyId = null;
            replyQueueFullLoggedId = null;
            List<String> names = humanNamesLocked();
            List<String> userIds = humanIdsLocked();
            LogStore.add("[discord] 対象VCに参加しました。話しかけてください");
            setStatus("joined");
            // ワーカー側の許可リスト (allowed_user_ids) 判定用に
            // user_ids を必ず送る。名前が取れなくてもIDだけで判定できる。
            Map<String, Object> payload = new HashMap<>();
            payload.put("names", names);
            payload.put("user_ids", userIds);
            postEvent("joined", Json.stringify(payload), userIds);
        }
        // 挨拶 (text返答) がすぐ来るので合成エンジンを温め直す
        // (初期化失敗後の再試行もここで拾う)
        if (textSynthesizer != null) textSynthesizer.warmUp();
    }

    /** Voice 接続が予期せず切れた。stateLock 外から呼ばれる。 */
    private void onVoiceConnectionLost(VoiceConn conn, int closeCode) {
        synchronized (stateLock) {
            if (voiceConn != conn) return;
            boolean wasJoined = joinedAnnounced;
            LogStore.add("[discord] ボイス接続が切断されました (code="
                    + closeCode + ")");
            teardownVoiceLocked();
            if (wasJoined) postEvent("left", null);
            joinFailures++;
            long backoff = Math.min(5000L * joinFailures, 60_000L);
            nextJoinAllowedAt = System.currentTimeMillis() + backoff;
            // サーバー側の参加状態をリセットしてから再参加する
            if (gatewayReady && guildId != 0) {
                sendVoiceStateUpdateLocked(null);
            }
            pendingVoiceSessionId = null;
            pendingVoiceToken = null;
            pendingVoiceEndpoint = null;
            setStatus("voice_disconnected");
        }
    }

    private void postEvent(String type, String payloadJson) {
        postEvent(type, payloadJson, null);
    }

    private void postEvent(String type, String payloadJson,
                           List<String> userIds) {
        try {
            store.addEvent(type, payloadJson, null, userIds);
            LogStore.add("[discord] " + type + " イベントを登録しました");
        } catch (Exception e) {
            LogStore.add("[discord] イベント登録エラー: " + e.getMessage());
        }
    }

    // ================================================================
    // 定期処理: VAD確定 / 返答ポーリング / 参加タイムアウト / 再判定
    // ================================================================

    private void pollerLoop() {
        long lastEvaluateAt = 0;
        while (running) {
            sleepQuietly(50);
            try {
                double now = nowSeconds();
                if (!(playing && !bargeTriggered)) {
                    // audioLock 保持中に stateLock を取らない
                    // (enqueueUtterance -> isKnownHuman が stateLock を
                    // 取るため、確定分を集めてから離して登録する。
                    // 逆順だと退出処理 stateLock->audioLock と
                    // デッドロックする)。
                    List<Object[]> finalized = null;
                    synchronized (audioLock) {
                        for (Map.Entry<Long, Vad.Segmenter> e
                                : segmenters.entrySet()) {
                            byte[] utterance = e.getValue().poll(now);
                            if (utterance != null) {
                                if (finalized == null) {
                                    finalized = new ArrayList<>();
                                }
                                finalized.add(new Object[]{
                                        e.getKey(), utterance});
                            }
                        }
                    }
                    if (finalized != null) {
                        for (Object[] item : finalized) {
                            enqueueUtterance((Long) item[0],
                                    (byte[]) item[1]);
                        }
                    }
                }
                pollReplies();
                long nowMs = System.currentTimeMillis();
                if (nowMs - lastEvaluateAt >= 5000) {
                    lastEvaluateAt = nowMs;
                    VoiceConn conn;
                    synchronized (stateLock) { conn = voiceConn; }
                    if (conn != null) conn.logDiagnostics(nowMs);
                    checkJoinTimeout(nowMs);
                    checkGuildDiscovery(nowMs);
                    evaluate();
                }
            } catch (Exception e) {
                LogStore.add("[discord] 定期処理エラー: " + e);
            }
        }
    }

    private void checkJoinTimeout(long nowMs) {
        synchronized (stateLock) {
            if (joining && nowMs - joinStartedAt > 20_000) {
                LogStore.add("[discord] VC参加がタイムアウトしました。再試行します");
                leaveVoiceLocked(false);
                joinFailures++;
                nextJoinAllowedAt = nowMs
                        + Math.min(5000L * joinFailures, 60_000L);
            }
        }
    }

    private void checkGuildDiscovery(long nowMs) {
        synchronized (stateLock) {
            if (gatewayReady && guildId == 0 && guildSearchStartedAt > 0
                    && nowMs - guildSearchStartedAt > 15_000
                    && nowMs - lastGuildNotFoundLogAt > 60_000) {
                lastGuildNotFoundLogAt = nowMs;
                LogStore.add("[discord] 対象VCが見つかりません。"
                        + "Botがそのサーバーに参加しているか、"
                        + "VC IDが正しいか確認してください");
                setStatus("error:channel_not_found");
            }
        }
    }

    private void pollReplies() {
        long generation;
        String cursor;
        synchronized (stateLock) {
            if (!joinedAnnounced || voiceConn == null) return;
            generation = voiceGeneration;
            cursor = lastReplyId;
        }
        BridgeStore.ListResult result = store.listAfter("replies", cursor);
        synchronized (stateLock) {
            // 一覧取得の間に退出→再参加していたら、この結果は旧
            // セッションのもの。カーソルを上書きすると再参加前の
            // 返答を再生したり新着を飛ばしたりするため捨てる。
            if (generation != voiceGeneration
                    || !joinedAnnounced || voiceConn == null) {
                return;
            }
            if (cursor == null) {
                lastReplyId = result.latestId;
                replyQueueFullLoggedId = null;
                LogStore.add("[discord] 返答待ち開始 (最新reply id="
                        + lastReplyId + ")");
                return;
            }
            // キューへ入った分 (と破棄済み分) までだけカーソルを進める。
            // 満杯で入らなかった分はカーソルを進めずに打ち切り、
            // 次回ポーリングで再取得する (旧版は latestId まで進めて
            // いたため、満杯時の返答が二度と取得できず消失した)。
            String advanced = cursor;
            for (BridgeStore.Item item : result.items) {
                String id = String.valueOf(item.id);
                synchronized (discardedReplyIds) {
                    if (discardedReplyIds.contains(id)) {
                        advanced = id;
                        continue;
                    }
                }
                if (!replyQueue.offer(item)) {
                    lastReplyId = advanced;
                    if (!id.equals(replyQueueFullLoggedId)) {
                        replyQueueFullLoggedId = id;
                        LogStore.add("[discord] 返答キューが満杯のため"
                                + "取得を保留します (空き次第再取得します)");
                    }
                    return;
                }
                if (id.equals(replyQueueFullLoggedId)) {
                    replyQueueFullLoggedId = null;
                }
                advanced = id;
            }
            // カーソルは後戻りさせない (高水位化で通常は起きない)
            try {
                if (Long.parseLong(result.latestId)
                        > Long.parseLong(cursor)) {
                    lastReplyId = result.latestId;
                }
            } catch (NumberFormatException ignored) {
                lastReplyId = result.latestId;
            }
        }
    }

    // ================================================================
    // 発話登録
    // ================================================================

    private void enqueueUtterance(long userId, byte[] pcm48Stereo) {
        if (!isKnownHuman(userId)) return;
        if (!utteranceQueue.offer(new Object[]{userId, pcm48Stereo})) {
            LogStore.add("[discord] 発話キューが満杯のため1件破棄しました");
        }
    }

    private void utteranceLoop() {
        while (running) {
            try {
                Object[] item = utteranceQueue.poll(1, TimeUnit.SECONDS);
                if (item == null) continue;
                long userId = (Long) item[0];
                byte[] pcm = (byte[]) item[1];
                double seconds = (double) pcm.length / Vad.BYTES_PER_SECOND;
                String name;
                synchronized (stateLock) {
                    name = userNames.get(userId);
                }
                if (name == null || name.isEmpty()) {
                    name = "unknown";
                }
                // 発話はopus 24kbpsに圧縮して登録する (wavの約1/10)。
                // 失敗時はwavへフォールバックする。
                byte[] opus = OpusCodec.encodeUtterance16kMono(
                        Vad.pcm48kStereoTo16kMono(pcm));
                byte[] audio = opus != null
                        ? opus : Vad.pcmToWav16kMono(pcm);
                BridgeStore.Item stored = store.addUtterance(
                        audio, name, seconds,
                        Long.toUnsignedString(userId), null, null,
                        opus != null ? "utterance.opus" : "utterance.wav");
                // 名前・ユーザーIDはログに出さない
                LogStore.add("[discord] "
                        + String.format("%.1f", seconds)
                        + "秒の発話を登録しました (id=" + stored.id + ", "
                        + (opus != null ? "opus " : "wav ")
                        + String.format("%.1f", audio.length / 1024.0)
                        + "KB)");
            } catch (InterruptedException e) {
                return;
            } catch (Exception e) {
                LogStore.add("[discord] 発話登録エラー: " + e.getMessage());
            }
        }
    }

    /** 受信PCM (48kHzステレオ) を VAD へ。UDP受信スレッドから呼ばれる。 */
    private void onPcm(long userId, byte[] pcm) {
        if (!isKnownHuman(userId)) return;
        boolean trigger = false;
        byte[] finalized = null;
        double now = nowSeconds();
        synchronized (audioLock) {
            Vad.Segmenter seg = segmenters.get(userId);
            if (seg == null) {
                if (segmenters.size() >= 32) return;
                seg = new Vad.Segmenter();
                segmenters.put(userId, seg);
            }
            if (playing && !bargeTriggered) {
                Vad.BargeInDetector detector = bargeDetectors.get(userId);
                if (detector == null) {
                    detector = new Vad.BargeInDetector();
                    bargeDetectors.put(userId, detector);
                }
                if (detector.feed(pcm, now, playbackStartedAt)) {
                    bargeTriggered = true;
                    trigger = true;
                }
            }
            byte[] utterance = seg.feed(pcm, now);
            if (utterance != null && (!playing || bargeTriggered)) {
                finalized = utterance;
            }
        }
        // 登録は audioLock を離してから (ロック順序統一。冒頭コメント参照)
        if (finalized != null) {
            enqueueUtterance(userId, finalized);
        }
        if (trigger) {
            LogStore.add("[discord] 割り込み発話を検知しました。再生を停止します");
            discardPendingReplies();
            stopPlayback = true;
        }
    }

    /** discardedReplyIds のロック保持前提で上限まで古い順に捨てる。 */
    private void trimDiscardedLocked() {
        while (discardedReplyIds.size() > 200) {
            java.util.Iterator<String> it = discardedReplyIds.iterator();
            it.next();
            it.remove();
        }
    }

    private boolean isDiscarded(long replyId) {
        synchronized (discardedReplyIds) {
            return discardedReplyIds.contains(String.valueOf(replyId));
        }
    }

    private void discardPendingReplies() {
        BridgeStore.Item item;
        int discarded = 0;
        synchronized (stateLock) {
            synchronized (discardedReplyIds) {
                while ((item = replyQueue.poll()) != null) {
                    if (discardedReplyIds.add(String.valueOf(item.id))) {
                        discarded++;
                    }
                }
                // 先読み合成/デコード済みで未再生の分も破棄する
                PreparedReply prepared;
                while ((prepared = preparedQueue.poll()) != null) {
                    if (discardedReplyIds.add(
                            String.valueOf(prepared.item.id))) {
                        discarded++;
                    }
                }
                // 合成中の文も破棄対象にする (合成待ちの打ち切りは
                // prepareLoop 側が isDiscarded を見て行う)。再生中の
                // 文は stopPlayback で止まるが、再取得防止に印も付ける。
                if (preparingReplyId >= 0
                        && discardedReplyIds.add(
                                String.valueOf(preparingReplyId))) {
                    discarded++;
                }
                if (playingReplyId >= 0) {
                    discardedReplyIds.add(String.valueOf(playingReplyId));
                }
                // キュー満杯で未取得のまま保留中の返答も破棄対象にする。
                // ここで印を付けないと、割り込み後にキューが空いた時点で
                // 再取得されて再生されてしまう。割り込み後に届いた返答
                // (この一覧より新しいID) は対象外。
                if (lastReplyId != null) {
                    for (BridgeStore.Item pending
                            : store.listAfter("replies", lastReplyId).items) {
                        if (discardedReplyIds.add(
                                String.valueOf(pending.id))) {
                            discarded++;
                        }
                    }
                }
                trimDiscardedLocked();
            }
            replyQueueFullLoggedId = null;
        }
        if (discarded > 0) {
            LogStore.add("[discord] 割り込みのため未再生の返答 " + discarded
                    + " 件を破棄しました");
        }
    }

    // ================================================================
    // 返答の先読み合成/デコードと再生
    // ================================================================

    /**
     * 返答をID順に合成 (text) / デコード (音声) して preparedQueue へ。
     * 単一スレッドなので合成は直列で、再生中の次文を先読みできる
     * (HAアドオン reply_download_loop と同じ構成)。挨拶・相槌・
     * 再再生も通常の返答として届くため同じ経路で処理される。
     */
    private void prepareLoop() {
        while (running) {
            BridgeStore.Item reply;
            try {
                reply = replyQueue.poll(1, TimeUnit.SECONDS);
            } catch (InterruptedException e) {
                return;
            }
            if (reply == null) continue;
            if (isDiscarded(reply.id)) continue;
            preparingReplyId = reply.id;
            try {
                byte[] pcm;
                if ("text".equals(reply.delivery)) {
                    pcm = synthesizeTextReply(reply);
                    if (pcm == null) continue;
                } else {
                    byte[] data = readReplyFile(reply);
                    if (data == null) {
                        LogStore.add("[discord] 返答音声ファイルが"
                                + "見つかりません (id=" + reply.id + ")");
                        continue;
                    }
                    pcm = decodeReplyToPcm(reply, data);
                }
                if (isDiscarded(reply.id)) continue;
                // preparedQueue 満杯時は空くまで待つ。待つ間に割り込み・
                // 退出で破棄されたら積まずに捨てる (順序は保たれる)。
                PreparedReply prepared = new PreparedReply(reply, pcm);
                while (running && !isDiscarded(reply.id)) {
                    if (preparedQueue.offer(prepared, 200,
                            TimeUnit.MILLISECONDS)) {
                        break;
                    }
                }
            } catch (InterruptedException e) {
                return;
            } catch (Exception e) {
                // 合成失敗 (古いWebView等) はその文だけ読み飛ばす。
                // 順序を止めないため再試行はしない (HA版と同じ)。
                if (!isDiscarded(reply.id)) {
                    LogStore.add("[discord] 返答の"
                            + ("text".equals(reply.delivery)
                                    ? "chibi合成" : "デコード")
                            + "エラー (id=" + reply.id + "): "
                            + e.getMessage());
                }
            } finally {
                preparingReplyId = -1;
            }
        }
    }

    /** text返答を端末内合成する。読み飛ばす場合は null。 */
    private byte[] synthesizeTextReply(BridgeStore.Item reply)
            throws Exception {
        String text = reply.text == null ? "" : reply.text.trim();
        if (text.isEmpty()) return null;
        if (textSynthesizer == null) {
            LogStore.add("[discord] text返答を受信しましたが端末内TTSが"
                    + "未設定です。ワーカー reply_delivery=audio に"
                    + "してください (id=" + reply.id + ")");
            return null;
        }
        final long replyId = reply.id;
        long startedAt = System.nanoTime();
        byte[] pcm = textSynthesizer.synthesizePcm48Stereo(text,
                () -> !running || isDiscarded(replyId));
        double seconds = (System.nanoTime() - startedAt) / 1_000_000_000.0;
        // 返答文はログに出さない (文字数と合成時間のみ)
        LogStore.add("[discord] chibi合成 " + text.length() + "文字 "
                + String.format(java.util.Locale.US, "%.2f", seconds)
                + "秒 (id=" + reply.id + ")");
        return pcm;
    }

    private void playbackLoop() {
        while (running) {
            PreparedReply prepared;
            try {
                prepared = preparedQueue.poll(1, TimeUnit.SECONDS);
            } catch (InterruptedException e) {
                return;
            }
            if (prepared == null) continue;
            BridgeStore.Item reply = prepared.item;
            if (isDiscarded(reply.id)) continue;
            VoiceConn conn;
            synchronized (stateLock) {
                conn = joinedAnnounced ? voiceConn : null;
            }
            if (conn == null) {
                LogStore.add("[discord] VC未接続のため返答再生を省略します");
                continue;
            }
            playingReplyId = reply.id;
            try {
                if (isDiscarded(reply.id)) continue;
                synchronized (stateLock) {
                    // 取得後に退出していたら再生しない
                    if (!joinedAnnounced || voiceConn != conn) continue;
                }
                // 返答文はログに出さない
                LogStore.add("[discord] 返答を再生します (id=" + reply.id + ")");
                playPcm(conn, prepared.pcm, reply.id);
            } catch (Exception e) {
                LogStore.add("[discord] 返答再生エラー: " + e.getMessage());
            } finally {
                playingReplyId = -1;
            }
        }
    }

    private byte[] readReplyFile(BridgeStore.Item reply) throws IOException {
        Object[] info = store.fileInfo("replies", String.valueOf(reply.id));
        if (info == null) return null;
        File file = (File) info[0];
        byte[] data = new byte[(int) file.length()];
        try (FileInputStream fis = new FileInputStream(file)) {
            int off = 0;
            while (off < data.length) {
                int n = fis.read(data, off, data.length - off);
                if (n < 0) break;
                off += n;
            }
        }
        return data;
    }

    private byte[] decodeReplyToPcm(BridgeStore.Item reply, byte[] data)
            throws Exception {
        String filename = reply.filename == null
                ? "" : reply.filename.toLowerCase(java.util.Locale.US);
        if (ReplyAudio.isOgg(data) || filename.endsWith(".opus")
                || filename.endsWith(".ogg")) {
            List<byte[]> packets = ReplyAudio.oggOpusPackets(data);
            OpusCodec.Decoder decoder = new OpusCodec.Decoder();
            try {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                for (byte[] packet : packets) {
                    byte[] pcm = decoder.decode(packet);
                    if (pcm != null) {
                        // 小さいパケット大量でPCMが際限なく膨らまないよう
                        // wav側と同じ上限 (約341秒分) で止める
                        if (out.size() + pcm.length
                                > ReplyAudio.MAX_OUTPUT_FRAMES * 4L) {
                            throw new ReplyAudio.DecodeException(
                                    "返答音声が長すぎます");
                        }
                        out.write(pcm, 0, pcm.length);
                    }
                }
                if (out.size() == 0) {
                    throw new ReplyAudio.DecodeException(
                            "opus デコード結果が空です");
                }
                return out.toByteArray();
            } finally {
                decoder.close();
            }
        }
        if (ReplyAudio.isWav(data) || filename.endsWith(".wav")) {
            return ReplyAudio.wavToPcm48Stereo(data);
        }
        throw new ReplyAudio.DecodeException(
                "wav / Ogg Opus 以外の形式は再生できません (filename="
                        + reply.filename + ")");
    }

    private void playPcm(VoiceConn conn, byte[] pcm, long replyId)
            throws IOException {
        OpusCodec.Encoder encoder = new OpusCodec.Encoder();
        playing = true;
        playbackStartedAt = nowSeconds();
        bargeTriggered = false;
        stopPlayback = false;
        synchronized (audioLock) {
            for (Vad.BargeInDetector detector : bargeDetectors.values()) {
                detector.reset();
            }
        }
        boolean barged = false;
        try {
            conn.sendSpeaking(1);
            int frames = (pcm.length + PCM_FRAME_BYTES - 1) / PCM_FRAME_BYTES;
            // エンコーダのバッファを押し出すため末尾に無音フレームを足す
            int totalFrames = frames + 5;
            long nextFrameAt = System.nanoTime();
            byte[] frame = new byte[PCM_FRAME_BYTES];
            for (int i = 0; i < totalFrames; i++) {
                if (stopPlayback || !running || conn.isClosed()
                        || isDiscarded(replyId)) {
                    barged = bargeTriggered;
                    break;
                }
                Arrays.fill(frame, (byte) 0);
                int offset = i * PCM_FRAME_BYTES;
                if (offset < pcm.length) {
                    System.arraycopy(pcm, offset, frame, 0,
                            Math.min(PCM_FRAME_BYTES, pcm.length - offset));
                }
                List<byte[]> packets = encoder.encode(frame);
                if (packets == null) {
                    throw new IOException("Opusエンコーダが失敗しました");
                }
                for (byte[] packet : packets) {
                    if (!loggedEncoderPacketSize) {
                        loggedEncoderPacketSize = true;
                        LogStore.add("[voice] Opusエンコーダ出力 "
                                + packet.length + "バイト/パケット (20ms想定)");
                    }
                    conn.sendOpus(packet);
                }
                nextFrameAt += 20_000_000L;
                long sleepNs = nextFrameAt - System.nanoTime();
                if (sleepNs > 0) {
                    Thread.sleep(sleepNs / 1_000_000, (int) (sleepNs % 1_000_000));
                } else if (sleepNs < -100_000_000L) {
                    nextFrameAt = System.nanoTime();
                }
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            barged = barged || bargeTriggered;
            playing = false;
            bargeTriggered = false;
            stopPlayback = false;
            synchronized (audioLock) {
                for (Vad.BargeInDetector detector : bargeDetectors.values()) {
                    detector.reset();
                }
                if (!barged) {
                    for (Vad.Segmenter seg : segmenters.values()) seg.reset();
                }
            }
            try { conn.sendSpeaking(0); } catch (Exception ignored) { }
            encoder.close();
        }
    }

    private static void sleepQuietly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    // ================================================================
    // Voice Gateway + UDP 接続 (1回の参加分)
    // ================================================================

    private final class VoiceConn implements WsClient.Listener {
        private final String endpoint;
        private final String voiceToken;
        private final String voiceSessionId;
        final DaveManager dave;

        private volatile WsClient ws;
        private volatile DatagramSocket udp;
        private volatile InetSocketAddress udpServer;
        private volatile boolean closed = false;
        private volatile boolean ready = false;
        private volatile int ssrc = 0;
        private volatile byte[] secretKey = null;
        private volatile String mode = null;
        private volatile long seqAck = -1;
        private volatile long heartbeatIntervalMs = 5000;
        private volatile long lastHeartbeatSentAt = 0;
        private volatile long lastHeartbeatAckAt = 0;
        private volatile WsClient heartbeatWs = null;
        private int resumeAttempts = 0;
        private boolean resuming = false;

        private final Map<Integer, Long> ssrcToUser = new HashMap<>();
        private final RtpReplay replay = new RtpReplay();
        private final Object sendLock = new Object();
        private int rtpSequence = 0;
        private int rtpTimestamp = 0;
        private int nonceCounter = 0;
        private long udpKeepAliveCounter = 0;
        private int daveDecryptFailures = 0;
        private int transportDecryptFailures = 0;
        // 受信診断カウンタ (5秒ごとに要約ログ。発話が登録されない原因切り分け用)
        private long diagUdp = 0;
        private long diagRtcpOrOther = 0;
        private long diagShortOrNoKey = 0;
        private long diagAudio = 0;
        private long diagTransportOk = 0;
        private long diagUnknownSsrc = 0;
        private long diagSelf = 0;
        private long diagForeignSource = 0;
        private long diagReplay = 0;
        private long diagBotOrUnknown = 0;
        private long diagDaveOk = 0;
        private long diagDaveSilence = 0;
        private long diagOpusOk = 0;
        private long diagOpusEmpty = 0;
        private long diagOpusFail = 0;
        private long diagPcmBytes = 0;
        private double diagMaxRms = 0.0;
        private long diagLastLogAt = 0;
        private long diagLastLoggedUdp = -1;
        private final java.util.Set<Integer> diagUnknownSsrcs =
                new java.util.HashSet<>();
        private boolean diagLoggedFirstAudio = false;
        // 受信パケットのペイロードタイプ分布 (PT 0..127)。
        // RTCP は第2バイト全体がパケットタイプ (200..204) なので、
        // マーカービットを除いた PT (72..76) として数える。
        private final long[] diagPtCounts = new long[128];

        VoiceConn(String endpoint, String voiceToken, String voiceSessionId) {
            this.endpoint = endpoint;
            this.voiceToken = voiceToken;
            this.voiceSessionId = voiceSessionId;
            this.dave = new DaveManager(selfUserId, channelId,
                    new DaveManager.Callbacks() {
                        @Override public void sendBinary(int opcode, byte[] payload) {
                            byte[] frame = new byte[1 + payload.length];
                            frame[0] = (byte) opcode;
                            System.arraycopy(payload, 0, frame, 1, payload.length);
                            sendWsBinary(frame);
                        }

                        @Override public void sendTransitionReady(int transitionId) {
                            sendWsJson(Json.map("op", 23, "d",
                                    Json.map("transition_id", transitionId)));
                        }

                        @Override public void sendInvalidCommitWelcome(int transitionId) {
                            sendWsJson(Json.map("op", 31, "d",
                                    Json.map("transition_id", transitionId)));
                        }
                    });
            synchronized (stateLock) {
                // DAVE roster は対象VCの実際の参加者全員
                // (Bot/未確定含む。音声処理の可否は別判定)
                for (Long uid : voiceMembers.keySet()) {
                    if (uid != selfUserId) {
                        dave.addUser(uid);
                    }
                }
            }
        }

        boolean isClosed() {
            return closed;
        }

        void connect() {
            try {
                openWebSocket(false);
            } catch (Exception e) {
                LogStore.add("[voice] Voice Gateway接続失敗: " + e.getMessage());
                onVoiceConnectionLost(this, 1006);
            }
        }

        private void openWebSocket(boolean resume) throws IOException {
            // endpoint はサーバー応答由来 (通常 "host:port" 形式)。
            // スキーム付きでも wss 以外は受けず、最終URLは WsClient が
            // Discordホストかどうかまで検証する (平文・第三者接続防止)。
            String host = endpoint == null ? "" : endpoint.trim();
            if (host.startsWith("wss://")) {
                host = host.substring(6);
            } else if (host.contains("://")) {
                throw new IOException("voice endpoint scheme must be wss");
            }
            int question = host.indexOf('?');
            if (question >= 0) host = host.substring(0, question);
            // endpoint は "host:port/<channel_id>" 形式。パスを落とすと
            // Voice Gateway が 404 を返すため、そのまま保持する
            // (discord.py も wss://{endpoint}/?v=8 と組み立てる)。
            while (host.endsWith("/")) {
                host = host.substring(0, host.length() - 1);
            }
            String url = "wss://" + host + "/?v=8";
            WsClient.validateDiscordWsUrl(url);
            WsClient client = new WsClient(this);
            WsClient old = ws;
            ws = client;
            if (old != null && old != client) {
                old.close(1000, "replaced");
            }
            resuming = resume;
            client.connect(url, 15_000);
            if (resume) {
                sendWsJson(Json.map("op", 7, "d", Json.map(
                        "server_id", Long.toUnsignedString(guildId),
                        "session_id", voiceSessionId,
                        "token", voiceToken,
                        "seq_ack", seqAck)));
                LogStore.add("[voice] Voice Gatewayへ resume を送信しました");
            } else {
                sendWsJson(Json.map("op", 0, "d", Json.map(
                        "server_id", Long.toUnsignedString(guildId),
                        "user_id", Long.toUnsignedString(selfUserId),
                        "session_id", voiceSessionId,
                        "token", voiceToken,
                        "max_dave_protocol_version", dave.maxProtocolVersion())));
            }
        }

        void close() {
            WsClient client;
            DatagramSocket socket;
            synchronized (this) {
                if (closed) return;
                closed = true;
                ready = false;
                client = ws;
                ws = null;
                socket = udp;
                udp = null;
            }
            if (client != null) client.close(1000, "leaving");
            if (socket != null) socket.close();
            byte[] key = secretKey;
            secretKey = null;
            if (key != null) Arrays.fill(key, (byte) 0);
            dave.close();
        }

        private void sendWsJson(Map<String, Object> payload) {
            WsClient client = ws;
            if (client == null || closed) return;
            try {
                client.sendText(Json.stringify(payload));
            } catch (IOException e) {
                LogStore.add("[voice] Voice Gateway送信失敗: " + e.getMessage());
                client.close(4000, "send failed");
            }
        }

        private void sendWsBinary(byte[] frame) {
            WsClient client = ws;
            if (client == null || closed) return;
            try {
                client.sendBinary(frame);
            } catch (IOException e) {
                LogStore.add("[voice] Voice Gateway送信失敗: " + e.getMessage());
                client.close(4000, "send failed");
            }
        }

        void sendSpeaking(int speaking) {
            sendWsJson(Json.map("op", 5, "d", Json.map(
                    "speaking", speaking, "delay", 0, "ssrc", ssrc)));
        }

        @Override public void onText(String text) {
            try {
                Map<String, Object> msg = Json.obj(Json.parse(text));
                if (msg == null) return;
                int op = Json.integer(msg, "op", -1);
                Object seq = msg.get("seq");
                if (seq instanceof Number) seqAck = ((Number) seq).longValue();
                Map<String, Object> d = Json.obj(msg, "d");
                switch (op) {
                    case 8: // HELLO
                        heartbeatIntervalMs = Math.max(1000,
                                Math.min(Json.lng(d, "heartbeat_interval", 5000),
                                        10_000));
                        startHeartbeat();
                        break;
                    case 2: // READY
                        handleReady(d);
                        break;
                    case 4: // SESSION_DESCRIPTION
                        handleSessionDescription(d);
                        break;
                    case 6: // HEARTBEAT_ACK
                        lastHeartbeatAckAt = System.currentTimeMillis();
                        break;
                    case 9: // RESUMED
                        ready = true;
                        resumeAttempts = 0;
                        LogStore.add("[voice] Voice Gatewayセッションを再開しました");
                        sendSpeaking(0);
                        break;
                    case 5: { // SPEAKING
                        long uid = parseId(Json.str(d, "user_id"));
                        int userSsrc = Json.integer(d, "ssrc", 0);
                        // ユーザーID・SSRCはログに出さない。
                        // BotのSSRCも対応付けだけはする (音声を特定して
                        // 捨てるため。未対応だと唯一の人間に誤対応する)。
                        if (uid != 0 && userSsrc != 0) {
                            synchronized (ssrcToUser) {
                                if (!ssrcToUser.containsKey(userSsrc)
                                        && ssrcToUser.size() >= 256) {
                                    // 対応表を無制限に増やさない
                                } else {
                                Long prev = ssrcToUser.put(userSsrc, uid);
                                if (prev != null && prev != uid) {
                                    LogStore.add("[voice] SSRCの対応を変更しました");
                                    replay.forget(userSsrc);
                                }
                                }
                            }
                            // Voice Gateway セッション上の実際の
                            // 参加者なので DAVE roster へ入れる
                            // (Bot/未確定でも。音声処理は別判定)
                            if (uid != selfUserId) {
                                dave.addUser(uid);
                            }
                        }
                        break;
                    }
                    case 11: { // CLIENTS_CONNECT
                        List<Object> userIds = Json.arr(d, "user_ids");
                        LogStore.add("[voice] CLIENTS_CONNECT count="
                                + (userIds == null ? 0 : userIds.size()));
                        if (userIds != null) {
                            int seen = 0;
                            for (Object item : userIds) {
                                if (++seen > 512) break;
                                long uid = parseId(String.valueOf(item));
                                if (uid != 0 && uid != selfUserId) {
                                    dave.addUser(uid);
                                }
                            }
                        }
                        break;
                    }
                    case 13: { // CLIENT_DISCONNECT
                        long uid = parseId(Json.str(d, "user_id"));
                        synchronized (ssrcToUser) {
                            java.util.Iterator<Map.Entry<Integer, Long>> it =
                                    ssrcToUser.entrySet().iterator();
                            while (it.hasNext()) {
                                Map.Entry<Integer, Long> e = it.next();
                                if (e.getValue() == uid) {
                                    replay.forget(e.getKey());
                                    it.remove();
                                }
                            }
                        }
                        dave.removeUser(uid);
                        cleanupAudioState(uid);
                        break;
                    }
                    case 21:
                        dave.onPrepareTransition(
                                Json.integer(d, "transition_id", 0),
                                Json.integer(d, "protocol_version", 0));
                        break;
                    case 22:
                        dave.onExecuteTransition(
                                Json.integer(d, "transition_id", 0));
                        break;
                    case 24:
                        dave.onPrepareEpoch(
                                Json.lng(d, "epoch", 0),
                                Json.integer(d, "protocol_version", 0));
                        break;
                    default:
                        break;
                }
            } catch (Exception | StackOverflowError e) {
                LogStore.add("[voice] Voice Gatewayメッセージ処理エラー: "
                        + e.getClass().getSimpleName());
            }
        }

        @Override public void onBinary(byte[] data) {
            try {
                if (data.length < 3) return;
                seqAck = ((data[0] & 0xFF) << 8) | (data[1] & 0xFF);
                int op = data[2] & 0xFF;
                switch (op) {
                    case 25: // MLS_EXTERNAL_SENDER
                        dave.onExternalSender(
                                Arrays.copyOfRange(data, 3, data.length));
                        break;
                    case 27: // MLS_PROPOSALS (先頭バイトは種別、libdaveが解釈)
                        dave.onProposals(
                                Arrays.copyOfRange(data, 3, data.length));
                        break;
                    case 29: { // MLS_ANNOUNCE_COMMIT_TRANSITION
                        if (data.length < 5) return;
                        int transitionId = ((data[3] & 0xFF) << 8)
                                | (data[4] & 0xFF);
                        dave.onAnnounceCommit(transitionId,
                                Arrays.copyOfRange(data, 5, data.length));
                        break;
                    }
                    case 30: { // MLS_WELCOME
                        if (data.length < 5) return;
                        int transitionId = ((data[3] & 0xFF) << 8)
                                | (data[4] & 0xFF);
                        dave.onWelcome(transitionId,
                                Arrays.copyOfRange(data, 5, data.length));
                        break;
                    }
                    default:
                        break;
                }
            } catch (Exception | StackOverflowError e) {
                LogStore.add("[voice] DAVEメッセージ処理エラー: "
                        + e.getClass().getSimpleName());
            }
        }

        @Override public void onClose(int code, String reason) {
            if (closed) return;
            boolean canResume = ready && resumeAttempts < 2
                    && code != 4004 && code != 4011 && code != 4012
                    && code != 4014 && code != 4017 && running;
            if (canResume) {
                resumeAttempts++;
                LogStore.add("[voice] Voice Gateway切断 (code=" + code
                        + ")。resumeを試みます (" + resumeAttempts + "回目)");
                Thread t = daemonThread("voice-resume", new Runnable() {
                    @Override public void run() {
                        sleepQuietly(1000);
                        if (closed) return;
                        try {
                            openWebSocket(true);
                        } catch (Exception e) {
                            LogStore.add("[voice] resume接続失敗: "
                                    + e.getMessage());
                            if (!closed) onVoiceConnectionLost(VoiceConn.this, code);
                        }
                    }
                });
                t.start();
            } else {
                onVoiceConnectionLost(this, code);
            }
        }

        private void startHeartbeat() {
            final WsClient targetWs = ws;
            if (targetWs == null || heartbeatWs == targetWs) {
                return; // 同じ接続で二重にheartbeatスレッドを作らない
            }
            heartbeatWs = targetWs;
            lastHeartbeatAckAt = System.currentTimeMillis();
            lastHeartbeatSentAt = 0;
            Thread t = daemonThread("voice-heartbeat", new Runnable() {
                @Override public void run() {
                    while (!closed && running && ws == targetWs) {
                        sleepQuietly(heartbeatIntervalMs);
                        if (closed || ws != targetWs) return;
                        long now = System.currentTimeMillis();
                        if (lastHeartbeatSentAt > 0
                                && lastHeartbeatAckAt < lastHeartbeatSentAt
                                && now - lastHeartbeatSentAt
                                        > heartbeatIntervalMs) {
                            // ACKが返らない接続は死んでいる。閉じれば
                            // onClose の resume 経路で繋ぎ直す。
                            LogStore.add("[voice] Voice Gateway heartbeat "
                                    + "ACKが返らないため再接続します");
                            targetWs.close(4000, "heartbeat timeout");
                            return;
                        }
                        lastHeartbeatSentAt = now;
                        sendWsJson(Json.map("op", 3, "d", Json.map(
                                "t", now,
                                "seq_ack", seqAck)));
                        sendUdpKeepAlive();
                    }
                }
            });
            t.start();
        }

        private void sendUdpKeepAlive() {
            DatagramSocket socket = udp;
            InetSocketAddress server = udpServer;
            if (socket == null || server == null || !ready) return;
            try {
                byte[] packet = new byte[8];
                long counter = udpKeepAliveCounter++;
                for (int i = 7; i >= 0; i--) {
                    packet[i] = (byte) counter;
                    counter >>= 8;
                }
                socket.send(new DatagramPacket(packet, packet.length, server));
            } catch (Exception ignored) {
            }
        }

        private void handleReady(Map<String, Object> d) throws Exception {
            if (udp != null) {
                // READY再受信でソケット/受信スレッドを増やさない
                LogStore.add("[voice] READYを再受信しましたが無視します");
                return;
            }
            ssrc = Json.integer(d, "ssrc", 0);
            String ip = Json.str(d, "ip");
            int port = Json.integer(d, "port", 0);
            if (ssrc == 0 || ip == null || ip.isEmpty()
                    || port < 1 || port > 65535) {
                LogStore.add("[voice] READYのssrc/ip/portが不正です");
                onVoiceConnectionLost(this, 4012);
                return;
            }
            List<Object> modes = Json.arr(d, "modes");
            String chosen = null;
            if (modes != null) {
                for (Object item : modes) {
                    if ("aead_xchacha20_poly1305_rtpsize".equals(item)) {
                        chosen = (String) item;
                        break;
                    }
                }
                if (chosen == null) {
                    for (Object item : modes) {
                        if ("aead_aes256_gcm_rtpsize".equals(item)) {
                            chosen = (String) item;
                            break;
                        }
                    }
                }
            }
            if (chosen == null) {
                LogStore.add("[voice] 対応する輸送暗号モードがありません");
                onVoiceConnectionLost(this, 4012);
                return;
            }
            if (!VoiceIp.isPublicIpLiteral(ip)) {
                // ホスト名・私的IPを受けると任意宛先 (loopback / LAN
                // 内の機器等) へUDPを送る経路になる。正規の Discord
                // ボイスサーバーは公開IP前提のため、それ以外は拒否する。
                LogStore.add("[voice] READYのipが公開IPリテラルでは"
                        + "ないため切断します");
                onVoiceConnectionLost(this, 4012);
                return;
            }
            mode = chosen;
            udpServer = new InetSocketAddress(
                    InetAddress.getByName(ip), port);
            DatagramSocket socket = new DatagramSocket();
            socket.setReceiveBufferSize(256 * 1024);
            udp = socket;

            // IP discovery (74バイト)
            String externalIp = null;
            int externalPort = 0;
            for (int attempt = 0; attempt < 5 && externalIp == null; attempt++) {
                byte[] request = new byte[74];
                request[0] = 0; request[1] = 1;   // type = send
                request[2] = 0; request[3] = 70;  // length
                putBe32(request, 4, ssrc);
                socket.send(new DatagramPacket(request, request.length, udpServer));
                socket.setSoTimeout(1000);
                try {
                    DatagramPacket response =
                            new DatagramPacket(new byte[74], 74);
                    socket.receive(response);
                    byte[] data = response.getData();
                    // 送信元・種別・SSRCを検証する (偽応答対策)
                    boolean fromServer = udpServer.getAddress() != null
                            && udpServer.getAddress().equals(
                                    response.getAddress())
                            && udpServer.getPort() == response.getPort();
                    if (fromServer && response.getLength() == 74
                            && data[0] == 0 && data[1] == 2
                            && be32(data, 4) == ssrc) {
                        int end = 8;
                        while (end < 72 && data[end] != 0) end++;
                        String candidate = new String(data, 8, end - 8,
                                StandardCharsets.US_ASCII);
                        int candidatePort = ((data[72] & 0xFF) << 8)
                                | (data[73] & 0xFF);
                        if (isIpLiteral(candidate) && candidatePort != 0) {
                            externalIp = candidate;
                            externalPort = candidatePort;
                        }
                    }
                } catch (IOException ignored) {
                    // 再試行
                }
            }
            if (externalIp == null) {
                LogStore.add("[voice] UDP IP discovery に失敗しました");
                socket.close();
                if (udp == socket) udp = null;
                onVoiceConnectionLost(this, 1006);
                return;
            }
            socket.setSoTimeout(0);
            dave.assignSsrcToCodec(ssrc);
            // IPアドレスはログに出さない
            LogStore.add("[voice] UDP接続先を確定しました / 暗号 " + mode);
            sendWsJson(Json.map("op", 1, "d", Json.map(
                    "protocol", "udp",
                    "data", Json.map(
                            "address", externalIp,
                            "port", externalPort,
                            "mode", mode))));
            startUdpReceiver();
        }

        private void handleSessionDescription(Map<String, Object> d) {
            String describedMode = Json.str(d, "mode");
            if (describedMode == null
                    || !TransportCrypto.isSupportedMode(describedMode)
                    || !describedMode.equals(mode)) {
                LogStore.add("[voice] Session Descriptionのmodeが"
                        + "未対応/不一致のため切断します");
                onVoiceConnectionLost(this, 4012);
                return;
            }
            List<Object> key = Json.arr(d, "secret_key");
            if (key == null || key.size() != TransportCrypto.KEY_BYTES) {
                LogStore.add("[voice] secret_keyの長さが不正のため切断します ("
                        + TransportCrypto.KEY_BYTES + "バイト必須)");
                onVoiceConnectionLost(this, 4012);
                return;
            }
            byte[] secret = new byte[key.size()];
            for (int i = 0; i < key.size(); i++) {
                Object v = key.get(i);
                if (!(v instanceof Number)) {
                    LogStore.add("[voice] secret_keyが数値配列でないため切断します");
                    onVoiceConnectionLost(this, 4012);
                    return;
                }
                int b = ((Number) v).intValue();
                if (b < 0 || b > 255
                        || ((Number) v).doubleValue() != b) {
                    LogStore.add("[voice] secret_keyの値が範囲外のため切断します");
                    onVoiceConnectionLost(this, 4012);
                    return;
                }
                secret[i] = (byte) b;
            }
            secretKey = secret;
            int daveVersion = Json.integer(d, "dave_protocol_version", 0);
            if (daveVersion <= 0
                    || daveVersion > dave.maxProtocolVersion()) {
                // DAVE無効 (E2EEなし) では平文で送受信せず切断する
                LogStore.add("[voice] DAVEが無効/未対応 (version="
                        + daveVersion + ") のため切断します (fail-close)");
                setStatus("error:dave_unavailable");
                dave.onSelectProtocolAck(daveVersion);
                onVoiceConnectionLost(this, 4012);
                return;
            }
            // SSRC を Discord に知らせるため speaking=0 を送る (必須)
            sendSpeaking(0);
            dave.onSelectProtocolAck(daveVersion);
            ready = true;
            resumeAttempts = 0;
            onVoiceJoined(this);
        }

        private void startUdpReceiver() {
            final DatagramSocket socket = udp;
            if (socket == null) return;
            Thread t = daemonThread("voice-udp-recv", new Runnable() {
                @Override public void run() {
                    byte[] buffer = new byte[8192];
                    while (!closed && running && udp == socket) {
                        DatagramPacket packet =
                                new DatagramPacket(buffer, buffer.length);
                        try {
                            socket.receive(packet);
                        } catch (IOException e) {
                            if (!closed && udp == socket) {
                                LogStore.add("[voice] UDP受信エラー: "
                                        + e.getMessage());
                            }
                            return;
                        }
                        try {
                            handleUdpPacket(packet.getAddress(),
                                    packet.getPort(),
                                    buffer, packet.getLength());
                        } catch (Exception e) {
                            // 1パケットの失敗で受信を止めない
                        }
                    }
                }
            });
            t.start();
        }

        /** 受信段階別カウンタの要約 (5秒ごと、変化があった時だけ)。 */
        void logDiagnostics(long nowMs) {
            if (nowMs - diagLastLogAt < 5000) return;
            if (diagUdp == 0 && !ready) return;
            // 無通信の間、同じ要約を5秒ごとに出し続けて
            // ログ (直近500行) を埋めない
            if (diagUdp == diagLastLoggedUdp) return;
            diagLastLoggedUdp = diagUdp;
            diagLastLogAt = nowMs;
            StringBuilder vadInfo = new StringBuilder();
            synchronized (audioLock) {
                int vadIndex = 0;
                for (Map.Entry<Long, Vad.Segmenter> e : segmenters.entrySet()) {
                    Vad.Segmenter seg = e.getValue();
                    vadInfo.append(" [speaker").append(vadIndex++)
                            .append(" frames=").append(seg.totalFrames)
                            .append(" voicedFrames=").append(seg.voicedFrames)
                            .append(" maxRms=").append(Math.round(seg.maxRms))
                            .append(" lastRms=").append(Math.round(seg.lastRms))
                            .append(" inSpeech=").append(seg.isInSpeech())
                            .append(" voicedSec=")
                            .append(String.format("%.2f", seg.currentVoicedSeconds()))
                            .append(" bufSec=")
                            .append(String.format("%.2f", seg.bufferedSeconds()))
                            .append(" discardedShort=").append(seg.discardedShort)
                            .append(" finalized=").append(seg.finalized)
                            .append("]");
                }
            }
            StringBuilder ptInfo = new StringBuilder(" PT分布={");
            boolean ptFirst = true;
            for (int pt = 0; pt < diagPtCounts.length; pt++) {
                if (diagPtCounts[pt] == 0) continue;
                if (!ptFirst) ptInfo.append(", ");
                ptFirst = false;
                ptInfo.append(pt).append(":").append(diagPtCounts[pt]);
            }
            ptInfo.append("}");
            LogStore.add("[diag] UDP受信=" + diagUdp
                    + " 音声RTP=" + diagAudio
                    + " RTCP/他PT=" + diagRtcpOrOther
                    + " 短い/鍵なし=" + diagShortOrNoKey
                    + " 輸送復号OK=" + diagTransportOk
                    + " 輸送復号失敗=" + transportDecryptFailures
                    + " SSRC未対応=" + diagUnknownSsrc
                    + " 自分=" + diagSelf
                    + " 送信元不一致=" + diagForeignSource
                    + " リプレイ=" + diagReplay
                    + " Bot/未確定=" + diagBotOrUnknown
                    + " DAVE復号OK=" + diagDaveOk
                    + " DAVE失敗=" + daveDecryptFailures
                    + " 無音フレーム=" + diagDaveSilence
                    + " OpusOK=" + diagOpusOk
                    + " Opus空=" + diagOpusEmpty
                    + " Opus失敗=" + diagOpusFail
                    + " PCM=" + diagPcmBytes + "B"
                    + " 最大RMS=" + Math.round(diagMaxRms)
                    + " VADしきい値=" + Math.round(Vad.Segmenter.THRESHOLD)
                    + ptInfo + vadInfo);
        }

        private void handleUdpPacket(InetAddress sourceAddress,
                                     int sourcePort,
                                     byte[] data, int length) {
            diagUdp++;
            // 送信元がボイスサーバーでないパケットは復号もしない
            InetSocketAddress server = udpServer;
            if (server == null || server.getAddress() == null
                    || !server.getAddress().equals(sourceAddress)
                    || server.getPort() != sourcePort) {
                diagForeignSource++;
                return;
            }
            int payloadType = Rtp.payloadType(data, length);
            if (payloadType >= 0) diagPtCounts[payloadType]++;
            if (length < 12 || secretKey == null) {
                diagShortOrNoKey++;
                return;
            }
            // バージョン/PT判定は Rtp に集約 (符号付きbyteの罠はそちら参照。
            // v0.4 では (data[0] >> 6) != 2 が常に真で音声RTP=0 だった)
            if (!Rtp.isAudio(data, length)) {
                diagRtcpOrOther++;
                return; // RTCP (PT72..76) / 他PT / バージョン違い
            }
            diagAudio++;
            if (!diagLoggedFirstAudio) {
                diagLoggedFirstAudio = true;
                LogStore.add("[diag] 最初の音声RTPを受信 len=" + length
                        + " ext=" + ((data[0] & 0x10) != 0)
                        + " cc=" + (data[0] & 0x0F));
            }
            boolean extended = (data[0] & 0x10) != 0;
            int cc = data[0] & 0x0F;
            int packetSsrc = be32(data, 8);
            int headerLength = 12 + cc * 4 + (extended ? 4 : 0);
            if (length < headerLength + 4 + 16) {
                diagShortOrNoKey++;
                return;
            }
            int extensionWords = 0;
            if (extended) {
                extensionWords = ((data[headerLength - 2] & 0xFF) << 8)
                        | (data[headerLength - 1] & 0xFF);
            }
            byte[] header = Arrays.copyOfRange(data, 0, headerLength);
            byte[] ciphertext = Arrays.copyOfRange(
                    data, headerLength, length - 4);
            byte[] nonceTrailer = Arrays.copyOfRange(data, length - 4, length);
            byte[] plain;
            try {
                plain = TransportCrypto.decrypt(mode, secretKey, header,
                        ciphertext, nonceTrailer);
            } catch (GeneralSecurityException e) {
                transportDecryptFailures++;
                if (transportDecryptFailures % 50 == 1) {
                    LogStore.add("[voice] 輸送暗号の復号失敗 (累計"
                            + transportDecryptFailures + "回)");
                }
                return;
            }
            diagTransportOk++;
            // 復号成功後にリプレイ判定 (偽パケットで窓を汚染させない)
            int rtpSequenceNumber = ((data[2] & 0xFF) << 8) | (data[3] & 0xFF);
            if (!replay.check(packetSsrc, rtpSequenceNumber)) {
                diagReplay++;
                return;
            }
            int offset = extensionWords * 4;
            if (offset > plain.length) { diagShortOrNoKey++; return; }
            int frameEnd = plain.length;
            if ((data[0] & 0x20) != 0 && frameEnd > offset) {
                // RTP padding: 末尾バイトがパディング長
                int padding = plain[frameEnd - 1] & 0xFF;
                if (padding > 0 && padding <= frameEnd - offset) {
                    frameEnd -= padding;
                }
            }
            byte[] frame = Arrays.copyOfRange(plain, offset, frameEnd);

            Long userId;
            synchronized (ssrcToUser) {
                userId = ssrcToUser.get(packetSsrc);
            }
            if (userId == null) {
                // SPEAKING を取りこぼすと全パケットが捨てられる。
                // 自分以外の参加者が確定した人間1人だけの場合に限り
                // その人のSSRCとして対応付ける。Botや未確定の参加者が
                // いる場合は、Botの音声を人間に誤対応しないよう捨てる。
                Long soleHuman = null;
                int others = 0;
                int humans = 0;
                synchronized (stateLock) {
                    for (Map.Entry<Long, MemberInfo> e
                            : voiceMembers.entrySet()) {
                        if (e.getKey() == selfUserId) continue;
                        others++;
                        if (e.getValue() != null && e.getValue().known
                                && !e.getValue().bot) {
                            humans++;
                            soleHuman = e.getKey();
                        }
                    }
                }
                if (others == 1 && humans == 1 && soleHuman != null) {
                    userId = soleHuman;
                    synchronized (ssrcToUser) {
                        ssrcToUser.put(packetSsrc, userId);
                    }
                    dave.addUser(userId);
                    LogStore.add("[voice] 未対応SSRCを唯一の参加者に"
                            + "対応付けました (SPEAKING未受信?)");
                } else {
                    diagUnknownSsrc++;
                    if (diagUnknownSsrcs.add(packetSsrc)) {
                        if (diagUnknownSsrcs.size() > 256) {
                            diagUnknownSsrcs.clear();
                        }
                        LogStore.add("[voice] 未対応SSRCの音声を破棄"
                                + " (参加中の人間=" + humans
                                + "人、SPEAKING待ち)");
                    }
                    return;
                }
            }
            if (userId == selfUserId) { diagSelf++; return; }
            if (!isKnownHuman(userId)) {
                // 他Bot・判定未確定の音声は処理しない
                diagBotOrUnknown++;
                return;
            }

            byte[] opus;
            if (Arrays.equals(frame, OPUS_SILENCE)) {
                diagDaveSilence++;
                opus = frame;
            } else {
                opus = dave.decrypt(userId, frame);
                if (opus != null) diagDaveOk++;
                if (opus == null) {
                    daveDecryptFailures++;
                    if (daveDecryptFailures % 50 == 1) {
                        LogStore.add("[voice] DAVE復号失敗 (累計"
                                + daveDecryptFailures
                                + "回)。無音として扱います");
                    }
                    opus = OPUS_SILENCE;
                }
            }

            byte[] pcm;
            if (Arrays.equals(opus, OPUS_SILENCE)) {
                pcm = new byte[PCM_FRAME_BYTES];
            } else {
                OpusCodec.Decoder decoder;
                synchronized (audioLock) {
                    decoder = decoders.get(userId);
                    if (decoder == null) {
                        if (decoders.size() >= 32) return;
                        try {
                            decoder = new OpusCodec.Decoder();
                            decoders.put(userId, decoder);
                        } catch (IOException e) {
                            LogStore.add("[voice] Opusデコーダ作成失敗: "
                                    + e.getMessage());
                            return;
                        }
                    }
                }
                // decode/close は Decoder 内で同期化済み。
                // PCM正規化は MediaFormat 判別で Decoder が行う。
                pcm = decoder.decode(opus);
                if (pcm == null) diagOpusFail++;
                if (pcm == null) {
                    // 壊れたデコーダは作り直す。再参加後に作られた
                    // 別デコーダを誤って閉じないよう同一性を確認する。
                    synchronized (audioLock) {
                        if (decoders.get(userId) == decoder) {
                            decoders.remove(userId);
                            decoder.close();
                        }
                    }
                    return;
                }
                if (pcm.length == 0) { diagOpusEmpty++; return; }
                if (pcm.length % 4 != 0) { diagOpusFail++; return; }
                diagOpusOk++;
                diagPcmBytes += pcm.length;
                double rms = Vad.pcmRms(pcm);
                if (rms > diagMaxRms) diagMaxRms = rms;
                if (!loggedDecoderPcmSize) {
                    loggedDecoderPcmSize = true;
                    LogStore.add("[voice] Opusデコーダ出力 " + pcm.length
                            + "バイト/パケット (20ms=3840想定)");
                }
            }
            onPcm(userId, pcm);
        }

        /** Opus フレームを DAVE暗号化 + 輸送暗号化して UDP 送信する。 */
        void sendOpus(byte[] opusFrame) {
            DatagramSocket socket = udp;
            InetSocketAddress server = udpServer;
            byte[] key = secretKey;
            if (closed || socket == null || server == null || key == null) return;
            byte[] daveFrame = dave.encrypt(ssrc, opusFrame);
            if (daveFrame == null) {
                LogStore.add("[voice] DAVE暗号化に失敗しました");
                return;
            }
            synchronized (sendLock) {
                if (nonceCounter < 0) {
                    // nonce カウンタ溢れで鍵+nonceを再利用しない
                    LogStore.add("[voice] nonce上限のため再接続します");
                    onVoiceConnectionLost(this, 1006);
                    return;
                }
                byte[] header = new byte[12];
                header[0] = (byte) 0x80;
                header[1] = 0x78;
                header[2] = (byte) (rtpSequence >> 8);
                header[3] = (byte) rtpSequence;
                putBe32(header, 4, rtpTimestamp);
                putBe32(header, 8, ssrc);
                rtpSequence = (rtpSequence + 1) & 0xFFFF;
                rtpTimestamp += 960;
                int nonce = nonceCounter++;
                try {
                    byte[] packet = TransportCrypto.encrypt(
                            mode, key, header, daveFrame, nonce);
                    socket.send(new DatagramPacket(packet, packet.length, server));
                } catch (Exception e) {
                    LogStore.add("[voice] UDP送信失敗: " + e.getMessage());
                }
            }
        }
    }

    // ================================================================
    // 輸送暗号 (rtpsize 系: RTPヘッダが AAD、4バイト nonce が末尾)
    // ================================================================

    private static void putBe32(byte[] b, int off, int v) {
        b[off] = (byte) (v >> 24);
        b[off + 1] = (byte) (v >> 16);
        b[off + 2] = (byte) (v >> 8);
        b[off + 3] = (byte) v;
    }

    /** IPリテラル (v4/v6) らしい文字列か。ホスト名は受けない。 */
    private static boolean isIpLiteral(String s) {
        if (s == null || s.isEmpty() || s.length() > 45) return false;
        if (s.contains(":")) {
            for (int i = 0; i < s.length(); i++) {
                char c = s.charAt(i);
                boolean ok = (c >= '0' && c <= '9')
                        || (c >= 'a' && c <= 'f')
                        || (c >= 'A' && c <= 'F')
                        || c == ':' || c == '.';
                if (!ok) return false;
            }
            return true;
        }
        String[] parts = s.split("\\.", -1);
        if (parts.length != 4) return false;
        for (String part : parts) {
            if (part.isEmpty() || part.length() > 3) return false;
            for (int i = 0; i < part.length(); i++) {
                if (!Character.isDigit(part.charAt(i))) return false;
            }
            if (Integer.parseInt(part) > 255) return false;
        }
        return true;
    }

    private static int be32(byte[] b, int off) {
        return ((b[off] & 0xFF) << 24) | ((b[off + 1] & 0xFF) << 16)
                | ((b[off + 2] & 0xFF) << 8) | (b[off + 3] & 0xFF);
    }
}
