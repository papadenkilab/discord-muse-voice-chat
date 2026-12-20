package io.github.papadenkilab.discordmusevoice;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Semaphore;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * voice_bridge 互換APIサーバー。Python版 relay/bridge_server.py の移植。
 * 経路・形式・認証 (Bearer) ・ロングポーリング (最大30秒) は同一。
 * /api の有無どちらでも可。トークンはログに出さない。
 *
 * 認証は本文を読む前に行う (未認証DoS対策)。同時接続数上限と
 * 認証失敗のレート制限 (IPごと、認証判定より前に制限を判定するので
 * 制限中は正しいトークンでも 429) がある。待ち受けは平文HTTPなので
 * LAN / Tailscale 等のプライベート経路専用。待ち受けアドレスは
 * 設定可能 (既定 0.0.0.0 = 全IPv4インターフェース、従来互換)。
 *
 * Android API に依存しない純Java実装 (デスクトップで単体テスト可能)。
 * HTTPは 1リクエスト=1接続 (Connection: close)。Content-Length と
 * chunked の両方を受け付ける。
 */
public class BridgeServer {
    public static final String VERSION = "0.1.3";
    /** bridge_token の最小長 (ワーカー / Python版 relay と同一)。 */
    public static final int MIN_BRIDGE_TOKEN_LENGTH = 16;
    /** bridge_token の最大長 (Android側の入力上限)。 */
    public static final int MAX_BRIDGE_TOKEN_LENGTH = 256;
    /** health 応答の discord_voice 項目。RelayService / DiscordVoiceClient が更新する。 */
    public static volatile String discordVoiceStatus = "not_started";
    private static final int MAX_BODY_BYTES = BridgeStore.MAX_FILE_BYTES + 1024 * 1024;
    /** event 本文の読み取り上限。payload 上限16KB + type/client_id 等の
     *  外側JSON分の余裕。判定を本文読み切り後にすると、認証済みでも
     *  11MBまで読んでから捨てることになるため、経路が分かった時点で
     *  読み取り自体をこの上限で絞る (Content-Length 超過は読まずに413、
     *  chunked は上限を超えるチャンクを読む前に413)。 */
    public static final int MAX_EVENT_BODY_BYTES =
            BridgeStore.MAX_EVENT_PAYLOAD_BYTES + 4096;
    private static final int MAX_HEADER_BYTES = 64 * 1024;
    /** 同時接続上限。これを超えた接続は即座に閉じる。 */
    static final int MAX_CONNECTIONS = 16;
    /** 認証失敗レート制限: 窓内でこの回数に達したら 429
     *  (Python版 relay / ワーカー側と同一の10回。旧版は11回目で
     *  ようやく制限していた)。 */
    public static final int MAX_AUTH_FAILURES = 10;
    public static final long AUTH_FAILURE_WINDOW_MS = 60_000;
    /** レート制限で保持する IP 数上限。超えたら期限切れ・古い順に
     *  個別に捨てる (全消去すると総当たり履歴がリセットされる)。 */
    public static final int MAX_TRACKED_IPS = 1024;
    private static final int MAX_LINE_BYTES = 8192;
    private static final int MAX_MULTIPART_PARTS = 32;
    /** chunked のチャンク数上限 (Python版と同一)。 */
    static final int MAX_CHUNKS = 100_000;
    /** ヘッダー受信のタイムアウト (slowloris対策)。認証後に延ばす。 */
    private static final int HEADER_TIMEOUT_MS = 15_000;
    private static final int BODY_TIMEOUT_MS = 60_000;

    public interface Logger {
        void log(String line);
    }

    private final BridgeStore store;
    private final String bridgeToken;
    private final String host;
    private final int requestedPort;
    private final Logger logger;

    private ServerSocket serverSocket;
    private ExecutorService pool;
    private Thread acceptThread;
    private volatile boolean running;
    private int boundPort = -1;
    private final Semaphore connectionSlots = new Semaphore(MAX_CONNECTIONS);
    private final AuthRateLimiter rateLimiter;
    /** 処理中の接続 (shutdown 時に閉じてスレッドを解放する)。 */
    private final java.util.Set<Socket> activeSockets =
            ConcurrentHashMap.newKeySet();
    // 未認証アクセス・接続エラーのログ抑制 (洪水でログを埋めない)
    private final Object logThrottleLock = new Object();
    private long lastThrottledLogAt = 0;
    private int suppressedLogCount = 0;

    public BridgeServer(BridgeStore store, String bridgeToken,
                        String host, int port, Logger logger) {
        this(store, bridgeToken, host, port, logger, new AuthRateLimiter());
    }

    /**
     * @param rateLimiter 設定変更再起動でも認証失敗履歴を引き継ぐための
     *                    共有レート制限器 (null なら新規)
     */
    public BridgeServer(BridgeStore store, String bridgeToken,
                        String host, int port, Logger logger,
                        AuthRateLimiter rateLimiter) {
        String tokenError = bridgeTokenError(bridgeToken);
        if (tokenError != null) {
            throw new IllegalArgumentException(tokenError);
        }
        if (!isValidBindHost(host)) {
            throw new IllegalArgumentException(
                    "待ち受けアドレスがIPリテラルではありません: " + host);
        }
        if (port < 0 || port > 65535) {
            throw new IllegalArgumentException("ポートが範囲外です: " + port);
        }
        this.store = store;
        this.bridgeToken = bridgeToken;
        this.host = host.trim();
        this.requestedPort = port;
        this.rateLimiter = rateLimiter != null
                ? rateLimiter : new AuthRateLimiter();
        this.logger = logger != null ? logger : new Logger() {
            @Override public void log(String line) { }
        };
    }

    /** プレースホルダの定型句 (先頭一致。ワーカー validate_relay_token と
     *  Python版 relay/config.py looks_like_placeholder の和集合)。 */
    private static final String[] PLACEHOLDER_PREFIXES = {
            "change-me", "changeme", "placeholder", "your-token",
            "your_token", "example-token", "example_token",
            "replace-me", "xxxxxxxx",
    };
    /** 区切り文字付きの定型句 (relay/config.py の先頭パターンと同一)。
     *  部分一致では弾かない (ランダム文字列中に偶然 "todo" /
     *  "example" 等を含む正規トークンを拒否しないため)。 */
    private static final Pattern PLACEHOLDER_PREFIX_PATTERN = Pattern.compile(
            "^(?:your[-_ ]?token|change[-_ ]?me|changeme|placeholder"
                    + "|example|todo|replace[-_ ]?me)(?:[-_ :]|$)");

