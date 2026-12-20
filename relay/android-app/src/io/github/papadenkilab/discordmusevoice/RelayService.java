package io.github.papadenkilab.discordmusevoice;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;

import android.os.Handler;
import android.os.Looper;

/**
 * フォアグラウンドサービス。voice_bridge互換APIサーバーと Discord VC参加
 * (DiscordVoiceClient) を常駐させる。BotトークンとVC IDが設定されていれば
 * 対象VCに人がいる間だけ参加し、発話/返答/イベントを同じ BridgeStore で
 * 中継する。ギルドIDは VC ID から自動特定するため設定項目は増やさない。
 *
 * 設定変更の切替: 新設定を先に検証し、不正なら旧設定のまま稼働を続ける
 * (旧サーバーを止めてから検証して停止したまま、にはしない)。
 * 新設定で起動に失敗した場合は旧設定での再起動を試みる。
 */
public class RelayService extends Service {
    public static final String ACTION_START = "io.github.papadenkilab.discordmusevoice.START";
    public static final String ACTION_STOP = "io.github.papadenkilab.discordmusevoice.STOP";
    public static final String PREFS = "relay_settings";
    public static final String KEY_BOT_TOKEN = "bot_token";
    public static final String KEY_VC_ID = "voice_channel_id";
    public static final String KEY_BRIDGE_TOKEN = "bridge_token";
    public static final String KEY_PORT = "bind_port";
    public static final String KEY_BIND_HOST = "bind_host";
    /** chibi-tts の声 (mio / yamato、既定 mio)。text返答の合成時に
     *  毎回読むため、変更は再起動なしで次の文から反映される
     *  (設定 fingerprint には含めない)。 */
    public static final String KEY_CHIBI_VOICE = "chibi_voice";
    public static final int DEFAULT_PORT = 8765;
    /** 既定は全IPv4インターフェース (従来互換)。設定で絞れる。 */
    public static final String DEFAULT_BIND_HOST = "0.0.0.0";
    public static final int MIN_BRIDGE_TOKEN_LENGTH =
            BridgeServer.MIN_BRIDGE_TOKEN_LENGTH;
    public static final int MAX_TOKEN_LENGTH =
            BridgeServer.MAX_BRIDGE_TOKEN_LENGTH;

    private static final String CHANNEL_ID = "voice_relay";
    private static final int NOTIFICATION_ID = 1;

    private static volatile boolean running = false;
    private static volatile int runningPort = -1;
    private static volatile String runningBindHost = null;

    private BridgeServer server;
    private BridgeStore store;
    private DiscordVoiceClient voiceClient;
    /** text返答の端末内合成。設定変更再起動では作り直さず保持する
     *  (WebView初期化を繰り返さない)。破棄は onDestroy のみ。 */
    private ChibiTtsRuntime chibiRuntime;
    private volatile String lastChibiVoice = null;
    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    /** 稼働中設定 (ロールバック用に保持する。ログには出さない)。 */
    private Config activeConfig = null;
    /** 設定変更再起動でも認証失敗履歴を引き継ぐ。 */
    private final BridgeServer.AuthRateLimiter rateLimiter =
            new BridgeServer.AuthRateLimiter();
    private final Handler lockHandler = new Handler(Looper.getMainLooper());
    private final Runnable lockRenewal = new Runnable() {
        @Override public void run() {
            if (!running) return;
            acquireWakeLock();
            lockHandler.postDelayed(this, WAKELOCK_RENEW_MS);
        }
    };
    private static final long WAKELOCK_TIMEOUT_MS = 12L * 60 * 60 * 1000;
    private static final long WAKELOCK_RENEW_MS = 6L * 60 * 60 * 1000;

    public static boolean isRunning() { return running; }
    public static int runningPort() { return runningPort; }
    public static String runningBindHost() { return runningBindHost; }

    /** 稼働設定一式。fingerprint は変更検知用 (値自体は比較に使わない)。 */
    private static final class Config {
        final String bridgeToken;
        final String botToken;
        final String vcId;
        final String bindHost;
        final int port;
        final boolean bridgeTokenUnreadable;
        final boolean botTokenUnreadable;
        final String fingerprint;

