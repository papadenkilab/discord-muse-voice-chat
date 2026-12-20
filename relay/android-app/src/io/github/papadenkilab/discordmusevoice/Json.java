package io.github.papadenkilab.discordmusevoice;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Discord Gateway 用の最小 JSON パーサ/ライタ。
 * Android の org.json はデスクトップ単体テストで使えないため自前実装。
 * 値は Map / List / String / Long / Double / Boolean / null で表す。
 * Snowflake ID は Discord 側が文字列で送るため精度問題は起きない。
 */
final class Json {
    /** ネスト深さ上限。深いJSONで StackOverflow して受信スレッドが
     *  死ぬ (ゾンビ化) のを防ぐ。 */
    static final int MAX_DEPTH = 64;
    static final int MAX_INPUT_CHARS = 32 * 1024 * 1024;

    private Json() { }

    static Object parse(String text) {
        if (text != null && text.length() > MAX_INPUT_CHARS) {
            throw new IllegalArgumentException("JSON too large");
        }
        Parser p = new Parser(text);
        Object v = p.value();
        p.ws();
        if (!p.end()) throw new IllegalArgumentException("trailing data in JSON");
        return v;
    }

    @SuppressWarnings("unchecked")
    static Map<String, Object> obj(Object v) {
        return v instanceof Map ? (Map<String, Object>) v : null;
    }

    @SuppressWarnings("unchecked")
    static List<Object> arr(Object v) {
        return v instanceof List ? (List<Object>) v : null;
    }

    static Map<String, Object> obj(Map<String, Object> m, String key) {
        return m == null ? null : obj(m.get(key));
    }

    static List<Object> arr(Map<String, Object> m, String key) {
        return m == null ? null : arr(m.get(key));
    }

    static String str(Map<String, Object> m, String key) {
        if (m == null) return null;
        Object v = m.get(key);
        return v instanceof String ? (String) v : null;
    }

    static long lng(Map<String, Object> m, String key, long fallback) {
        if (m == null) return fallback;
        Object v = m.get(key);
        if (v instanceof Number) return ((Number) v).longValue();
        if (v instanceof String) {
            try {
                return Long.parseUnsignedLong((String) v);
            } catch (NumberFormatException ignored) {
                return fallback;
            }
        }
        return fallback;
    }

    static int integer(Map<String, Object> m, String key, int fallback) {
        long v = lng(m, key, Long.MIN_VALUE);
        // 範囲外を黙って切り捨てない (ssrc / port 等の誤認防止)
        if (v == Long.MIN_VALUE || v < Integer.MIN_VALUE
                || v > Integer.MAX_VALUE) {
            return fallback;
        }
        return (int) v;
    }

    static boolean bool(Map<String, Object> m, String key, boolean fallback) {
        if (m == null) return fallback;
        Object v = m.get(key);
        return v instanceof Boolean ? (Boolean) v : fallback;
    }

    static String stringify(Object v) {
        StringBuilder sb = new StringBuilder();
        write(sb, v, 0);
        return sb.toString();
    }

    private static void write(StringBuilder sb, Object v, int depth) {
        if (depth > MAX_DEPTH) {
            throw new IllegalArgumentException("JSON too deep");
        }
        if (v == null) {
            sb.append("null");
        } else if (v instanceof String) {
            writeString(sb, (String) v);
        } else if (v instanceof Double || v instanceof Float) {
            double d = ((Number) v).doubleValue();
            // NaN/Infinity は不正JSONになるため null にする
            sb.append(Double.isNaN(d) || Double.isInfinite(d)
                    ? "null" : v.toString());
        } else if (v instanceof Number || v instanceof Boolean) {
            sb.append(v.toString());
        } else if (v instanceof Map) {
            sb.append('{');
            boolean first = true;
            for (Map.Entry<?, ?> e : ((Map<?, ?>) v).entrySet()) {
                if (!first) sb.append(',');
                first = false;
                writeString(sb, String.valueOf(e.getKey()));
                sb.append(':');
                write(sb, e.getValue(), depth + 1);
            }
            sb.append('}');
        } else if (v instanceof Iterable) {
            sb.append('[');
            boolean first = true;
            for (Object item : (Iterable<?>) v) {
                if (!first) sb.append(',');
                first = false;
                write(sb, item, depth + 1);
            }
            sb.append(']');
        } else {
            writeString(sb, String.valueOf(v));
        }
    }

    private static void writeString(StringBuilder sb, String s) {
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
    }