    /**
     * bridge_token の検証。ワーカー側 validate_relay_token /
     * Python版 relay/config.py と整合させる: 16文字以上・空白や
     * 非ASCIIを含まない印字可能ASCIIのみ・プレースホルダ不可・
     * 同じ文字の弱い反復 (使用文字が2種類以下) 不可。
     * 旧版は長さだけ見ていたため、空白入り・非ASCII・
     * "change-me-..."・"aaaa..." 等が通り、ワーカー側で弾かれて
     * 認証が常に失敗したり、弱い合言葉のまま公開されたりした。
     * @return 不正理由 (正常なら null)。理由にトークン自体は含めない。
     */
    public static String bridgeTokenError(String token) {
        if (token == null || token.isEmpty()) {
            return "bridge_token が未設定です (認証なしでは起動しません)";
        }
        if (token.length() < MIN_BRIDGE_TOKEN_LENGTH) {
            return "bridge_token が短すぎます ("
                    + MIN_BRIDGE_TOKEN_LENGTH
                    + "文字以上のランダム文字列にしてください)";
        }
        if (token.length() > MAX_BRIDGE_TOKEN_LENGTH) {
            return "bridge_token が長すぎます";
        }
        // HTTPヘッダーで安全に送れる印字可能ASCIIのみ。空白・制御文字・
        // 非ASCIIはヘッダー符号化で化けて認証が常に失敗するため弾く。
        for (int i = 0; i < token.length(); i++) {
            char c = token.charAt(i);
            if (c < 33 || c > 126) {
                return "bridge_token は空白を含まないASCII印字可能文字"
                        + "だけにしてください"
                        + " (非ASCII・空白はHTTPヘッダーで送れません)";
            }
        }
        String lower = token.toLowerCase(Locale.US);
        boolean placeholder = lower.startsWith("<") && lower.endsWith(">");
        if (!placeholder) {
            for (String prefix : PLACEHOLDER_PREFIXES) {
                if (lower.startsWith(prefix)) {
                    placeholder = true;
                    break;
                }
            }
        }
        if (!placeholder
                && PLACEHOLDER_PREFIX_PATTERN.matcher(lower).find()) {
            placeholder = true;
        }
        if (!placeholder && lower.matches("x{4,}")) {
            placeholder = true;
        }
        if (placeholder) {
            return "bridge_token がプレースホルダのままです。"
                    + MIN_BRIDGE_TOKEN_LENGTH
                    + "文字以上のランダム文字列に置き換えてください";
        }
        // 同じ文字の繰り返し (aaaaaaaa... / ababab... 等) は
        // 長さがあっても実質プレースホルダ (relay/config.py と同一判定)
        boolean[] seen = new boolean[128];
        int distinct = 0;
        for (int i = 0; i < token.length(); i++) {
            if (!seen[token.charAt(i)]) {
                seen[token.charAt(i)] = true;
                distinct++;
            }
        }
        if (distinct <= 2) {
            return "bridge_token が弱すぎます"
                    + " (同じ文字の繰り返しではなく、ランダム文字列に"
                    + "してください)";
        }
        return null;
    }

    /**
     * 待ち受けアドレスとして妥当か。IPリテラル (IPv4 / IPv6) のみ許可し、
     * ホスト名は受けない (名前解決の揺れ・意図しないIFへの待ち受け防止)。
     * "0.0.0.0" = 全IPv4、"::" = 全IPv6、"127.0.0.1" = ループバックのみ、
     * 特定のLAN/Tailscaleアドレス指定も可。
     */
    public static boolean isValidBindHost(String host) {
        if (host == null) return false;
        String h = host.trim();
        if (h.isEmpty() || h.length() > 45) return false;
        if (h.contains(":")) {
            // IPv6リテラル。ゾーンID (%eth0 等) は受けない。
            if (h.contains("%") || h.contains("[")) return false;
            for (int i = 0; i < h.length(); i++) {
                char c = h.charAt(i);
                boolean ok = (c >= '0' && c <= '9')
                        || (c >= 'a' && c <= 'f')
                        || (c >= 'A' && c <= 'F')
                        || c == ':' || c == '.';
                if (!ok) return false;
            }
            try {
                return java.net.InetAddress.getByName(h)
                        instanceof java.net.Inet6Address;
            } catch (Exception e) {
                return false;
            }
        }
        String[] parts = h.split("\\.", -1);
        if (parts.length != 4) return false;
        for (String part : parts) {
            if (part.isEmpty() || part.length() > 3) return false;
            for (int i = 0; i < part.length(); i++) {
                if (!Character.isDigit(part.charAt(i))) return false;
            }
            // 先行ゼロ付き (010 等) は解釈が割れるため受けない
            if (part.length() > 1 && part.charAt(0) == '0') return false;
            if (Integer.parseInt(part) > 255) return false;
        }
        return true;
    }

    public synchronized void start() throws IOException {
        if (running) return;
        ServerSocket socket = new ServerSocket();
        try {
            socket.setReuseAddress(true);
            socket.bind(new InetSocketAddress(host, requestedPort));
        } catch (IOException | RuntimeException e) {
            // bind失敗でソケットを漏らさない (設定切替のロールバック用)
            try { socket.close(); } catch (IOException ignored) { }
            throw e;
        }
        serverSocket = socket;
        boundPort = socket.getLocalPort();
        pool = Executors.newFixedThreadPool(MAX_CONNECTIONS);
        running = true;
        final ServerSocket acceptSocket = socket;
        final ExecutorService acceptPool = pool;
        acceptThread = new Thread(new Runnable() {
            @Override public void run() {
                acceptLoop(acceptSocket, acceptPool);
            }
        }, "relay-bridge-accept");
        acceptThread.setDaemon(true);
        acceptThread.start();
        String shownHost = host.contains(":") ? "[" + host + "]" : host;
        logger.log("[relay] voice_bridge互換APIを待ち受け中: http://"
                + shownHost + ":" + boundPort
                + "/api/voice_bridge (Bearer認証必須)");
        if ("0.0.0.0".equals(host) || "::".equals(host)) {
            logger.log("[relay] 警告: 全インターフェースで平文HTTP待ち受け中です。"
                    + "プライベート経路以外へ公開しないでください"
                    + " (設定で待ち受けアドレスを絞れます)");
        }
    }

    public synchronized void shutdown() {
        running = false;
        if (serverSocket != null) {
            try { serverSocket.close(); } catch (IOException ignored) { }
            serverSocket = null;
        }
        // 処理中の接続も閉じる (本文読み待ち・ロングポーリングの
        // スレッドが shutdownNow だけでは解放されないため)
        for (Socket socket : activeSockets) {
            try { socket.close(); } catch (IOException ignored) { }
        }
        activeSockets.clear();
        if (pool != null) {
            pool.shutdownNow();
            pool = null;
        }
        boundPort = -1;
    }

    public boolean isRunning() { return running; }
    public int getPort() { return boundPort; }