        Config(String bridgeToken, String botToken, String vcId,
               String bindHost, int port,
               boolean bridgeTokenUnreadable, boolean botTokenUnreadable) {
            this.bridgeToken = bridgeToken == null ? "" : bridgeToken;
            this.botToken = botToken == null ? "" : botToken;
            this.vcId = vcId == null ? "" : vcId;
            this.bindHost = bindHost == null || bindHost.trim().isEmpty()
                    ? DEFAULT_BIND_HOST : bindHost.trim();
            this.port = port;
            this.bridgeTokenUnreadable = bridgeTokenUnreadable;
            this.botTokenUnreadable = botTokenUnreadable;
            this.fingerprint = configFingerprint(this.bridgeToken,
                    this.botToken, this.vcId, this.bindHost, this.port,
                    bridgeTokenUnreadable, botTokenUnreadable);
        }

        /**
         * 起動してよい設定か。@return 不正理由 (正常なら null)。
         * VC ID 不正・Botトークン未設定は APIサーバーのみで起動できる
         * ため、ここでは不正にしない (startVoiceClient 側で判定)。
         * ただし復号不能トークンは、稼働中設定を上書きしないよう
         * 切替先としては不正扱いにする。
         */
        String validationError(boolean switching) {
            if (bridgeTokenUnreadable) {
                return "保存済み bridge_token を復号できません"
                        + " (再入力してください)";
            }
            if (botTokenUnreadable && switching) {
                // 稼働中の切替先としては不正 (旧設定で継続)。
                // 新規起動時は APIサーバーのみで起動し、VC参加だけ止める。
                return "保存済み Botトークンを復号できません"
                        + " (再入力してください)";
            }
            // 長さだけでなく、空白・非ASCII・プレースホルダ・弱い反復も
            // ワーカー側と整合させて弾く (BridgeServer.bridgeTokenError)
            String tokenError = BridgeServer.bridgeTokenError(bridgeToken);
            if (tokenError != null) {
                return tokenError;
            }
            if (botToken.length() > MAX_TOKEN_LENGTH) {
                return "トークンが長すぎます";
            }
            if (port < 1 || port > 65535) {
                return "ポートが不正です: " + port;
            }
            if (!BridgeServer.isValidBindHost(bindHost)) {
                return "待ち受けアドレスがIPリテラルではありません: "
                        + bindHost;
            }
            return null;
        }
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : null;
        if (ACTION_STOP.equals(action)) {
            LogStore.add("[relay] 停止要求を受けました");
            stopRelay();
            stopSelf();
            return START_NOT_STICKY;
        }
        try {
            startRelay();
        } catch (Exception e) {
            // FGS開始失敗等でプロセスごと落とさない。ただし稼働中だった
            // 場合は状態が不明なため止める (設定切替の通常失敗は
            // startRelay 内で旧設定継続として処理済み)。
            LogStore.add("[relay] 起動処理に失敗しました: " + e);
            stopRelay();
            stopSelf();
            return START_NOT_STICKY;
        }
        return running ? START_STICKY : START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        stopRelay();
        if (chibiRuntime != null) {
            chibiRuntime.close();
            chibiRuntime = null;
        }
        super.onDestroy();
    }

    /** 現在の声設定 (不明値は mio)。 */
    private String chibiVoice() {
        String voice;
        try {
            voice = getSharedPreferences(PREFS, MODE_PRIVATE)
                    .getString(KEY_CHIBI_VOICE, ChibiVoice.DEFAULT_VOICE);
        } catch (ClassCastException e) {
            voice = ChibiVoice.DEFAULT_VOICE;
        }
        return ChibiVoice.normalize(voice);
    }

    private synchronized ChibiTtsRuntime chibiRuntime() {
        if (chibiRuntime == null) {
            chibiRuntime = new ChibiTtsRuntime(this);
        }
        return chibiRuntime;
    }

