package io.github.papadenkilab.discordmusevoice;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Base64;

import javax.net.ssl.SNIHostName;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/**
 * RFC 6455 WebSocket クライアント (Discord Gateway / Voice Gateway 用)。
 * 外部依存を持ち込まないための最小実装。テキスト/バイナリ、断片化、
 * ping/pong、close に対応する。permessage-deflate は要求しない
 * (Discord は圧縮なしでも受け付ける)。
 *
 * 接続先は wss のみ、かつ Discord のホスト (discord.gg / discord.com /
 * discord.media / discordapp.com とそのサブドメイン) のみ許可する。
 * resume_gateway_url や voice endpoint はサーバー応答由来の文字列で、
 * そのまま繋ぐと Botトークンを第三者サーバーへ送る・平文 ws へ
 * 落とす経路になるため、ここで検証して fail-close する。
 *
 * 送信は有界キュー + 専用スレッドで行う。呼び出し側が状態ロックを
 * 保持したままネットワーク書き込みで固まらないため (Java の
 * ブロッキングソケットには書き込みタイムアウトが無い)。
 *
 * 接続全体に期限がある: connect(timeoutMs) の期限は TCP接続・TLS・
 * WebSocketハンドシェイクだけでなく、最初のデータフレーム
 * (Gateway / Voice Gateway の HELLO) が届くまでを含む。各読み取りの
 * SoTimeout だけだと、1バイトずつ垂らす相手や HELLO を送らない相手に
 * 無期限に掴まれるため、期限でソケットを閉じる watchdog を置く。
 * 最初のフレーム以降の無応答は heartbeat ACK 監視 (呼び出し側) が見る。
 */
final class WsClient {
    interface Listener {
        void onText(String text);
        void onBinary(byte[] data);
        /** code は close フレームのコード。異常切断時は 1006。 */
        void onClose(int code, String reason);
    }

    private static final int MAX_MESSAGE_BYTES = 16 * 1024 * 1024;
    private static final int MAX_HANDSHAKE_LINE_BYTES = 8192;
    private static final int MAX_HANDSHAKE_HEADERS = 100;
    private static final int MAX_HANDSHAKE_TOTAL_BYTES = 64 * 1024;
    /** 送信キューの上限 (フレーム数 / 合計バイト)。溢れたら切断する。 */
    private static final int MAX_QUEUED_FRAMES = 128;
    private static final int MAX_QUEUED_BYTES = 4 * 1024 * 1024;
    private static final String[] ALLOWED_HOST_SUFFIXES = {
            "discord.gg", "discord.com", "discord.media", "discordapp.com",
    };
    private static final String GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

    private final Listener listener;
    private final SecureRandom random = new SecureRandom();
    /** フレーム書き込みの直列化。close 側は tryLock で待たない。 */
    private final java.util.concurrent.locks.ReentrantLock sendLock =
            new java.util.concurrent.locks.ReentrantLock();

    private Socket socket;
    private InputStream in;
    private OutputStream out;
    private final java.util.concurrent.atomic.AtomicBoolean closed =
            new java.util.concurrent.atomic.AtomicBoolean(false);
    private final java.util.concurrent.atomic.AtomicBoolean closeNotified =
            new java.util.concurrent.atomic.AtomicBoolean(false);
    private final java.util.concurrent.BlockingQueue<byte[]> sendQueue =
            new java.util.concurrent.ArrayBlockingQueue<>(MAX_QUEUED_FRAMES);
    private final java.util.concurrent.atomic.AtomicInteger queuedBytes =
            new java.util.concurrent.atomic.AtomicInteger(0);
    /** 最初のデータフレーム (HELLO) を受信したか。接続期限 watchdog 用。 */
    private final java.util.concurrent.atomic.AtomicBoolean firstMessageReceived =
            new java.util.concurrent.atomic.AtomicBoolean(false);

    WsClient(Listener listener) {
        this.listener = listener;
    }