    private void acceptLoop(ServerSocket acceptSocket,
                            ExecutorService acceptPool) {
        while (running) {
            try {
                final Socket socket = acceptSocket.accept();
                if (!connectionSlots.tryAcquire()) {
                    // 上限超過はスレッドを作らず即閉じる
                    try { socket.close(); } catch (IOException ignored) { }
                    continue;
                }
                activeSockets.add(socket);
                try {
                    acceptPool.execute(new Runnable() {
                        @Override public void run() {
                            try {
                                handle(socket);
                            } finally {
                                connectionSlots.release();
                            }
                        }
                    });
                } catch (RuntimeException e) {
                    connectionSlots.release();
                    activeSockets.remove(socket);
                    try { socket.close(); } catch (IOException ignored) { }
                    if (running) {
                        throttledLog("[relay-api] 接続を受け付けられません: " + e);
                    }
                }
            } catch (IOException e) {
                if (running) {
                    throttledLog("[relay-api] accept失敗: " + e.getMessage());
                    // accept が即時失敗し続ける場合の空転防止
                    try { Thread.sleep(100); }
                    catch (InterruptedException ie) {
                        Thread.currentThread().interrupt();
                        return;
                    }
                }
            }
        }
    }

    /** 洪水になりうるログを1分に1回へ抑制する (抑制件数は次回に添える)。 */
    private void throttledLog(String line) {
        long now = System.currentTimeMillis();
        synchronized (logThrottleLock) {
            if (now - lastThrottledLogAt < 60_000) {
                suppressedLogCount++;
                return;
            }
            lastThrottledLogAt = now;
            if (suppressedLogCount > 0) {
                line = line + " (直近1分で同様のログ "
                        + suppressedLogCount + " 件を抑制)";
                suppressedLogCount = 0;
            }
        }
        logger.log(line);
    }

    /**
     * IPごとの認証失敗レート制限。
     *
     * 判定は認証より前に行う: 窓内で上限 (10回) に達した IP は、正しい
     * トークンでも 429 になり、総当たりの成否判定そのものが止まる。
     * 制限中のリクエストは失敗として数え直さない (数えると攻撃者が
     * 正規利用者を無期限に締め出せるため。制限は最後に数えた失敗から
     * 窓が過ぎれば解ける)。認証成功でも履歴は消さない (同一IPの
     * 正規利用者の成功で攻撃者の試行予算が回復しないように)。
     *
     * 保持IP数が上限を超えたら、期限切れを掃除し、それでも溢れる分は
     * 「制限中でない・最後の失敗が古い」順に個別に捨てる。全消去は
     * しない (IPを増やすだけで全員の履歴がリセットされるため)。
     * 設定変更再起動でも履歴が消えないよう、RelayService が
     * インスタンスを共有して渡す。
     */
    public static final class AuthRateLimiter {
        private final Map<String, java.util.ArrayDeque<Long>> failures =
                new HashMap<>();

        /** 制限中か (認証判定の前に呼ぶ)。 */
        public synchronized boolean isLimited(String remoteIp) {
            return isLimited(remoteIp, System.currentTimeMillis());
        }

        public synchronized boolean isLimited(String remoteIp, long now) {
            java.util.ArrayDeque<Long> list = failures.get(remoteIp);
            if (list == null) return false;
            prune(list, now);
            if (list.isEmpty()) {
                failures.remove(remoteIp);
                return false;
            }
            return list.size() >= MAX_AUTH_FAILURES;
        }

        /** 認証失敗を記録する。記録の結果制限 (10回) に達したら true。 */
        public synchronized boolean recordFailure(String remoteIp) {
            return recordFailure(remoteIp, System.currentTimeMillis());
        }

        public synchronized boolean recordFailure(String remoteIp, long now) {
            java.util.ArrayDeque<Long> list = failures.get(remoteIp);
            if (list == null) {
                evictIfNeeded(now);
                list = new java.util.ArrayDeque<>();
                failures.put(remoteIp, list);
            }
            prune(list, now);
            list.addLast(now);
            return list.size() >= MAX_AUTH_FAILURES;
        }

        private static void prune(java.util.ArrayDeque<Long> list, long now) {
            while (!list.isEmpty()
                    && now - list.peekFirst() > AUTH_FAILURE_WINDOW_MS) {
                list.pollFirst();
            }
        }

        private void evictIfNeeded(long now) {
            if (failures.size() < MAX_TRACKED_IPS) return;
            // まず期限切れだけの IP を掃除する
            java.util.Iterator<Map.Entry<String, java.util.ArrayDeque<Long>>>
                    it = failures.entrySet().iterator();
            while (it.hasNext()) {
                Map.Entry<String, java.util.ArrayDeque<Long>> e = it.next();
                prune(e.getValue(), now);
                if (e.getValue().isEmpty()) it.remove();
            }
            // それでも溢れる場合は、制限中でない IP のうち
            // 最後の失敗が最も古いものから捨てる。制限中の IP は
            // 全員が制限中の場合に限り、解けるのが早い順に捨てる。
            while (failures.size() >= MAX_TRACKED_IPS) {
                String victim = null;
                long victimLast = Long.MAX_VALUE;
                boolean victimLimited = true;
                for (Map.Entry<String, java.util.ArrayDeque<Long>> e
                        : failures.entrySet()) {
                    boolean limited =
                            e.getValue().size() >= MAX_AUTH_FAILURES;
                    long last = e.getValue().isEmpty()
                            ? 0 : e.getValue().peekLast();
                    if (victim == null
                            || (victimLimited && !limited)
                            || (victimLimited == limited
                                    && last < victimLast)) {
                        victim = e.getKey();
                        victimLast = last;
                        victimLimited = limited;
                    }
                }
                if (victim == null) break;
                failures.remove(victim);
            }
        }

        /** テスト用: 保持している IP 数。 */
        public synchronized int trackedIps() {
            return failures.size();
        }
    }

    // -- HTTP -----------------------------------------------------------
    private static class Request {
        String method;
        String rawPath;
        String path;
        Map<String, String> query = new HashMap<>();
        Map<String, String> headers = new HashMap<>(); // 小文字キー
        byte[] body = new byte[0];
        /** body == null のときの 413 メッセージ。 */
        String bodyTooLargeMessage = "file too large";
    }

    /** 経路ごとの本文読み取り上限。event は小さい上限で読む前に絞る。 */
    public static int maxBodyBytesFor(String method, String path) {
        if ("POST".equals(method) && "/voice_bridge/event".equals(path)) {
            return MAX_EVENT_BODY_BYTES;
        }
        return MAX_BODY_BYTES;
    }

    /** 本文が上限を超えた (読み切らずに 413 を返すための信号)。 */
    private static final class BodyTooLargeException extends IOException {
        BodyTooLargeException() { super("body too large"); }
    }

    private void handle(Socket socket) {
        try {
            socket.setSoTimeout(HEADER_TIMEOUT_MS);
            InputStream in = new BufferedInputStream(socket.getInputStream());
            OutputStream out = socket.getOutputStream();
            String remoteIp = socket.getInetAddress() == null
                    ? "unknown" : socket.getInetAddress().getHostAddress();
            Request req = readRequest(socket, in, out, remoteIp);
            if (req == null) return;
            route(req, out);
        } catch (Exception e) {
            if (running) {
                throttledLog("[relay-api] 接続処理エラー: " + e);
            }
        } finally {
            activeSockets.remove(socket);
            try { socket.close(); } catch (IOException ignored) { }
        }
    }

