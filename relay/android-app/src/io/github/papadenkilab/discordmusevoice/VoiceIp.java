package io.github.papadenkilab.discordmusevoice;

/**
 * Voice Gateway READY の UDP 送信先IP検証 (純Java、テスト可能)。
 *
 * READY の ip はサーバー応答由来の文字列で、そのまま UDP を送ると
 * 任意宛先への送信経路になる。正規の Discord ボイスサーバーは
 * 公開IPで待ち受ける前提のため、IPリテラルであることに加えて
 * 公開IPでなければ拒否する。loopback / LAN (私的アドレス) /
 * リンクローカル / CGNAT / マルチキャスト / 予約・文書用アドレス /
 * 6to4・Teredo 等の遷移アドレスへは送らない。自前・モックのボイスサーバーを LAN 内に立てて
 * 繋ぐ用途はこの制限で使えない (README の既知の制限参照)。
 */
final class VoiceIp {
    private VoiceIp() { }

    /** IPリテラルかつ公開IPか。ホスト名・私的IPは false。 */
    static boolean isPublicIpLiteral(String s) {
        if (s == null || s.isEmpty() || s.length() > 45) return false;
        if (s.contains(":")) return isPublicIpv6(s);
        long v4 = parseIpv4(s);
        return v4 >= 0 && isPublicIpv4(v4);
    }

    /**
     * IPv4リテラルを 32bit 値へ。不正なら -1。
     * 先行ゼロ付き (010 等) は解釈が割れるため受けない。
     */
    static long parseIpv4(String s) {
        String[] parts = s.split("\\.", -1);
        if (parts.length != 4) return -1;
        long value = 0;
        for (String part : parts) {
            if (part.isEmpty() || part.length() > 3) return -1;
            if (part.length() > 1 && part.charAt(0) == '0') return -1;
            int octet = 0;
            for (int i = 0; i < part.length(); i++) {
                char c = part.charAt(i);
                if (c < '0' || c > '9') return -1;
                octet = octet * 10 + (c - '0');
            }
            if (octet > 255) return -1;
            value = (value << 8) | octet;
        }
        return value;
    }

    private static boolean in(long ip, long base, int prefixBits) {
        long mask = prefixBits == 0 ? 0L
                : (0xFFFFFFFFL << (32 - prefixBits)) & 0xFFFFFFFFL;
        return (ip & mask) == (base & mask);
    }

    private static long ip4(int a, int b, int c, int d) {
        return ((long) a << 24) | ((long) b << 16) | ((long) c << 8) | d;
    }

    /** 公開IPv4か (特殊用途アドレスを除く)。 */
    static boolean isPublicIpv4(long ip) {
        // 0.0.0.0/8 (未指定・自ネットワーク)、10/8・172.16/12・
        // 192.168/16 (私的)、100.64/10 (CGNAT)、127/8 (loopback)、
        // 169.254/16 (リンクローカル)、192.0.0/24・192.0.2/24・
        // 198.51.100/24・203.0.113/24 (IETF特殊・文書用)、
        // 192.88.99/24 (6to4リレー旧)、198.18/15 (ベンチマーク)、
        // 224/4 (マルチキャスト)、240/4 (予約・ブロードキャスト)
        return !in(ip, ip4(0, 0, 0, 0), 8)
                && !in(ip, ip4(10, 0, 0, 0), 8)
                && !in(ip, ip4(100, 64, 0, 0), 10)
                && !in(ip, ip4(127, 0, 0, 0), 8)
                && !in(ip, ip4(169, 254, 0, 0), 16)
                && !in(ip, ip4(172, 16, 0, 0), 12)
                && !in(ip, ip4(192, 0, 0, 0), 24)
                && !in(ip, ip4(192, 0, 2, 0), 24)
                && !in(ip, ip4(192, 88, 99, 0), 24)
                && !in(ip, ip4(192, 168, 0, 0), 16)
                && !in(ip, ip4(198, 18, 0, 0), 15)
                && !in(ip, ip4(198, 51, 100, 0), 24)
                && !in(ip, ip4(203, 0, 113, 0), 24)
                && !in(ip, ip4(224, 0, 0, 0), 4)
                && !in(ip, ip4(240, 0, 0, 0), 4);
    }