    /**
     * 接続先URLを検証する。wss 必須、Discord ホストのみ、userinfo /
     * fragment 不可、パスは "/" か "/<数字>" のみ (クエリは可)。不正なら例外。
     * テスト用に分離。
     */
    static URI validateDiscordWsUrl(String url) throws IOException {
        if (url == null || url.isEmpty() || url.length() > 2048) {
            throw new IOException("invalid websocket url");
        }
        URI uri;
        try {
            uri = URI.create(url);
        } catch (IllegalArgumentException e) {
            throw new IOException("invalid websocket url");
        }
        if (!"wss".equalsIgnoreCase(uri.getScheme())) {
            // 平文 ws は受けない (トークンが平文で流れるため)
            throw new IOException("websocket scheme must be wss");
        }
        if (uri.getUserInfo() != null || uri.getFragment() != null) {
            throw new IOException("invalid websocket url");
        }
        String host = uri.getHost();
        if (host == null || !isAllowedDiscordHost(host)) {
            throw new IOException("websocket host is not a Discord host");
        }
        int port = uri.getPort();
        if (port != -1 && (port < 1 || port > 65535)) {
            throw new IOException("invalid websocket port");
        }
        String path = uri.getRawPath();
        // Voice Gateway の endpoint は "host:port/<channel_id>" 形式で
        // パスにチャンネルIDが入る。落とすと 404 になるため、
        // 数字のみのパス (末尾スラッシュ可) だけ許可する。
        if (path != null && !path.isEmpty() && !"/".equals(path)
                && !path.matches("/[0-9]+/?")) {
            throw new IOException("invalid websocket path");
        }
        return uri;
    }

    static boolean isAllowedDiscordHost(String host) {
        String h = host.toLowerCase(java.util.Locale.US);
        if (h.endsWith(".")) h = h.substring(0, h.length() - 1);
        for (String suffix : ALLOWED_HOST_SUFFIXES) {
            if (h.equals(suffix) || h.endsWith("." + suffix)) return true;
        }
        return false;
    }

    /** 期限までの残りms (過ぎていれば0以下)。テスト用に分離。 */
    static long remainingMs(long deadlineMs, long nowMs) {
        return deadlineMs - nowMs;
    }