    private Request readRequest(Socket socket, InputStream in, OutputStream out,
                                String remoteIp) throws IOException {
        // ヘッダー終端 \r\n\r\n まで読む。読み取りごとのタイムアウト
        // だけだと1バイトずつ垂らして接続枠を長時間占有できるため、
        // ヘッダー全体の期限でも切る。
        long headerDeadline = System.currentTimeMillis() + HEADER_TIMEOUT_MS;
        ByteArrayOutputStream headerBuf = new ByteArrayOutputStream();
        int matched = 0;
        int b;
        while (true) {
            long remaining = headerDeadline - System.currentTimeMillis();
            if (remaining <= 0) return null;
            socket.setSoTimeout((int) Math.max(1, remaining));
            b = in.read();
            if (b == -1) break;
            headerBuf.write(b);
            if (headerBuf.size() > MAX_HEADER_BYTES) return null;
            if ((matched == 0 || matched == 2) && b == '\r') matched++;
            else if ((matched == 1 || matched == 3) && b == '\n') {
                matched++;
                if (matched == 4) break;
            } else {
                matched = (b == '\r') ? 1 : 0;
            }
        }
        if (headerBuf.size() == 0) return null;
        String headerText = new String(headerBuf.toByteArray(), StandardCharsets.ISO_8859_1);
        String[] lines = headerText.split("\r\n");
        if (lines.length == 0) return null;
        String[] first = lines[0].split(" ");
        if (first.length < 2) return null;
        Request req = new Request();
        req.method = first[0].toUpperCase(Locale.US);
        req.rawPath = first[1];
        for (int i = 1; i < lines.length; i++) {
            int colon = lines[i].indexOf(':');
            if (colon > 0) {
                // 重複ヘッダーは先勝ち (Authorization / Content-Length の
                // 二重指定による解釈の割れを防ぐ)
                String name = lines[i].substring(0, colon).trim()
                        .toLowerCase(Locale.US);
                if (!req.headers.containsKey(name)) {
                    req.headers.put(name,
                            lines[i].substring(colon + 1).trim());
                }
            }
        }
        // 経路とクエリ (bridge_server.py _route と同一)
        String p = req.rawPath;
        int q = p.indexOf('?');
        String queryString = "";
        if (q >= 0) {
            queryString = p.substring(q + 1);
            p = p.substring(0, q);
        }
        while (p.length() > 1 && p.endsWith("/")) p = p.substring(0, p.length() - 1);
        if (p.startsWith("/api/")) p = p.substring(4);
        req.path = p;
        try {
            int pairs = 0;
            for (String pair : queryString.split("&")) {
                if (pair.isEmpty()) continue;
                if (++pairs > 64) break;
                int eq = pair.indexOf('=');
                String k = eq >= 0 ? pair.substring(0, eq) : pair;
                String v = eq >= 0 ? pair.substring(eq + 1) : "";
                req.query.put(URLDecoder.decode(k, "UTF-8"),
                        URLDecoder.decode(v, "UTF-8"));
            }
        } catch (IllegalArgumentException e) {
            // %zz 等の不正なパーセントエンコーディング
            error(req, out, 400, "invalid query encoding");
            return null;
        }

        // レート制限は認証判定より前に判定する。制限中はトークンを
        // 照合せず 429 を返し、失敗としても数え直さない
        // (総当たりの成否判定を止めつつ、締め出しを無期限にしない)。
        if (rateLimiter.isLimited(remoteIp)) {
            error(req, out, 429, "too many authentication failures");
            return null;
        }
        // 認証は本文を読む前に行う。未認証の本文は一切読まない。
        if (!authorized(req)) {
            boolean limited = rateLimiter.recordFailure(remoteIp);
            error(req, out, limited ? 429 : 401,
                    limited ? "too many authentication failures"
                            : "unauthorized");
            return null;
        }
        // 認証成功でも失敗履歴は消さない (AuthRateLimiter 参照)。
        socket.setSoTimeout(BODY_TIMEOUT_MS);

        String expect = req.headers.get("expect");
        if (expect != null && expect.toLowerCase(Locale.US).contains("100-continue")) {
            out.write("HTTP/1.1 100 Continue\r\n\r\n".getBytes(StandardCharsets.ISO_8859_1));
            out.flush();
        }

        // 本文全体の期限 (1バイトずつ垂らして接続枠を占有させない)。
        // ソケットタイムアウトは読み取りごとに残り時間へ合わせ直す。
        long bodyDeadline = System.currentTimeMillis() + BODY_TIMEOUT_MS;
        int maxBodyBytes = maxBodyBytesFor(req.method, req.path);
        if (maxBodyBytes == MAX_EVENT_BODY_BYTES) {
            req.bodyTooLargeMessage = "event too large";
        }
        String te = req.headers.get("transfer-encoding");
        if (te != null && te.toLowerCase(Locale.US).contains("chunked")) {
            if (req.headers.containsKey("content-length")) {
                // 長さの解釈が割れる組み合わせは受けない (Python版と同一)
                error(req, out, 400, "ambiguous body length");
                return null;
            }
            try {
                req.body = readChunked(socket, in, bodyDeadline, maxBodyBytes);
            } catch (BodyTooLargeException e) {
                // 上限を超えるチャンクは読んでいない。残りも読まず413。
                req.body = null;
                return req;
            }
        } else {
            int length = 0;
            String cl = req.headers.get("content-length");
            if (cl != null) {
                try {
                    long parsed = Long.parseLong(cl.trim());
                    if (parsed < 0 || parsed > maxBodyBytes) {
                        req.body = null; // route で 413
                        return req;
                    }
                    length = (int) parsed;
                } catch (NumberFormatException e) {
                    error(req, out, 400, "invalid content-length");
                    return null;
                }
            }
            if (length < 0 || length > maxBodyBytes) {
                // 本体は読まずに 413 (接続は閉じる)
                req.body = null;
                return req;
            }
            req.body = readFully(socket, in, length, bodyDeadline);
        }
        return req;
    }

    /** 期限までの残りをソケットタイムアウトへ反映する。過ぎたら例外。 */
    private static void applyDeadline(Socket socket, long deadlineMs)
            throws IOException {
        long remaining = deadlineMs - System.currentTimeMillis();
        if (remaining <= 0) {
            throw new java.net.SocketTimeoutException("body read deadline");
        }
        socket.setSoTimeout((int) Math.min(remaining, BODY_TIMEOUT_MS));
    }

    /** ちょうど length バイト読む。途中で切れたら例外 (切り詰め本文を
     *  正常なアップロードとして受理しない)。 */
    private static byte[] readFully(InputStream in, int length) throws IOException {
        return readFully(null, in, length, 0);
    }

    private static byte[] readFully(Socket socket, InputStream in, int length,
                                    long deadlineMs) throws IOException {
        byte[] buf = new byte[length];
        int off = 0;
        while (off < length) {
            if (socket != null) applyDeadline(socket, deadlineMs);
            int n = in.read(buf, off, length - off);
            if (n == -1) {
                throw new java.io.EOFException(
                        "body truncated: " + off + "/" + length);
            }
            off += n;
        }
        return buf;
    }