    /** DiscordVoiceClient へ渡す text 合成器。 */
    private DiscordVoiceClient.TextSynthesizer textSynthesizer() {
        return new DiscordVoiceClient.TextSynthesizer() {
            @Override public void warmUp() {
                try {
                    chibiRuntime().warmUp();
                } catch (Exception e) {
                    LogStore.add("[chibi] 初期化開始に失敗しました: " + e);
                }
            }

            @Override public byte[] synthesizePcm48Stereo(String text,
                    java.util.function.BooleanSupplier cancelled)
                    throws Exception {
                String voice = chibiVoice();
                if (!voice.equals(lastChibiVoice)) {
                    lastChibiVoice = voice;
                    LogStore.add("[chibi] 声は " + voice + " です");
                }
                ChibiTtsRuntime.Result result =
                        chibiRuntime().speak(text, voice, cancelled);
                return ChibiVoice.pcm24MonoTo48Stereo(result.pcm);
            }
        };
    }

    private Config readConfig() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        SecretStore.Result bridge =
                SecretStore.load(prefs, KEY_BRIDGE_TOKEN);
        SecretStore.Result bot = SecretStore.load(prefs, KEY_BOT_TOKEN);
        int port;
        String vcId;
        String bindHost;
        try {
            port = prefs.getInt(KEY_PORT, DEFAULT_PORT);
        } catch (ClassCastException e) {
            port = -1; // 型が壊れた設定は検証で弾く
        }
        try {
            vcId = prefs.getString(KEY_VC_ID, "");
        } catch (ClassCastException e) {
            vcId = "";
        }
        try {
            bindHost = prefs.getString(KEY_BIND_HOST, DEFAULT_BIND_HOST);
        } catch (ClassCastException e) {
            bindHost = "";
        }
        return new Config(bridge.value, bot.value, vcId, bindHost, port,
                bridge.unreadable, bot.unreadable);
    }

    private void startRelay() {
        Config config = readConfig();
        boolean alreadyRunning = server != null && server.isRunning()
                && activeConfig != null;

        // startForegroundService 経由では、検証で弾く場合も含め
        // まず startForeground を呼ぶ (呼ばないとOSに落とされる)。
        // すでに稼働中でも通知を更新して呼ぶ。
        int noticePort = alreadyRunning ? runningPort
                : (config.port >= 1 && config.port <= 65535
                        ? config.port : DEFAULT_PORT);
        try {
            startForegroundWithNotification(noticePort);
        } catch (Exception e) {
            LogStore.add("[relay] フォアグラウンドサービスを開始できません: " + e
                    + " (バックグラウンド起動制限の可能性)");
            if (!alreadyRunning) {
                stopRelay();
                stopSelf();
            }
            return;
        }

        if (alreadyRunning
                && config.fingerprint.equals(activeConfig.fingerprint)) {
            LogStore.add("[relay] すでに起動中です (port " + runningPort
                    + "、設定変更なし)");
            return;
        }

        // 旧サーバーを止める前に新設定を検証する。不正なら旧設定で継続。
        String error = config.validationError(alreadyRunning);
        if (error != null) {
            if (alreadyRunning) {
                LogStore.add("[relay] 新しい設定が不正なため、旧設定のまま"
                        + "稼働を続けます: " + error);
                return;
            }
            LogStore.add("[relay] 起動しません: " + error);
            stopRelay();
            stopSelf();
            return;
        }

        Config previous = alreadyRunning ? activeConfig : null;
        if (alreadyRunning) {
            LogStore.add("[relay] 設定変更を反映するため再起動します");
            stopRelay();
            try {
                startForegroundWithNotification(config.port);
            } catch (Exception e) {
                LogStore.add("[relay] 再起動時の前景化に失敗しました: " + e);
                stopSelf();
                return;
            }
        }

        if (startWithConfig(config)) {
            return;
        }
        // 新設定で起動できなかった。旧設定があれば戻す。
        if (previous != null) {
            LogStore.add("[relay] 新設定で起動できなかったため、"
                    + "旧設定で再起動します");
            try {
                startForegroundWithNotification(previous.port);
            } catch (Exception e) {
                LogStore.add("[relay] 旧設定への復帰時の前景化に"
                        + "失敗しました: " + e);
                stopSelf();
                return;
            }
            if (startWithConfig(previous)) {
                LogStore.add("[relay] 旧設定で稼働を再開しました。"
                        + "設定画面の値は未反映です");
                return;
            }
            LogStore.add("[relay] 旧設定でも再起動できませんでした");
        }
        stopRelay();
        stopSelf();
    }

    /** @return APIサーバーを起動できたら true */
    private boolean startWithConfig(Config config) {
        if (store == null) {
            // 初回生成時に前回までの孤児ファイルを掃除し、ID seq を
            // 永続化する。設定変更再起動では同じストアを使い回し、
            // 未処理分を消さない。
            try {
                store = new BridgeStore(new File(getFilesDir(), "data"));
            } catch (Exception e) {
                LogStore.add("[relay] ストアを初期化できません: "
                        + e.getMessage());
                return false;
            }
        }
        BridgeServer newServer = new BridgeServer(store, config.bridgeToken,
                config.bindHost, config.port,
                new BridgeServer.Logger() {
                    @Override public void log(String line) { LogStore.add(line); }
                }, rateLimiter);
        try {
            newServer.start();
        } catch (Exception e) {
            LogStore.add("[relay] APIサーバー起動失敗: " + e.getMessage()
                    + " (ポート使用中、または待ち受けアドレスが"
                    + "この端末に無い可能性があります)");
            return false;
        }
        server = newServer;
        running = true;
        runningPort = server.getPort();
        runningBindHost = config.bindHost;
        activeConfig = config;
        acquireLocks();
        // text返答用に chibi-tts を先に温める (失敗しても音声返答は従来どおり)
        textSynthesizer().warmUp();
        LogStore.add("[relay] 起動しました (APIサーバー "
                + config.bindHost + ":" + runningPort + ")");
        if (config.botTokenUnreadable) {
            BridgeServer.discordVoiceStatus = "error:bot_token_unreadable";
            LogStore.add("[relay] 保存済み Botトークンを復号できないため"
                    + "VC参加を行いません (APIサーバーのみ。再入力してください)");
        } else {
            startVoiceClient(config.botToken, config.vcId, store);
        }
        return true;
    }

    private void startVoiceClient(String botToken, String vcId, BridgeStore store) {
        if (botToken == null || botToken.isEmpty()
                || vcId == null || vcId.isEmpty()) {
            BridgeServer.discordVoiceStatus = "not_configured";
            LogStore.add("[relay] Botトークン / VC ID が未設定のため、"
                    + "Discord VC参加は行いません (APIサーバーのみ)");
            return;
        }
        if (!vcId.matches("\\d{1,20}")) {
            BridgeServer.discordVoiceStatus = "error:invalid_channel_id";
            LogStore.add("[relay] VC ID が不正なためVC参加を行いません");
            return;
        }
        try {
            Long.parseUnsignedLong(vcId);
        } catch (NumberFormatException e) {
            BridgeServer.discordVoiceStatus = "error:invalid_channel_id";
            LogStore.add("[relay] VC ID が範囲外のためVC参加を行いません");
            return;
        }
        if (!OpusCodec.isAvailable()) {
            BridgeServer.discordVoiceStatus = "error:opus_unavailable";
            LogStore.add("[relay] Android 10 (API 29) 未満のため Opus "
                    + "コーデックが無く、VC参加を行いません (APIサーバーのみ)");
            return;
        }
        if (!DaveManager.isNativeAvailable()) {
            BridgeServer.discordVoiceStatus = "error:dave_native_unavailable";
            LogStore.add("[relay] DAVE nativeライブラリ (arm64-v8a専用) を"
                    + "読み込めないためVC参加を行いません (APIサーバーのみ)");
            return;
        }
        final DiscordVoiceClient[] self = new DiscordVoiceClient[1];
        DiscordVoiceClient client = new DiscordVoiceClient(botToken, vcId, store,
                new DiscordVoiceClient.StatusListener() {
                    @Override public void onStatus(String status) {
                        // 設定切替前の旧クライアントの遅延通知で
                        // 新クライアントの状態を上書きしない
                        if (voiceClient == self[0]) {
                            BridgeServer.discordVoiceStatus = status;
                        }
                    }
                }, textSynthesizer());
        self[0] = client;
        voiceClient = client;
        client.start();
        LogStore.add("[relay] Discord VC監視を開始しました "
                + "(人が入ったら参加します)");
    }

    private void stopRelay() {
        if (voiceClient != null) {
            voiceClient.stop();
            voiceClient = null;
        }
        BridgeServer.discordVoiceStatus = "stopped";
        if (server != null) {
            server.shutdown();
            server = null;
        }
        boolean wasRunning = running;
        running = false;
        runningPort = -1;
        runningBindHost = null;
        activeConfig = null;
        lockHandler.removeCallbacks(lockRenewal);
        releaseLocks();
        try { stopForeground(true); } catch (Exception ignored) { }
        if (wasRunning) LogStore.add("[relay] 停止しました");
    }

    private void startForegroundWithNotification(int port) {
        NotificationManager nm = (NotificationManager)
                getSystemService(Context.NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && nm != null) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID, "Voice Relay", NotificationManager.IMPORTANCE_LOW);
            channel.setDescription("voice_bridge互換APIサーバーの常駐通知");
            nm.createNotificationChannel(channel);
        }
        Intent openIntent = new Intent(this, MainActivity.class);
        PendingIntent openPending = PendingIntent.getActivity(
                this, 0, openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent stopIntent = new Intent(this, RelayService.class)
                .setAction(ACTION_STOP);
        PendingIntent stopPending = PendingIntent.getService(
                this, 1, stopIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        Notification notification = builder
                .setContentTitle("Discord Voice Relay v" + BridgeServer.VERSION)
                .setContentText("APIサーバー稼働中 (port " + port
                        + ") / Discord VC監視中")
                .setSmallIcon(android.R.drawable.stat_sys_phone_call)
                .setContentIntent(openPending)
                .addAction(android.R.drawable.ic_media_pause, "停止", stopPending)
                .setOngoing(true)
                .build();
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION_ID, notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void acquireWakeLock() {
        try {
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                if (wakeLock == null) {
                    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,
                            "VoiceRelay::bridge");
                    wakeLock.setReferenceCounted(false);
                }
                // 無期限にせず、稼働中は定期更新する
                wakeLock.acquire(WAKELOCK_TIMEOUT_MS);
            }
        } catch (Exception e) {
            LogStore.add("[relay] WakeLock取得失敗: " + e.getMessage());
        }
    }

    private void acquireLocks() {
        acquireWakeLock();
        lockHandler.removeCallbacks(lockRenewal);
        lockHandler.postDelayed(lockRenewal, WAKELOCK_RENEW_MS);
        try {
            WifiManager wm = (WifiManager) getApplicationContext()
                    .getSystemService(Context.WIFI_SERVICE);
            if (wm != null) {
                if (wifiLock != null && wifiLock.isHeld()) {
                    wifiLock.release();
                }
                int mode = Build.VERSION.SDK_INT >= 29
                        ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                        : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
                wifiLock = wm.createWifiLock(mode, "VoiceRelay::bridge");
                wifiLock.setReferenceCounted(false);
                wifiLock.acquire();
            }
        } catch (Exception e) {
            LogStore.add("[relay] WifiLock取得失敗: " + e.getMessage());
        }
    }

    private static String configFingerprint(String bridgeToken, String botToken,
                                            String vcId, String bindHost,
                                            int port,
                                            boolean bridgeUnreadable,
                                            boolean botUnreadable) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            String joined = (bridgeToken == null ? "" : bridgeToken) + "\n"
                    + (botToken == null ? "" : botToken) + "\n"
                    + (vcId == null ? "" : vcId) + "\n"
                    + bindHost + "\n" + port + "\n"
                    + bridgeUnreadable + "\n" + botUnreadable;
            byte[] digest = md.digest(joined.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            for (byte b : digest) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            return "unavailable";
        }
    }

    private void releaseLocks() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        } catch (Exception ignored) { }
        wakeLock = null;
        try {
            if (wifiLock != null && wifiLock.isHeld()) wifiLock.release();
        } catch (Exception ignored) { }
        wifiLock = null;
    }
}