    /**
     * ハンドシェイクまで同期的に行い、送受信スレッドを開始する。
     * timeoutMs は接続全体の期限で、最初のデータフレーム (HELLO)
     * 受信まで含む。期限を過ぎたら watchdog がソケットを閉じ、
     * ハンドシェイク中なら例外、接続後なら onClose(1006) になる。
     */
    void connect(String url, int timeoutMs) throws IOException {
        if (timeoutMs <= 0) {
            throw new IOException("invalid websocket timeout");
        }
        URI uri = validateDiscordWsUrl(url);
        String host = uri.getHost();
        int port = uri.getPort() >= 0 ? uri.getPort() : 443;
        String path = uri.getRawPath();
        if (path == null || path.isEmpty()) path = "/";
        if (uri.getRawQuery() != null) path += "?" + uri.getRawQuery();

        final long deadlineMs = System.currentTimeMillis() + timeoutMs;
        Socket raw = new Socket();
        // 接続全体期限の watchdog。TLSハンドシェイク・WSハンドシェイクの
        // 読み書きや HELLO 待ちで固まっても、期限でソケットを閉じて
        // ブロッキング呼び出しを解除する。最初のデータフレームが
        // 届くか、切断されれば何もしない。
        Thread watchdog = new Thread(new Runnable() {
            @Override public void run() {
                try {
                    Thread.sleep(timeoutMs);
                } catch (InterruptedException e) {
                    return;
                }
                if (!firstMessageReceived.get() && !closed.get()) {
                    closed.set(true);
                    closeSocket();
                    notifyClose(1006, "connect/hello timeout");
                }
            }
        }, "ws-connect-watchdog");
        watchdog.setDaemon(true);
        watchdog.start();
        try {
            long remaining = remainingMs(deadlineMs,
                    System.currentTimeMillis());
            if (remaining <= 0) {
                throw new IOException("websocket connect timeout");
            }
            raw.connect(new InetSocketAddress(host, port),
                    (int) Math.min(remaining, timeoutMs));
            raw.setTcpNoDelay(true);
            SSLSocketFactory factory =
                    (SSLSocketFactory) SSLSocketFactory.getDefault();
            SSLSocket ssl = (SSLSocket) factory.createSocket(raw, host, port, true);
            socket = ssl;
            SSLParameters params = ssl.getSSLParameters();
            params.setServerNames(java.util.Collections.singletonList(
                    new SNIHostName(host)));
            params.setEndpointIdentificationAlgorithm("HTTPS");
            // 古い TLS を使わない (対応する範囲で 1.2 以上に絞る)
            java.util.List<String> protocols = new java.util.ArrayList<>();
            for (String proto : ssl.getSupportedProtocols()) {
                if ("TLSv1.2".equals(proto) || "TLSv1.3".equals(proto)) {
                    protocols.add(proto);
                }
            }
            if (!protocols.isEmpty()) {
                params.setProtocols(
                        protocols.toArray(new String[0]));
            }
            ssl.setSSLParameters(params);
            long tlsRemaining = remainingMs(deadlineMs,
                    System.currentTimeMillis());
            if (tlsRemaining <= 0) {
                throw new IOException("websocket connect timeout");
            }
            ssl.setSoTimeout((int) Math.min(tlsRemaining, timeoutMs));
            ssl.startHandshake();
            long hsRemaining = remainingMs(deadlineMs,
                    System.currentTimeMillis());
            if (hsRemaining <= 0) {
                throw new IOException("websocket connect timeout");
            }
            socket.setSoTimeout((int) Math.min(hsRemaining, timeoutMs));
            in = new BufferedInputStream(socket.getInputStream(), 64 * 1024);
            out = socket.getOutputStream();

            byte[] keyBytes = new byte[16];
            random.nextBytes(keyBytes);
            String key = Base64.getEncoder().encodeToString(keyBytes);
            String request = "GET " + path + " HTTP/1.1\r\n"
                    + "Host: " + host
                    + (uri.getPort() >= 0 ? ":" + port : "") + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + key + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + "User-Agent: DiscordVoiceRelay (Android)\r\n"
                    + "\r\n";
            out.write(request.getBytes(StandardCharsets.US_ASCII));
            out.flush();

            String statusLine = readLine(in);
            if (statusLine == null
                    || !(statusLine.startsWith("HTTP/1.1 101")
                            || statusLine.startsWith("HTTP/1.0 101"))) {
                throw new IOException("WebSocket upgrade failed: "
                        + (statusLine == null ? "(no response)"
                                : statusLine.substring(0,
                                        Math.min(statusLine.length(), 80))));
            }
            String accept = null;
            String line;
            int headerCount = 0;
            int headerBytes = 0;
            while ((line = readLine(in)) != null && !line.isEmpty()) {
                if (++headerCount > MAX_HANDSHAKE_HEADERS
                        || (headerBytes += line.length())
                                > MAX_HANDSHAKE_TOTAL_BYTES) {
                    throw new IOException("websocket handshake headers too large");
                }
                int colon = line.indexOf(':');
                if (colon > 0 && line.substring(0, colon).trim()
                        .equalsIgnoreCase("Sec-WebSocket-Accept")) {
                    accept = line.substring(colon + 1).trim();
                }
            }
            String expected = acceptKey(key);
            if (!expected.equals(accept)) {
                throw new IOException("WebSocket accept key mismatch");
            }
            if (remainingMs(deadlineMs, System.currentTimeMillis()) <= 0) {
                throw new IOException("websocket connect timeout");
            }
            // 以降の読み取りは無期限だが、HELLO (最初のデータフレーム)
            // が期限内に来なければ watchdog が閉じる。
            socket.setSoTimeout(0);
        } catch (IOException | RuntimeException e) {
            // ハンドシェイク失敗でソケットを漏らさない
            // (再接続ループで FD が尽きるため)
            closed.set(true);
            try { raw.close(); } catch (Exception ignored) { }
            if (socket != null && socket != raw) {
                try { socket.close(); } catch (Exception ignored) { }
            }
            throw e;
        }

        Thread writer = new Thread(new Runnable() {
            @Override public void run() { writeLoop(); }
        }, "ws-writer");
        writer.setDaemon(true);
        writer.start();
        Thread reader = new Thread(new Runnable() {
            @Override public void run() { readLoop(); }
        }, "ws-reader");
        reader.setDaemon(true);
        reader.start();
    }

