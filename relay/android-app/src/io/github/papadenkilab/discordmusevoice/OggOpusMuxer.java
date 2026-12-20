package io.github.papadenkilab.discordmusevoice;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.List;

/**
 * Opusパケット列をOggコンテナ (RFC 7845) に詰める純Java実装。
 * MediaMuxer (API 29+) の出力先ファイル・形式の揺れを避け、
 * バイト列を直接作って単体テストできるようにするため自前で書く。
 *
 * ページ構成: OpusHead (BOS) / OpusTags / 音声パケット群 (最終ページEOS)。
 * granule position はOpus仕様どおり48kHz換算のサンプル数。
 */
final class OggOpusMuxer {
    private OggOpusMuxer() { }

    private static final int[] CRC_TABLE = buildCrcTable();

    private static int[] buildCrcTable() {
        int[] table = new int[256];
        for (int i = 0; i < 256; i++) {
            int r = i << 24;
            for (int j = 0; j < 8; j++) {
                r = (r & 0x80000000) != 0 ? (r << 1) ^ 0x04c11db7 : (r << 1);
            }
            table[i] = r;
        }
        return table;
    }

    static int oggCrc(byte[] data, int offset, int length) {
        int crc = 0;
        for (int i = offset; i < offset + length; i++) {
            crc = (crc << 8) ^ CRC_TABLE[((crc >>> 24) ^ data[i]) & 0xFF];
        }
        return crc;
    }

    /**
     * @param opusHead  OpusHeadパケット (19バイト以上。csd-0由来でも可)
     * @param packets   音声パケット列 (各20ms想定)
     * @param samplesPerPacket 48kHz換算の1パケットあたりサンプル数 (20ms=960)
     * @param preSkip   OpusHead内のpre-skip (48kHz換算)。granuleの起点
     * @param totalSamples48k 実音声長 (48kHz換算)。最終granuleに使う
     * @return Ogg Opusバイト列。パケットが空ならnull
     */
    static byte[] mux(byte[] opusHead, List<byte[]> packets,
                      int samplesPerPacket, int preSkip,
                      long totalSamples48k) {
        if (opusHead == null || opusHead.length < 19
                || packets == null || packets.isEmpty()) {
            return null;
        }
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        int serial = 0x4d555345; // "MUSE"
        int sequence = 0;
        writePage(out, serial, sequence++, 0x02, 0, opusHead);
        writePage(out, serial, sequence++, 0x00, 0, opusTags());
        long granule = preSkip;
        for (int i = 0; i < packets.size(); i++) {
            boolean last = i == packets.size() - 1;
            granule = last
                    ? preSkip + totalSamples48k
                    : preSkip + (long) samplesPerPacket * (i + 1);
            writePage(out, serial, sequence++, last ? 0x04 : 0x00,
                    granule, packets.get(i));
        }
        return out.toByteArray();
    }

    private static byte[] opusTags() {
        byte[] vendor = "discord-muse-voice".getBytes(StandardCharsets.UTF_8);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] magic = "OpusTags".getBytes(StandardCharsets.US_ASCII);
        out.write(magic, 0, magic.length);
        writeLe32(out, vendor.length);
        out.write(vendor, 0, vendor.length);
        writeLe32(out, 0); // コメント数
        return out.toByteArray();
    }

    private static void writePage(ByteArrayOutputStream out, int serial,
                                  int sequence, int headerType,
                                  long granule, byte[] packet) {
        int segments = packet.length / 255 + 1;
        int headerLength = 27 + segments;
        byte[] page = new byte[headerLength + packet.length];
        page[0] = 'O'; page[1] = 'g'; page[2] = 'g'; page[3] = 'S';
        page[4] = 0; // version
        page[5] = (byte) headerType;
        for (int i = 0; i < 8; i++) {
            page[6 + i] = (byte) (granule >> (8 * i));
        }
        putLe32(page, 14, serial);
        putLe32(page, 18, sequence);
        // 22..25 CRC (後で埋める)
        page[26] = (byte) segments;
        int remaining = packet.length;
        for (int i = 0; i < segments; i++) {
            int seg = Math.min(255, remaining);
            page[27 + i] = (byte) seg;
            remaining -= seg;
        }
        System.arraycopy(packet, 0, page, headerLength, packet.length);
        int crc = oggCrc(page, 0, page.length);
        putLe32(page, 22, crc);
        out.write(page, 0, page.length);
    }

    private static void putLe32(byte[] b, int off, int v) {
        for (int i = 0; i < 4; i++) b[off + i] = (byte) (v >> (8 * i));
    }

    private static void writeLe32(ByteArrayOutputStream out, int v) {
        for (int i = 0; i < 4; i++) out.write((v >> (8 * i)) & 0xFF);
    }

    /**
     * MediaCodecのcsd-0から素のOpusHeadを取り出す。
     * 端末によってはcsd-0が "AOPUSHDR" + 8バイト長 + OpusHead + ...
     * というAndroid独自形式で、そのままOgg先頭ページに入れると
     * ffmpeg等で開けない (Pixel 8aで実測)。素のOpusHeadならそのまま、
     * AOPUSHDR形式なら埋め込まれたOpusHeadだけを返す。判別できな
     * ければnull (呼び出し側が自前OpusHeadへフォールバック)。
     */
    static byte[] normalizeOpusHead(byte[] csd0) {
        if (csd0 == null) return null;
        int offset = 0;
        if (startsWith(csd0, "AOPUSHDR")) {
            offset = 16; // magic 8 + 長さ 8
        }
        if (csd0.length < offset + 19
                || !startsWithAt(csd0, offset, "OpusHead")) {
            return null;
        }
        int channels = csd0[offset + 9] & 0xFF;
        if (channels < 1 || channels > 8) return null;
        int mappingFamily = csd0[offset + 18] & 0xFF;
        int headLength = mappingFamily == 0 ? 19 : 21 + channels;
        if (csd0.length < offset + headLength) return null;
        byte[] head = new byte[headLength];
        System.arraycopy(csd0, offset, head, 0, headLength);
        return head;
    }

    private static boolean startsWith(byte[] data, String magic) {
        return startsWithAt(data, 0, magic);
    }

    private static boolean startsWithAt(byte[] data, int offset,
                                        String magic) {
        if (data.length < offset + magic.length()) return false;
        for (int i = 0; i < magic.length(); i++) {
            if (data[offset + i] != (byte) magic.charAt(i)) return false;
        }
        return true;
    }

    /** 16kHzモノラル用OpusHeadを作る (csd-0が取れない場合の代替)。 */
    static byte[] opusHead16kMono(int preSkip) {
        byte[] head = new byte[19];
        byte[] magic = {'O', 'p', 'u', 's', 'H', 'e', 'a', 'd'};
        System.arraycopy(magic, 0, head, 0, 8);
        head[8] = 1;                    // version
        head[9] = 1;                    // channels
        head[10] = (byte) preSkip;
        head[11] = (byte) (preSkip >> 8);
        putLe32(head, 12, 16000);       // input sample rate
        // output gain (16-17) = 0、channel mapping family (18) = 0
        return head;
    }
}