    private static byte[] readChunked(Socket socket, InputStream in,
                                      long deadlineMs, int maxBodyBytes)
            throws IOException {
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        int chunks = 0;
        while (true) {
            if (++chunks > MAX_CHUNKS) {
                throw new IOException("too many chunks");
            }
            String sizeLine = readLine(socket, in, deadlineMs);
            if (sizeLine == null) {
                throw new java.io.EOFException("chunked body truncated");
            }
            int semi = sizeLine.indexOf(';');
            if (semi >= 0) sizeLine = sizeLine.substring(0, semi);
            int size;
            try {
                size = Integer.parseInt(sizeLine.trim(), 16);
            } catch (NumberFormatException e) {
                throw new IOException("invalid chunk size");
            }
            if (size < 0) throw new IOException("invalid chunk size");
            if (size == 0) {
                // トレーラー行を空行まで読み捨てる (行数上限あり)
                String line;
                int trailerLines = 0;
                while ((line = readLine(socket, in, deadlineMs)) != null
                        && !line.isEmpty()) {
                    if (++trailerLines > 64) {
                        throw new IOException("too many trailer lines");
                    }
                }
                break;
            }
            if (size > maxBodyBytes - body.size()) {
                // このチャンクのデータは読まずに打ち切る
                throw new BodyTooLargeException();
            }
            body.write(readFully(socket, in, size, deadlineMs));
            String crlf = readLine(socket, in, deadlineMs); // チャンク末尾の CRLF
            if (crlf == null || !crlf.isEmpty()) {
                throw new IOException("invalid chunk terminator");
            }
        }
        return body.toByteArray();
    }

