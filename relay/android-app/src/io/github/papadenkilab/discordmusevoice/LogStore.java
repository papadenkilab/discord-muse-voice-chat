package io.github.papadenkilab.discordmusevoice;

import android.util.Log;

import java.text.SimpleDateFormat;
import java.util.ArrayDeque;
import java.util.Date;
import java.util.Locale;

/** 画面表示用ログ (直近500行)。トークン類はここへ出さないこと。
 * 呼び出し側でもユーザー名・ID・返答文・IPを出さない方針だが、
 * 念のため長い数字列 (Snowflake等) とIPv4/IPv6アドレスはここで伏せる。 */
public final class LogStore {
    private static final int MAX_LINES = 500;
    private static final ArrayDeque<String> LINES = new ArrayDeque<>();
    private static long version = 0;
    private static String startupInfo = "";

    private LogStore() { }

    public static synchronized void add(String line) {
        line = redact(line == null ? "" : line);
        String ts = new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date());
        LINES.addLast(ts + " " + line);
        while (LINES.size() > MAX_LINES) LINES.removeFirst();
        version++;
        Log.i("VoiceRelay", line);
    }

    // IPv6: 全表記 / :: 圧縮 / IPv4埋め込み / ゾーンID付き。
    // 時刻 (12:34:56) 等の短いコロン列は対象にしない
    // (:: を含むか、グループ数が十分なものだけ)。
    // IPv4埋め込みは :: の前後にグループを挟む形
    // (::ffff:0:192.0.2.1 / 64:ff9b::192.0.2.1 等) も対象にする。
    private static final String IPV6_RE =
            "(?i)(?:(?:\\b[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,5}::|::)"
            + "(?:[0-9a-f]{1,4}:){0,5}(?:\\d{1,3}\\.){3}\\d{1,3}"
            + "|\\b[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){7}"
            + "|\\b(?:[0-9a-f]{1,4}:){1,7}:(?:\\d{1,3}\\.){3}\\d{1,3}"
            + "|\\b(?:[0-9a-f]{1,4}:){1,7}:(?:[0-9a-f]{1,4}"
            + "(?::[0-9a-f]{1,4}){0,6})?"
            + "|::(?:ffff:(?:\\d{1,3}\\.){3}\\d{1,3}"
            + "|[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?"
            + "|\\b(?:[0-9a-f]{1,4}:){6}(?:\\d{1,3}\\.){3}\\d{1,3})"
            + "(?:%[0-9A-Za-z._-]+)?(?![0-9A-Za-z_:])";

    static String redact(String line) {
        String s = line.replaceAll("(?i)Bearer\\s+\\S+", "Bearer <redacted>");
        s = s.replaceAll(IPV6_RE, "<ip>");
        s = s.replaceAll("\\b\\d{15,}\\b", "<id>");
        s = s.replaceAll("\\b\\d{1,3}(\\.\\d{1,3}){3}\\b", "<ip>");
        return s;
    }

    public static synchronized long version() {
        return version;
    }

    public static synchronized String text() {
        StringBuilder sb = new StringBuilder();
        for (String line : LINES) sb.append(line).append('\n');
        return sb.toString();
    }

    /** 起動時のIPアドレス等。画面ログでは伏せるが、出力ファイルには含める。
     *  トークン等の機密はここへ入れないこと。 */
    public static synchronized void setStartupInfo(String info) {
        startupInfo = info == null ? "" : info;
    }

    /** ファイル保存・共有用のログ全文。起動時IPを含む。 */
    public static synchronized String exportText() {
        StringBuilder sb = new StringBuilder();
        sb.append("Discord Voice Relay ログ\n");
        if (!startupInfo.isEmpty()) sb.append(startupInfo).append('\n');
        sb.append("---\n");
        for (String line : LINES) sb.append(line).append('\n');
        return sb.toString();
    }

    public static synchronized void clear() {
        LINES.clear();
        version++;
    }
}