    /** 送信キューを順に書き出す。失敗したら切断として通知する。 */
    private void writeLoop() {
        try {
            while (!closed.get()) {
                byte[] frame = sendQueue.poll(
                        1, java.util.concurrent.TimeUnit.SECONDS);
                if (frame == null) continue;
                queuedBytes.addAndGet(-frame.length);
                sendLock.lock();
                try {
                    if (out == null) return;
                    out.write(frame);
                    out.flush();
                } finally {
                    sendLock.unlock();
                }
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (Exception e) {
            if (!closed.get()) {
                closed.set(true);
                closeSocket();
                notifyClose(1006, "send failed");
            }
        }
    }

    private static byte[] sha1(String text) throws IOException {
        try {
            return MessageDigest.getInstance("SHA-1")
                    .digest(text.getBytes(StandardCharsets.US_ASCII));
        } catch (Exception e) {
            throw new IOException(e);
        }
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int prev = -1;
        int c;
        while ((c = in.read()) >= 0) {
            if (prev == '\r' && c == '\n') {
                byte[] bytes = buf.toByteArray();
                return new String(bytes, 0, bytes.length - 1,
                        StandardCharsets.US_ASCII);
            }
            buf.write(c);
            prev = c;
            if (buf.size() > MAX_HANDSHAKE_LINE_BYTES) throw new IOException("header too long");
        }
        return buf.size() == 0 ? null
                : new String(buf.toByteArray(), StandardCharsets.US_ASCII);
    }

    void sendText(String text) throws IOException {
        sendFrame(0x1, text.getBytes(StandardCharsets.UTF_8));
    }

    void sendBinary(byte[] data) throws IOException {
        sendFrame(0x2, data);
    }

    /**
     * フレームを送信キューへ入れる (書き込み自体は writer スレッド)。
     * キューが溢れる場合は相手が読んでいないとみなし例外にする
     * (呼び出し側が切断する)。ロック保持中でも固まらない。
     */
    private void sendFrame(int opcode, byte[] payload) throws IOException {
        if (closed.get() || out == null) {
            throw new IOException("websocket closed");
        }
        byte[] mask = new byte[4];
        random.nextBytes(mask);
        byte[] frame = buildFrame(opcode, payload, mask);
        if (queuedBytes.addAndGet(frame.length) > MAX_QUEUED_BYTES
                || !sendQueue.offer(frame)) {
            queuedBytes.addAndGet(-frame.length);
            throw new IOException("websocket send queue full");
        }
    }

    /** クライアント→サーバーフレーム (マスク必須) を組み立てる。テスト用に分離。 */
    static byte[] buildFrame(int opcode, byte[] payload, byte[] mask) {
        ByteArrayOutputStream frame = new ByteArrayOutputStream();
        frame.write(0x80 | opcode);
        long len = payload.length;
        if (len < 126) {
            frame.write(0x80 | (int) len);
        } else if (len <= 0xFFFF) {
            frame.write(0x80 | 126);
            frame.write((int) (len >> 8) & 0xFF);
            frame.write((int) len & 0xFF);
        } else {
            frame.write(0x80 | 127);
            for (int i = 7; i >= 0; i--) {
                frame.write((int) (len >> (8 * i)) & 0xFF);
            }
        }
        frame.write(mask, 0, 4);
        for (int i = 0; i < payload.length; i++) {
            frame.write(payload[i] ^ mask[i & 3]);
        }
        return frame.toByteArray();
    }

    /** Sec-WebSocket-Accept の期待値。テスト用に分離。 */
    static String acceptKey(String key) throws IOException {
        return Base64.getEncoder().encodeToString(sha1(key + GUID));
    }

    /** close フレームを送って閉じる。onClose は一度だけ呼ばれる。
     *  writer が書き込みで固まっていても、最大500msで諦めて
     *  ソケットを閉じる (呼び出し側のロックを長時間保持しない)。 */
    void close(int code, String reason) {
        if (!closed.compareAndSet(false, true)) return;
        sendQueue.clear();
        queuedBytes.set(0);
        try {
            byte[] reasonBytes = reason == null ? new byte[0]
                    : reason.getBytes(StandardCharsets.UTF_8);
            byte[] payload = new byte[2 + Math.min(reasonBytes.length, 123)];
            payload[0] = (byte) (code >> 8);
            payload[1] = (byte) code;
            System.arraycopy(reasonBytes, 0, payload, 2, payload.length - 2);
            if (out != null && sendLock.tryLock(
                    500, java.util.concurrent.TimeUnit.MILLISECONDS)) {
                try {
                    byte[] mask = new byte[4];
                    random.nextBytes(mask);
                    out.write(buildFrame(0x8, payload, mask));
                    out.flush();
                } finally {
                    sendLock.unlock();
                }
            }
        } catch (Exception ignored) {
        }
        closeSocket();
        notifyClose(code, reason == null ? "" : reason);
    }

    private void closeSocket() {
        try {
            if (socket != null) socket.close();
        } catch (Exception ignored) {
        }
    }

    private void notifyClose(int code, String reason) {
        if (!closeNotified.compareAndSet(false, true)) return;
        try {
            listener.onClose(code, reason);
        } catch (Exception ignored) {
        }
    }

    private void readLoop() {
        int closeCode = 1006;
        String closeReason = "connection lost";
        ByteArrayOutputStream fragments = null;
        int fragmentOpcode = -1;
        try {
            while (!closed.get()) {
                int b0 = in.read();
                if (b0 < 0) break;
                int b1 = in.read();
                if (b1 < 0) break;
                boolean fin = (b0 & 0x80) != 0;
                int opcode = b0 & 0x0F;
                boolean masked = (b1 & 0x80) != 0;
                long len = b1 & 0x7F;
                // RSVビット (拡張未交渉) とサーバー側マスクは不正
                if ((b0 & 0x70) != 0) {
                    throw new IOException("websocket RSV bits set");
                }
                if (masked) {
                    throw new IOException("websocket server frame masked");
                }
                boolean control = opcode >= 0x8;
                if (control && !fin) {
                    throw new IOException("fragmented websocket control frame");
                }
                if (len == 126) {
                    len = (readByte() << 8) | readByte();
                } else if (len == 127) {
                    len = 0;
                    for (int i = 0; i < 8; i++) len = (len << 8) | readByte();
                }
                if (len < 0 || len > MAX_MESSAGE_BYTES) {
                    throw new IOException("websocket frame too large: " + len);
                }
                if (control && len > 125) {
                    throw new IOException("websocket control frame too large");
                }
                byte[] payload = readFully((int) len);
                switch (opcode) {
                    case 0x9: // ping -> pong
                        try { sendFrame(0xA, payload); } catch (Exception e) { close(1006, "pong failed"); }
                        break;
                    case 0xA: // pong
                        break;
                    case 0x8: // close
                        if (payload.length >= 2) {
                            closeCode = ((payload[0] & 0xFF) << 8) | (payload[1] & 0xFF);
                            closeReason = new String(payload, 2, payload.length - 2,
                                    StandardCharsets.UTF_8);
                        } else if (payload.length == 1) {
                            throw new IOException("invalid websocket close frame");
                        } else {
                            closeCode = 1005;
                            closeReason = "";
                        }
                        if (closeReason.length() > 256) {
                            closeReason = closeReason.substring(0, 256);
                        }
                        closed.set(true);
                        break;
                    case 0x1:
                    case 0x2:
                        if (fragments != null) {
                            throw new IOException(
                                    "websocket data frame during fragment");
                        }
                        if (fin) {
                            deliver(opcode, payload);
                        } else {
                            fragments = new ByteArrayOutputStream();
                            fragments.write(payload);
                            fragmentOpcode = opcode;
                        }
                        break;
                    case 0x0: // continuation
                        if (fragments == null) {
                            throw new IOException(
                                    "websocket continuation without start");
                        }
                        if (fragments.size() + payload.length
                                > MAX_MESSAGE_BYTES) {
                            throw new IOException("websocket message too large");
                        }
                        fragments.write(payload);
                        if (fin) {
                            deliver(fragmentOpcode, fragments.toByteArray());
                            fragments = null;
                            fragmentOpcode = -1;
                        }
                        break;
                    default:
                        throw new IOException("unknown websocket opcode " + opcode);
                }
            }
        } catch (Exception e) {
            if (!closed.get()) {
                closeReason = "connection lost: " + e.getMessage();
            }
        } finally {
            closed.set(true);
            closeSocket();
            notifyClose(closeCode, closeReason);
        }
    }

    private void deliver(int opcode, byte[] payload) {
        firstMessageReceived.set(true);
        try {
            if (opcode == 0x1) {
                listener.onText(new String(payload, StandardCharsets.UTF_8));
            } else {
                listener.onBinary(payload);
            }
        } catch (Exception ignored) {
            // リスナー側の例外で受信ループを落とさない
        }
    }

    private int readByte() throws IOException {
        int c = in.read();
        if (c < 0) throw new EOFException();
        return c;
    }

    private byte[] readFully(int len) throws IOException {
        byte[] buf = new byte[len];
        int off = 0;
        while (off < len) {
            int n = in.read(buf, off, len - off);
            if (n < 0) throw new EOFException();
            off += n;
        }
        return buf;
    }

    boolean isClosed() {
        return closed.get();
    }
}