    private static String readLine(Socket socket, InputStream in,
                                   long deadlineMs) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int b;
        boolean any = false;
        while (true) {
            if (socket != null) applyDeadline(socket, deadlineMs);
            b = in.read();
            if (b == -1) break;
            any = true;
            if (b == '\n') break;
            if (b != '\r') {
                buf.write(b);
                if (buf.size() > MAX_LINE_BYTES) {
                    throw new IOException("line too long");
                }
            }
        }
        if (!any) return null;
        return new String(buf.toByteArray(), StandardCharsets.ISO_8859_1);
    }

    private boolean authorized(Request req) {
        String header = req.headers.get("authorization");
        if (header == null) return false;
        int sp = header.indexOf(' ');
        if (sp < 0) return false;
        String scheme = header.substring(0, sp);
        String token = header.substring(sp + 1).trim();
        if (!"bearer".equalsIgnoreCase(scheme) || token.isEmpty()) return false;
        return MessageDigest.isEqual(
                token.getBytes(StandardCharsets.UTF_8),
                bridgeToken.getBytes(StandardCharsets.UTF_8));
    }

    private void respond(Request req, OutputStream out, int status,
                         byte[] body, String contentType,
                         String disposition) throws IOException {
        StringBuilder sb = new StringBuilder();
        sb.append("HTTP/1.1 ").append(status).append(' ')
          .append(reason(status)).append("\r\n");
        sb.append("Content-Type: ").append(contentType).append("\r\n");
        sb.append("Content-Length: ").append(body.length).append("\r\n");
        if (disposition != null) {
            sb.append("Content-Disposition: ").append(disposition).append("\r\n");
        }
        if (status == 429) {
            sb.append("Retry-After: ")
              .append(AUTH_FAILURE_WINDOW_MS / 1000).append("\r\n");
        }
        sb.append("Connection: close\r\n\r\n");
        out.write(sb.toString().getBytes(StandardCharsets.ISO_8859_1));
        if (!"HEAD".equals(req.method)) out.write(body);
        out.flush();
        // 通常リクエスト (2xx) はログに出さない。ロングポーリング・
        // health確認のたびに画面ログ (500行) が流れ去るため。
        // エラーだけ、洪水にならないよう抑制付きで出す。
        if (status >= 400) {
            throttledLog("[relay-api] " + req.method + " " + req.path
                    + " -> " + status);
        }
    }

    private static String reason(int status) {
        switch (status) {
            case 200: return "OK";
            case 400: return "Bad Request";
            case 401: return "Unauthorized";
            case 404: return "Not Found";
            case 413: return "Payload Too Large";
            case 429: return "Too Many Requests";
            default: return "Error";
        }
    }

    private void json(Request req, OutputStream out, int status, String body)
            throws IOException {
        respond(req, out, status, body.getBytes(StandardCharsets.UTF_8),
                "application/json", null);
    }

    private void error(Request req, OutputStream out, int status, String msg)
            throws IOException {
        json(req, out, status, "{\"error\":" + BridgeStore.jsonString(msg) + "}");
    }

    // -- ルーティング (bridge_server.py と同一) -------------------------
    private void route(Request req, OutputStream out) throws IOException {
        // 認証済み (readRequest で本文読み取り前に確認)
        if (req.body == null) {
            error(req, out, 413, req.bodyTooLargeMessage);
            return;
        }
        if ("GET".equals(req.method) || "HEAD".equals(req.method)) {
            doGet(req, out);
        } else if ("POST".equals(req.method)) {
            doPost(req, out);
        } else {
            error(req, out, 404, "not found");
        }
    }

    private static final Pattern LIST_PATTERN =
            Pattern.compile("^/voice_bridge/(utterances|replies|events)$");
    private static final Pattern FILE_PATTERN =
            Pattern.compile("^/voice_bridge/(utterance|reply)/([^/]+)$");

    private void doGet(Request req, OutputStream out) throws IOException {
        if ("/voice_bridge/health".equals(req.path)) {
            Map<String, Integer> c = store.counts();
            json(req, out, 200, "{\"status\":\"ok\",\"version\":"
                    + BridgeStore.jsonString(VERSION)
                    + ",\"utterances\":" + c.get("utterances")
                    + ",\"replies\":" + c.get("replies")
                    + ",\"events\":" + c.get("events")
                    // Python版に無い追加項目。Discord VC参加の状態。
                    + ",\"discord_voice\":"
                    + BridgeStore.jsonString(discordVoiceStatus) + "}");
            return;
        }
        Matcher lm = LIST_PATTERN.matcher(req.path);
        if (lm.matches()) {
            list(req, out, lm.group(1));
            return;
        }
        Matcher fm = FILE_PATTERN.matcher(req.path);
        if (fm.matches()) {
            String kind = "utterance".equals(fm.group(1)) ? "utterances" : "replies";
            String itemId = URLDecoder.decode(fm.group(2), "UTF-8");
            Object[] info = store.fileInfo(kind, itemId);
            if (info == null) {
                error(req, out, 404, "not found");
                return;
            }
            File file = (File) info[0];
            byte[] data;
            try (FileInputStream fis = new FileInputStream(file)) {
                data = readFully(fis, (int) file.length());
            }
            respond(req, out, 200, data, (String) info[2],
                    "attachment; filename=\"" + info[1] + "\"");
            return;
        }
        error(req, out, 404, "not found");
    }

    /**
     * wait の検証 (Python版 parse_wait_seconds と同一)。空は待ちなし。
     * 非数値・負数・非有限は黙って0にせず拒否する。上限超は丸める。
     */
    static double parseWaitSeconds(String value) {
        if (value == null || value.isEmpty()) return 0;
        String t = value.trim();
        if (!t.matches("[+-]?(\\d+(\\.\\d*)?|\\.\\d+)([eE][+-]?\\d+)?")) {
            throw new IllegalArgumentException("invalid wait seconds");
        }
        double wait = Double.parseDouble(t);
        if (Double.isNaN(wait) || Double.isInfinite(wait) || wait < 0) {
            throw new IllegalArgumentException("invalid wait seconds");
        }
        return Math.min(wait, BridgeStore.MAX_WAIT_SECONDS);
    }

    private void list(Request req, OutputStream out, String kind) throws IOException {
        String after = req.query.get("after");
        double wait;
        BridgeStore.ListResult result;
        try {
            // 不正な after/wait は全件返却・待ちなしに落とさず 400
            wait = parseWaitSeconds(req.query.get("wait"));
            result = store.listAfter(kind, after);
        } catch (IllegalArgumentException e) {
            error(req, out, 400, e.getMessage());
            return;
        }
        if (wait > 0 && after != null && result.items.isEmpty() && running) {
            long deadline = System.currentTimeMillis() + (long) (wait * 1000);
            // 追加通知で起きる (ポーリングしない)。停止時は shutdown が
            // 接続を閉じるため、応答書き込みで失敗して終わる。
            result = store.waitAfter(kind, after, deadline);
        }
        StringBuilder sb = new StringBuilder();
        sb.append("{\"").append(kind).append("\":[");
        List<BridgeStore.Item> items = result.items;
        for (int i = 0; i < items.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(BridgeStore.publicJson(kind, items.get(i)));
        }
        sb.append("],\"latest_id\":")
          .append(BridgeStore.jsonString(result.latestId)).append('}');
        json(req, out, 200, sb.toString());
    }

    private void doPost(Request req, OutputStream out) throws IOException {
        try {
            if ("/voice_bridge/utterance".equals(req.path)) {
                Multipart mp = parseMultipart(req.body,
                        req.headers.getOrDefault("content-type", ""), false);
                double seconds = 0;
                try {
                    seconds = Double.parseDouble(mp.fields.getOrDefault("seconds", "0"));
                } catch (NumberFormatException ignored) { }
                seconds = BridgeStore.sanitizeSeconds(seconds);
                String userId = mp.fields.get("user_id");
                if (userId != null && !userId.isEmpty()
                        && !BridgeStore.isValidUserId(userId)) {
                    error(req, out, 400, "invalid user_id");
                    return;
                }
                BridgeStore.Item item = store.addUtterance(
                        mp.fileBytes, mp.fields.getOrDefault("name", ""),
                        seconds, userId, mp.fields.get("client_id"),
                        idempotencyKey(req, mp.fields.get("idempotency_key")),
                        mp.filename);
                json(req, out, 200, "{\"id\":"
                        + BridgeStore.jsonString(String.valueOf(item.id))
                        + ",\"created_at\":" + BridgeStore.jsonString(item.createdAt)
                        + ",\"filename\":" + BridgeStore.jsonString(item.filename)
                        + ",\"content_type\":"
                        + BridgeStore.jsonString(item.contentType) + "}");
            } else if ("/voice_bridge/reply".equals(req.path)) {
                // delivery=text は file なし (端末内 chibi 合成用)。
                // それ以外は従来どおり file 必須。HA統合 0.1.2 と同一契約で、
                // text を受け付けられない旧版ではワーカーが audio へ
                // フォールバックする。
                Multipart mp = parseMultipart(req.body,
                        req.headers.getOrDefault("content-type", ""), true);
                String inReplyTo = mp.fields.get("in_reply_to");
                if (inReplyTo != null && inReplyTo.isEmpty()) inReplyTo = null;
                String key = idempotencyKey(req,
                        mp.fields.get("idempotency_key"));
                BridgeStore.Item item;
                if ("text".equals(mp.fields.get("delivery"))
                        && mp.fileBytes.length == 0) {
                    item = store.addReplyText(
                            mp.fields.getOrDefault("text", ""), inReplyTo,
                            mp.fields.get("client_id"), key);
                } else if (mp.fileBytes.length == 0) {
                    error(req, out, 400, "missing file field");
                    return;
                } else {
                    item = store.addReply(
                            mp.fileBytes, mp.fields.getOrDefault("text", ""),
                            inReplyTo, mp.filename, mp.fields.get("client_id"),
                            key);
                }
                json(req, out, 200, "{\"id\":"
                        + BridgeStore.jsonString(String.valueOf(item.id))
                        + ",\"created_at\":" + BridgeStore.jsonString(item.createdAt)
                        + ",\"filename\":" + (item.filename == null
                                ? "null"
                                : BridgeStore.jsonString(item.filename))
                        + ",\"content_type\":"
                        + BridgeStore.jsonString(item.contentType)
                        + ",\"delivery\":" + BridgeStore.jsonString(
                                "text".equals(item.delivery)
                                        ? "text" : "audio") + "}");
            } else if ("/voice_bridge/event".equals(req.path)) {
                // 本文長は読み取り時点で MAX_EVENT_BODY_BYTES 以下に
                // 絞られている (maxBodyBytesFor)。ここでは再判定しない。
                String body = new String(req.body, StandardCharsets.UTF_8);
                EventPayload ev = parseEvent(body);
                if (ev == null) {
                    error(req, out, 400, "invalid json");
                    return;
                }
                if (ev.type == null || ev.type.isEmpty()) {
                    error(req, out, 400, "type is required");
                    return;
                }
                String type = ev.type.length() > 100
                        ? ev.type.substring(0, 100) : ev.type;
                BridgeStore.Item item = store.addEvent(
                        type, ev.payloadJson, ev.clientId, ev.userIds,
                        idempotencyKey(req, ev.idempotencyKey));
                json(req, out, 200, "{\"id\":"
                        + BridgeStore.jsonString(String.valueOf(item.id))
                        + ",\"created_at\":" + BridgeStore.jsonString(item.createdAt) + "}");
            } else {
                error(req, out, 404, "not found");
            }
        } catch (BridgeStore.StorageException e) {
            error(req, out, 400, e.getMessage());
        }
    }

    /**
     * 冪等キーを解決する。ワーカーは Idempotency-Key ヘッダーと
     * idempotency_key フィールドの両方に同じ値を送る。片方だけでも
     * 受け付け、両方あって食い違う場合は曖昧なので 400 にする。
     * client_id との食い違い・形式不正 (1〜128文字の
     * [A-Za-z0-9._~:-] 以外) はストア側で 400 にする
     * (HA統合・Python版relayと同一契約)。同じキーの再送はストアが
     * 既存項目を返し、二重保存・二重再生しない。空は無し扱い。
     */
    static String idempotencyKey(Request req, String fieldValue)
            throws BridgeStore.StorageException {
        String header = req.headers.get("idempotency-key");
        String field = fieldValue == null || fieldValue.isEmpty()
                ? null : fieldValue;
        String head = header == null || header.isEmpty() ? null : header;
        if (field != null && head != null && !field.equals(head)) {
            throw new BridgeStore.StorageException(
                    "idempotency key mismatch");
        }
        return field != null ? field : head;
    }

    // -- multipart (bridge_server.py parse_multipart と同一仕様) --------
    static class Multipart {
        Map<String, String> fields = new HashMap<>();
        byte[] fileBytes = new byte[0];
        String filename;
        boolean fileSeen = false;
    }

    private static final Pattern BOUNDARY_PATTERN =
            Pattern.compile("boundary=([^;]+)");
    private static final Pattern NAME_PATTERN =
            Pattern.compile("(?:^|;)\\s*name=\"([^\"]*)\"");
    private static final Pattern FILENAME_PATTERN =
            Pattern.compile("filename=\"([^\"]*)\"");

    static Multipart parseMultipart(byte[] body, String contentType,
                                    boolean allowMissingFile)
            throws BridgeStore.StorageException {
        Matcher bm = BOUNDARY_PATTERN.matcher(contentType == null ? "" : contentType);
        if (!bm.find()) {
            throw new BridgeStore.StorageException("multipart の boundary がありません");
        }
        String boundary = bm.group(1).trim().replaceAll("^\"|\"$", "");
        // RFC 2046: boundary は 1〜70 文字。長い boundary は分割探索の
        // 計算量を増やすため受けない。
        if (boundary.isEmpty() || boundary.length() > 70
                || boundary.contains("\r") || boundary.contains("\n")) {
            throw new BridgeStore.StorageException("multipart の boundary が不正です");
        }
        byte[] delimiter = ("--" + boundary).getBytes(StandardCharsets.ISO_8859_1);
        // 区切りは行頭の --boundary のみ。CRLF を区切り側に含めることで
        // payload 末尾を一切剥がさない (旧実装はファイル末尾の "--" を
        // 終端と誤認して2バイト切り詰めていた)。Python版と同一方式。
        byte[] crlfDelimiter = new byte[delimiter.length + 2];
        crlfDelimiter[0] = '\r';
        crlfDelimiter[1] = '\n';
        System.arraycopy(delimiter, 0, crlfDelimiter, 2, delimiter.length);
        if (!startsWithAt(body, 0, body.length,
                new String(delimiter, StandardCharsets.ISO_8859_1))) {
            throw new BridgeStore.StorageException("multipart の形式が不正です");
        }
        Multipart mp = new Multipart();
        // 本文全体をコピーせず、区切り位置の範囲で処理する
        // (11MB本文 x 同時接続でメモリを圧迫しないため)。
        // コピーするのは file ペイロードと小さいフィールドだけ。
        int pos = delimiter.length;
        int partCount = 0;
        while (true) {
            int idx = indexOf(body, crlfDelimiter, pos, body.length);
            int partEnd = idx < 0 ? body.length : idx;
            if (++partCount > MAX_MULTIPART_PARTS + 1) {
                throw new BridgeStore.StorageException(
                        "too many multipart parts");
            }
            parseMultipartPart(body, pos, partEnd, mp);
            if (idx < 0) break;
            pos = idx + crlfDelimiter.length;
        }
        if (!allowMissingFile
                && (!mp.fileSeen || mp.fileBytes.length == 0)) {
            throw new BridgeStore.StorageException("missing file field");
        }
        return mp;
    }

    private static void parseMultipartPart(byte[] body, int start, int end,
                                           Multipart mp)
            throws BridgeStore.StorageException {
        if (end <= start) return;
        // 終端 (--boundary--) 以降はエピローグとして無視する
        if (startsWithAt(body, start, end, "--")) return;
        // transport padding (空白/タブ) を許容してから CRLF を剥がす
        while (start < end && (body[start] == ' ' || body[start] == '\t')) {
            start++;
        }
        if (startsWithAt(body, start, end, "\r\n")) start += 2;
        if (end <= start) return;
        int sep = indexOf(body, "\r\n\r\n".getBytes(StandardCharsets.ISO_8859_1),
                start, end);
        if (sep < 0) return;
        // パートヘッダーは小さいはず。巨大なものは受けない。
        if (sep - start > 8192) {
            throw new BridgeStore.StorageException(
                    "multipart のヘッダーが大きすぎます");
        }
        String headers = new String(body, start, sep - start,
                StandardCharsets.UTF_8);
        Matcher nm = NAME_PATTERN.matcher(headers);
        if (!nm.find()) return;
        String name = nm.group(1);
        if (name.length() > 100) return;
        int payloadStart = sep + 4;
        if ("file".equals(name)) {
            if (mp.fileSeen) {
                throw new BridgeStore.StorageException("multiple file fields");
            }
            mp.fileSeen = true;
            Matcher fm = FILENAME_PATTERN.matcher(headers);
            mp.filename = fm.find() ? fm.group(1) : null;
            if (mp.filename != null && mp.filename.length() > 255) {
                mp.filename = mp.filename.substring(0, 255);
            }
            byte[] payload = new byte[end - payloadStart];
            System.arraycopy(body, payloadStart, payload, 0, payload.length);
            mp.fileBytes = payload;
        } else {
            // フィールド値は上限までしか使わないので、文字列化の前に切る
            int len = Math.min(end - payloadStart, 8192);
            String value = new String(body, payloadStart, len,
                    StandardCharsets.UTF_8);
            mp.fields.put(name, value.length() > 2000
                    ? value.substring(0, 2000) : value);
        }
    }

    private static boolean startsWithAt(byte[] d, int start, int end,
                                        String prefix) {
        if (end - start < prefix.length()) return false;
        for (int i = 0; i < prefix.length(); i++) {
            if (d[start + i] != (byte) prefix.charAt(i)) return false;
        }
        return true;
    }

    private static int indexOf(byte[] hay, byte[] needle, int from, int to) {
        outer:
        for (int i = from; i + needle.length <= to; i++) {
            for (int j = 0; j < needle.length; j++) {
                if (hay[i + j] != needle[j]) continue outer;
            }
            return i;
        }
        return -1;
    }

    // -- event JSON -----------------------------------------------------
    static class EventPayload {
        String type;
        String payloadJson; // type/client_id/idempotency_key を除いた残り
        String clientId;
        String idempotencyKey;
        java.util.List<String> userIds;
    }

    /**
     * {"type": "...", ...} を分解する。payload は Python版と同じく
     * type 以外のメンバーだけのJSON。オブジェクトでなければ null。
     */
    static EventPayload parseEvent(String body) {
        JsonScanner s = new JsonScanner(body);
        s.skipWs();
        if (!s.consume('{')) return null;
        EventPayload ev = new EventPayload();
        StringBuilder rest = new StringBuilder();
        s.skipWs();
        if (s.consume('}')) {
            s.skipWs();
            return s.atEnd() ? ev : null;
        }
        while (true) {
            s.skipWs();
            String key = s.parseString();
            if (key == null) return null;
            s.skipWs();
            if (!s.consume(':')) return null;
            s.skipWs();
            int valueStart = s.pos;
            if (!s.skipValue()) return null;
            String rawValue = body.substring(valueStart, s.pos);
            if ("type".equals(key)) {
                JsonScanner vs = new JsonScanner(rawValue);
                ev.type = vs.parseString();
                if (ev.type == null) return null; // 文字列でない type は不正扱い
            } else if ("client_id".equals(key)
                    || "idempotency_key".equals(key)) {
                // 冪等性キーは payload に残さない (client_id はPython版と同一)。
                // 文字列か整数だけ受け、それ以外 (小数・bool・
                // オブジェクト等) は不正扱い (Python版は数値キーを
                // int のみ文字列化し、小数は400にする)。
                JsonScanner vs = new JsonScanner(rawValue);
                String v = vs.parseString();
                if (v == null && rawValue.matches("-?\\d+")) {
                    // Python の int 文字列化に合わせ先行ゼロを落とす
                    // ("00123" -> "123"、"-0" -> "0")。
                    boolean neg = rawValue.startsWith("-");
                    String digits = neg ? rawValue.substring(1) : rawValue;
                    int i = 0;
                    while (i < digits.length() - 1
                            && digits.charAt(i) == '0') i++;
                    digits = digits.substring(i);
                    v = neg && !"0".equals(digits) ? "-" + digits : digits;
                } else if (v == null && !"null".equals(rawValue)) {
                    return null;
                }
                if ("client_id".equals(key)) {
                    ev.clientId = v;
                } else {
                    ev.idempotencyKey = v;
                }
            } else {
                if ("user_ids".equals(key) || "user_id".equals(key)) {
                    // 公開項目 user_ids へも出すため取り出す
                    // (payload 側にも元のまま残す)
                    java.util.List<String> ids = parseIdValues(rawValue);
                    if (ids != null) {
                        if (ev.userIds == null) {
                            ev.userIds = new java.util.ArrayList<>();
                        }
                        ev.userIds.addAll(ids);
                    }
                }
                if (rest.length() > 0) rest.append(',');
                rest.append(BridgeStore.jsonString(key)).append(':').append(rawValue);
            }
            s.skipWs();
            if (s.consume(',')) continue;
            if (s.consume('}')) break;
            return null;
        }
        s.skipWs();
        if (!s.atEnd()) return null;
        ev.payloadJson = rest.length() > 0 ? "{" + rest + "}" : null;
        return ev;
    }

    /** user_id (単体) / user_ids (配列) の生JSONからID文字列を取り出す。
     *  文字列・数値の要素だけ拾い、それ以外は無視する。 */
    private static java.util.List<String> parseIdValues(String raw) {
        JsonScanner s = new JsonScanner(raw);
        java.util.List<String> out = new java.util.ArrayList<>();
        s.skipWs();
        if (s.consume('[')) {
            s.skipWs();
            if (s.consume(']')) return out;
            while (true) {
                s.skipWs();
                String v = s.parseString();
                if (v != null) {
                    out.add(v);
                } else {
                    int start = s.pos;
                    if (!s.skipValue()) return null;
                    String lit = raw.substring(start, s.pos).trim();
                    if (lit.matches("\\d+")) out.add(lit);
                }
                if (out.size() > 512) break;
                s.skipWs();
                if (s.consume(',')) continue;
                if (s.consume(']')) break;
                return null;
            }
            return out;
        }
        String v = s.parseString();
        if (v != null) {
            out.add(v);
            return out;
        }
        if (raw.trim().matches("\\d+")) {
            out.add(raw.trim());
            return out;
        }
        return null;
    }

    /** 最小JSONスキャナ (文字列・数値・真偽・null・配列・オブジェクト)。 */
    static class JsonScanner {
        final String s;
        int pos;
        JsonScanner(String s) { this.s = s == null ? "" : s; }
        boolean atEnd() { return pos >= s.length(); }
        void skipWs() {
            while (pos < s.length() && " \t\n\r".indexOf(s.charAt(pos)) >= 0) pos++;
        }
        boolean consume(char c) {
            if (pos < s.length() && s.charAt(pos) == c) { pos++; return true; }
            return false;
        }
        String parseString() {
            if (!consume('"')) return null;
            StringBuilder sb = new StringBuilder();
            while (pos < s.length()) {
                char c = s.charAt(pos++);
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (pos >= s.length()) return null;
                    char e = s.charAt(pos++);
                    switch (e) {
                        case '"': sb.append('"'); break;
                        case '\\': sb.append('\\'); break;
                        case '/': sb.append('/'); break;
                        case 'b': sb.append('\b'); break;
                        case 'f': sb.append('\f'); break;
                        case 'n': sb.append('\n'); break;
                        case 'r': sb.append('\r'); break;
                        case 't': sb.append('\t'); break;
                        case 'u':
                            if (pos + 4 > s.length()) return null;
                            try {
                                sb.append((char) Integer.parseInt(
                                        s.substring(pos, pos + 4), 16));
                            } catch (NumberFormatException ex) {
                                return null;
                            }
                            pos += 4;
                            break;
                        default: return null;
                    }
                } else if (c < 0x20) {
                    // 生の制御文字を含む文字列は不正JSON。payload として
                    // 保存すると一覧応答のJSONまで壊れるため弾く。
                    return null;
                } else {
                    sb.append(c);
                }
            }
            return null;
        }
        boolean skipValue() {
            return skipValue(0);
        }

        boolean skipValue(int depth) {
            if (depth > 64) return false; // 深いネストJSON対策
            skipWs();
            if (pos >= s.length()) return false;
            char c = s.charAt(pos);
            if (c == '"') return parseString() != null;
            if (c == '{' || c == '[') {
                char close = c == '{' ? '}' : ']';
                pos++;
                skipWs();
                if (consume(close)) return true;
                while (true) {
                    if (c == '{') {
                        skipWs();
                        if (parseString() == null) return false;
                        skipWs();
                        if (!consume(':')) return false;
                    }
                    if (!skipValue(depth + 1)) return false;
                    skipWs();
                    if (consume(',')) continue;
                    if (consume(close)) return true;
                    return false;
                }
            }
            int start = pos;
            while (pos < s.length()
                    && ",}] \t\n\r".indexOf(s.charAt(pos)) < 0) pos++;
            String lit = s.substring(start, pos);
            return lit.equals("true") || lit.equals("false") || lit.equals("null")
                    || lit.matches("-?\\d+(\\.\\d+)?([eE][+-]?\\d+)?");
        }
    }
}