    /** LinkedHashMap を手早く作る: map("op", 1, "d", ...) */
    static Map<String, Object> map(Object... kv) {
        Map<String, Object> m = new LinkedHashMap<>();
        for (int i = 0; i + 1 < kv.length; i += 2) {
            m.put(String.valueOf(kv[i]), kv[i + 1]);
        }
        return m;
    }

    private static final class Parser {
        private final String s;
        private int pos;

        Parser(String s) { this.s = s == null ? "" : s; }

        boolean end() { return pos >= s.length(); }

        void ws() {
            while (pos < s.length()) {
                char c = s.charAt(pos);
                if (c == ' ' || c == '\t' || c == '\n' || c == '\r') pos++;
                else break;
            }
        }

        Object value() {
            return value(0);
        }

        private Object value(int depth) {
            if (depth > MAX_DEPTH) {
                throw new IllegalArgumentException("JSON too deep");
            }
            ws();
            if (end()) throw new IllegalArgumentException("empty JSON");
            char c = s.charAt(pos);
            switch (c) {
                case '{': return object(depth);
                case '[': return array(depth);
                case '"': return string();
                case 't': expect("true"); return Boolean.TRUE;
                case 'f': expect("false"); return Boolean.FALSE;
                case 'n': expect("null"); return null;
                default: return number();
            }
        }

        private void expect(String literal) {
            if (!s.startsWith(literal, pos)) {
                throw new IllegalArgumentException("bad JSON literal at " + pos);
            }
            pos += literal.length();
        }

        private Map<String, Object> object(int depth) {
            Map<String, Object> m = new LinkedHashMap<>();
            pos++; // {
            ws();
            if (!end() && s.charAt(pos) == '}') { pos++; return m; }
            while (true) {
                ws();
                String key = string();
                ws();
                if (end() || s.charAt(pos) != ':') {
                    throw new IllegalArgumentException("expected ':' at " + pos);
                }
                pos++;
                m.put(key, value(depth + 1));
                ws();
                if (end()) throw new IllegalArgumentException("unterminated object");
                char c = s.charAt(pos++);
                if (c == '}') return m;
                if (c != ',') throw new IllegalArgumentException("expected ',' at " + (pos - 1));
            }
        }

        private List<Object> array(int depth) {
            List<Object> list = new ArrayList<>();
            pos++; // [
            ws();
            if (!end() && s.charAt(pos) == ']') { pos++; return list; }
            while (true) {
                list.add(value(depth + 1));
                ws();
                if (end()) throw new IllegalArgumentException("unterminated array");
                char c = s.charAt(pos++);
                if (c == ']') return list;
                if (c != ',') throw new IllegalArgumentException("expected ',' at " + (pos - 1));
            }
        }

        private String string() {
            if (end() || s.charAt(pos) != '"') {
                throw new IllegalArgumentException("expected string at " + pos);
            }
            pos++;
            StringBuilder sb = new StringBuilder();
            while (pos < s.length()) {
                char c = s.charAt(pos++);
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (pos >= s.length()) break;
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
                        case 'u': {
                            if (pos + 4 > s.length()) {
                                throw new IllegalArgumentException("bad \\u escape");
                            }
                            int code = Integer.parseInt(s.substring(pos, pos + 4), 16);
                            pos += 4;
                            // サロゲートペアは後続の unicode エスケープが続く形で
                            // char 列として連結すれば Java 文字列として正しくなる
                            sb.append((char) code);
                            break;
                        }
                        default:
                            throw new IllegalArgumentException("bad escape \\" + e);
                    }
                } else if (c < 0x20) {
                    throw new IllegalArgumentException(
                            "control character in JSON string");
                } else {
                    sb.append(c);
                }
            }
            throw new IllegalArgumentException("unterminated string");
        }

        private Number number() {
            int start = pos;
            boolean floating = false;
            while (pos < s.length()) {
                char c = s.charAt(pos);
                if (c >= '0' && c <= '9' || c == '-' || c == '+') {
                    pos++;
                } else if (c == '.' || c == 'e' || c == 'E') {
                    floating = true;
                    pos++;
                } else {
                    break;
                }
            }
            if (start == pos) {
                throw new IllegalArgumentException("bad JSON value at " + pos);
            }
            String text = s.substring(start, pos);
            try {
                return floating ? (Number) Double.valueOf(text)
                                : (Number) Long.valueOf(text);
            } catch (NumberFormatException e) {
                // 64bit を超える整数は double に落とす (Snowflake は文字列で来る)
                return Double.valueOf(text);
            }
        }
    }
}