    /** 公開IPv6か。グローバルユニキャスト (2000::/3) のうち
     *  遷移・特殊用途アドレス (下記) を除き、IPv4射影は
     *  埋め込みIPv4で判定。 */
    static boolean isPublicIpv6(String s) {
        int[] groups = parseIpv6(s);
        if (groups == null) return false;
        // IPv4射影 ::ffff:a.b.c.d は埋め込みIPv4の公開判定に従う
        boolean mapped = groups[0] == 0 && groups[1] == 0 && groups[2] == 0
                && groups[3] == 0 && groups[4] == 0 && groups[5] == 0xFFFF;
        if (mapped) {
            long v4 = ((long) groups[6] << 16) | groups[7];
            return isPublicIpv4(v4);
        }
        // グローバルユニキャスト 2000::/3 以外 (loopback ::1、未指定 ::、
        // リンクローカル fe80::/10、ユニークローカル fc00::/7、
        // マルチキャスト ff00::/8 等) は全て拒否
        if ((groups[0] & 0xE000) != 0x2000) return false;
        // 2000::/3 内の遷移・特殊用途アドレスは公開サーバーの
        // 宛先ではない。埋め込みIPv4経由で私的アドレスへ到達しうる
        // 遷移方式 (6to4 / Teredo) や、到達不能な文書用・
        // ベンチマーク・識別子用アドレスへUDPを送らない。
        // - 2002::/16       6to4 (埋め込みIPv4へ中継される)
        // - 2001:0000::/32  Teredo (同上)
        // - 2001:0002::/48  ベンチマーク
        // - 2001:0005::/32  LISP EID空間
        // - 2001:0010::/28  旧ORCHID (廃止)
        // - 2001:0020::/28  ORCHIDv2 (暗号識別子、経路制御されない)
        // - 2001:0030::/28  Drone Remote ID (DETs)
        // - 2001:0db8::/32  文書用
        // - 3fff::/20       文書用
        if (groups[0] == 0x2002) return false;
        if (groups[0] == 0x2001) {
            if (groups[1] == 0x0000) return false;
            if (groups[1] == 0x0002 && groups[2] == 0) return false;
            if (groups[1] == 0x0005) return false;
            if ((groups[1] & 0xFFF0) == 0x0010) return false;
            if ((groups[1] & 0xFFF0) == 0x0020) return false;
            if ((groups[1] & 0xFFF0) == 0x0030) return false;
            if (groups[1] == 0x0DB8) return false;
        }
        if (groups[0] == 0x3FFF && (groups[1] & 0xF000) == 0) return false;
        return true;
    }

    /**
     * IPv6リテラルを 16bit x 8 へ。不正なら null。
     * "::" 圧縮と末尾の IPv4 埋め込みに対応する。ゾーンIDは受けない。
     */
    static int[] parseIpv6(String s) {
        if (s.indexOf('%') >= 0) return null;
        String text = s;
        // 末尾 IPv4 埋め込みを 2 グループへ展開する
        int lastColon = text.lastIndexOf(':');
        if (lastColon >= 0 && text.indexOf('.', lastColon) >= 0) {
            long v4 = parseIpv4(text.substring(lastColon + 1));
            if (v4 < 0) return null;
            text = text.substring(0, lastColon + 1)
                    + Long.toHexString((v4 >> 16) & 0xFFFF) + ":"
                    + Long.toHexString(v4 & 0xFFFF);
        }
        int doubleColon = text.indexOf("::");
        String head = doubleColon >= 0 ? text.substring(0, doubleColon) : text;
        String tail = doubleColon >= 0 ? text.substring(doubleColon + 2) : null;
        if (tail != null && tail.contains("::")) return null;
        java.util.List<Integer> headGroups = parseIpv6Groups(head);
        if (headGroups == null) return null;
        int[] groups = new int[8];
        if (tail == null) {
            if (headGroups.size() != 8) return null;
            for (int i = 0; i < 8; i++) groups[i] = headGroups.get(i);
            return groups;
        }
        java.util.List<Integer> tailGroups = parseIpv6Groups(tail);
        if (tailGroups == null) return null;
        int total = headGroups.size() + tailGroups.size();
        if (total > 7) return null; // "::" は1グループ以上を圧縮する
        for (int i = 0; i < headGroups.size(); i++) {
            groups[i] = headGroups.get(i);
        }
        for (int i = 0; i < tailGroups.size(); i++) {
            groups[8 - tailGroups.size() + i] = tailGroups.get(i);
        }
        return groups;
    }

    private static java.util.List<Integer> parseIpv6Groups(String text) {
        java.util.List<Integer> out = new java.util.ArrayList<>();
        if (text.isEmpty()) return out;
        for (String part : text.split(":", -1)) {
            if (part.isEmpty() || part.length() > 4) return null;
            int value = 0;
            for (int i = 0; i < part.length(); i++) {
                char c = part.charAt(i);
                int digit;
                if (c >= '0' && c <= '9') digit = c - '0';
                else if (c >= 'a' && c <= 'f') digit = c - 'a' + 10;
                else if (c >= 'A' && c <= 'F') digit = c - 'A' + 10;
                else return null;
                value = (value << 4) | digit;
            }
            out.add(value);
        }
        return out;
    }
}
