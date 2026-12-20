package io.github.papadenkilab.discordmusevoice;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.List;
import java.util.Map;

/**
 * Discord VC参加まわりの純Java部分のデスクトップ単体テスト (APK外)。
 * 実行:
 *   javac -encoding UTF-8 -d /tmp/vt \
 *     src/io/github/papadenkilab/discordmusevoice/{Json,WsClient,VoiceIp,XChaCha20Poly1305,TransportCrypto,Vad,ReplyAudio,Rtp,PcmNormalize,RtpReplay,LogStore,OggOpusMuxer,ChibiVoice}.java \
 *     tests/stubs/android/util/Log.java tests/VoiceUnitTest.java
 *   java -cp /tmp/vt io.github.papadenkilab.discordmusevoice.VoiceUnitTest
 */
public class VoiceUnitTest {
    private static int passed = 0;
    private static int failed = 0;

    public static void main(String[] args) throws Exception {
        testJson();
        testXChaChaVector();
        testTransportCrypto();
        testVad();
        testReplyAudio();
        testWsClient();
        testRtp();
        testJsonDepthAndNaN();
        testTransportValidation();
        testWavValidation();
        testPcmNormalize();
        testRtpReplay();
        testWsUrlValidation();
        testJsonStrictness();
        testVoiceIp();
        testLogRedact();
        testOggOpusMuxer();
        testChibiVoice();
        System.out.println("passed=" + passed + " failed=" + failed);
        if (failed > 0) System.exit(1);
    }

    private static void check(String name, boolean condition) {
        if (condition) {
            passed++;
            System.out.println("ok - " + name);
        } else {
            failed++;
            System.out.println("NG - " + name);
        }
    }

    private static void testJson() {
        Map<String, Object> msg = Json.obj(Json.parse(
                "{\"op\":0,\"t\":\"READY\",\"d\":{\"user\":{\"id\":\"123\","
                        + "\"username\":\"a\\u3042b\"},\"seq\":42,\"ok\":true,"
                        + "\"nothing\":null,\"list\":[1,2.5,\"x\"]}}"));
        check("json op", Json.integer(msg, "op", -1) == 0);
        check("json nested id",
                "123".equals(Json.str(Json.obj(Json.obj(msg, "d"), "user"), "id")));
        check("json unicode escape",
                "aあb".equals(Json.str(Json.obj(Json.obj(msg, "d"), "user"),
                        "username")));
        check("json list", Json.arr(Json.obj(msg, "d"), "list").size() == 3);
        String out = Json.stringify(Json.map("op", 4, "d",
                Json.map("guild_id", "999", "channel_id", null, "self_mute", false)));
        check("json stringify null",
                out.contains("\"channel_id\":null") && out.contains("\"op\":4"));
        Map<String, Object> roundTrip = Json.obj(Json.parse(out));
        check("json roundtrip", "999".equals(
                Json.str(Json.obj(roundTrip, "d"), "guild_id")));
    }

    private static void testXChaChaVector() throws Exception {
        // libsodium (PyNaCl nacl.secret.Aead) で生成した既知ベクトル。
        // key=00..1f, nonce=00000007||00..., aad=RTPヘッダ相当
        byte[] key = new byte[32];
        for (int i = 0; i < 32; i++) key[i] = (byte) i;
        byte[] nonce = new byte[24];
        nonce[3] = 7;
        byte[] aad = {(byte) 0x80, 0x78, 0, 1, 0, 0, 0x03, (byte) 0xC0, 0, 0, 0, 1};
        byte[] ct = XChaCha20Poly1305.encrypt(key, nonce,
                "hello discord voice".getBytes(StandardCharsets.UTF_8), aad);
        check("xchacha libsodium vector", hex(ct).equals(
                "ded2315b17e2cd22a4202a2da63938b38b3c4d50dd83e847364b9fba"
                        + "555a67d9d60ef1"));
        byte[] pt = XChaCha20Poly1305.decrypt(key, nonce, ct, aad);
        check("xchacha decrypt",
                "hello discord voice".equals(new String(pt, StandardCharsets.UTF_8)));
        ct[0] ^= 1;
        boolean rejected = false;
        try {
            XChaCha20Poly1305.decrypt(key, nonce, ct, aad);
        } catch (Exception e) {
            rejected = true;
        }
        check("xchacha tamper rejected", rejected);
    }

    private static void testTransportCrypto() throws Exception {
        byte[] key = new byte[32];
        for (int i = 0; i < 32; i++) key[i] = (byte) (i * 7 + 1);
        byte[] header = {(byte) 0x80, 0x78, 0, 2, 0, 0, 0x07, (byte) 0x80,
                0x11, 0x22, 0x33, 0x44};
        byte[] payload = "opus-frame-bytes".getBytes(StandardCharsets.UTF_8);
        for (String mode : new String[]{"aead_xchacha20_poly1305_rtpsize",
                "aead_aes256_gcm_rtpsize"}) {
            byte[] packet = TransportCrypto.encrypt(mode, key, header, payload, 42);
            check(mode + " layout",
                    packet.length == header.length + payload.length + 16 + 4
                            && Arrays.equals(
                                    Arrays.copyOfRange(packet, 0, 12), header)
                            && packet[packet.length - 1] == 42);
            byte[] plain = TransportCrypto.decrypt(mode, key, header,
                    Arrays.copyOfRange(packet, 12, packet.length - 4),
                    Arrays.copyOfRange(packet, packet.length - 4, packet.length));
            check(mode + " roundtrip", Arrays.equals(plain, payload));
            byte[] badHeader = header.clone();
            badHeader[2] ^= 1;
            boolean rejected = false;
            try {
                TransportCrypto.decrypt(mode, key, badHeader,
                        Arrays.copyOfRange(packet, 12, packet.length - 4),
                        Arrays.copyOfRange(packet, packet.length - 4,
                                packet.length));
            } catch (Exception e) {
                rejected = true;
            }
            check(mode + " aad tamper rejected", rejected);
        }
    }

    private static void testVad() {
        Vad.Segmenter seg = new Vad.Segmenter();
        byte[] silence = new byte[3840];
        byte[] loud = new byte[3840];
        for (int i = 0; i < loud.length / 2; i++) {
            int v = (i % 2 == 0) ? 8000 : -8000;
            loud[i * 2] = (byte) v;
            loud[i * 2 + 1] = (byte) (v >> 8);
        }
        double now = 0;
        byte[] utterance = null;
        // 無音0.4秒 -> 有声1秒 -> 無音 (pollで確定)
        for (int i = 0; i < 20; i++) { seg.feed(silence, now); now += 0.02; }
        for (int i = 0; i < 50; i++) {
            byte[] u = seg.feed(loud, now);
            if (u != null) utterance = u;
            now += 0.02;
        }
        check("vad not finalized during speech", utterance == null);
        utterance = seg.poll(now + 0.5);
        check("vad utterance finalized", utterance != null
                && utterance.length > 50 * 3840);
        // 短い有声 (0.2秒) は捨てる
        Vad.Segmenter seg2 = new Vad.Segmenter();
        now = 0;
        for (int i = 0; i < 10; i++) { seg2.feed(loud, now); now += 0.02; }
        check("vad short utterance discarded", seg2.poll(now + 0.5) == null);
        // 小さい声 (RMS約200) でも 0.4秒あれば確定する (v0.4 しきい値150/最小0.3秒)
        Vad.Segmenter seg3 = new Vad.Segmenter();
        byte[] quiet = new byte[3840];
        for (int i = 0; i < quiet.length / 2; i++) {
            int v = (i % 2 == 0) ? 200 : -200;
            quiet[i * 2] = (byte) v;
            quiet[i * 2 + 1] = (byte) (v >> 8);
        }
        now = 0;
        for (int i = 0; i < 20; i++) { seg3.feed(quiet, now); now += 0.02; }
        check("vad quiet speech finalized", seg3.poll(now + 0.5) != null);
        check("vad stats", seg3.voicedFrames == 20 && seg3.finalized == 1
                && seg3.maxRms > 150);
        // wav化
        byte[] wav = Vad.pcmToWav16kMono(loud);
        check("wav header", wav[0] == 'R' && wav[8] == 'W'
                && wav.length == 44 + (960 / 3) * 2);
        // 割り込み検知: grace内は無効、0.4秒有声で確定
        Vad.BargeInDetector detector = new Vad.BargeInDetector();
        boolean triggered = false;
        for (int i = 0; i < 20; i++) {
            triggered |= detector.feed(loud, 0.1 + i * 0.02, 0.0);
        }
        check("barge-in grace", !triggered);
        detector.reset();
        for (int i = 0; i < 30 && !triggered; i++) {
            triggered = detector.feed(loud, 1.0 + i * 0.02, 0.0);
        }
        check("barge-in triggered", triggered);
    }

    private static void testReplyAudio() throws Exception {
        // 16kHzモノラルwav -> 48kHzステレオ
        byte[] mono = new byte[16000 * 2];
        for (int i = 0; i < 16000; i++) {
            int v = (int) (Math.sin(i * 0.1) * 10000);
            mono[i * 2] = (byte) v;
            mono[i * 2 + 1] = (byte) (v >> 8);
        }
        byte[] wav = new byte[44 + mono.length];
        System.arraycopy("RIFF".getBytes(StandardCharsets.US_ASCII), 0, wav, 0, 4);
        putLe32(wav, 4, 36 + mono.length);
        System.arraycopy("WAVEfmt ".getBytes(StandardCharsets.US_ASCII), 0, wav, 8, 8);
        putLe32(wav, 16, 16);
        wav[20] = 1; wav[22] = 1;
        putLe32(wav, 24, 16000);
        putLe32(wav, 28, 32000);
        wav[32] = 2; wav[34] = 16;
        System.arraycopy("data".getBytes(StandardCharsets.US_ASCII), 0, wav, 36, 4);
        putLe32(wav, 40, mono.length);
        System.arraycopy(mono, 0, wav, 44, mono.length);
        byte[] pcm = ReplyAudio.wavToPcm48Stereo(wav);
        check("wav resample 16k mono -> 48k stereo",
                pcm.length == 48000 * 4);

        // Ogg Opus パケット抽出 (OpusHead/OpusTags 除外、ページ跨ぎ継続)
        byte[] ogg = buildOgg();
        List<byte[]> packets = ReplyAudio.oggOpusPackets(ogg);
        check("ogg packets", packets.size() == 2
                && packets.get(0).length == 300
                && packets.get(1).length == 10);
    }

    private static byte[] buildOgg() {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        writeOggPage(out, new byte[][]{
                "OpusHead12345678901".getBytes(StandardCharsets.US_ASCII),
                "OpusTags1234".getBytes(StandardCharsets.US_ASCII)});
        byte[] big = new byte[300];
        Arrays.fill(big, (byte) 0x55);
        writeOggPage(out, new byte[][]{big, new byte[10]});
        return out.toByteArray();
    }

    private static void writeOggPage(ByteArrayOutputStream out, byte[][] packets) {
        ByteArrayOutputStream segments = new ByteArrayOutputStream();
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        for (byte[] packet : packets) {
            int remaining = packet.length;
            while (remaining >= 255) {
                segments.write(255);
                remaining -= 255;
            }
            segments.write(remaining);
            body.write(packet, 0, packet.length);
        }
        byte[] seg = segments.toByteArray();
        out.write(new byte[]{'O', 'g', 'g', 'S', 0, 0}, 0, 6);
        out.write(new byte[20], 0, 20); // granule/serial/seq/crc (テストでは未使用)
        out.write(seg.length);
        out.write(seg, 0, seg.length);
        byte[] bodyBytes = body.toByteArray();
        out.write(bodyBytes, 0, bodyBytes.length);
    }

    private static void testWsClient() throws Exception {
        // このビルド環境では Java の loopback 接続が通らないため、
        // フレーム組み立てと accept キー計算のみ単体で確認する
        // (実接続は実機確認項目)。
        check("ws accept key (RFC6455 example)",
                "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=".equals(
                        WsClient.acceptKey("dGhlIHNhbXBsZSBub25jZQ==")));
        byte[] mask = {0x37, (byte) 0xFA, 0x21, 0x3D};
        byte[] frame = WsClient.buildFrame(0x1,
                "Hello".getBytes(StandardCharsets.UTF_8), mask);
        // RFC 6455 5.7 のマスク付き "Hello" 例
        check("ws masked frame (RFC6455 example)",
                hex(frame).equals("818537fa213d7f9f4d5158"));
        byte[] big = new byte[1000];
        byte[] bigFrame = WsClient.buildFrame(0x2, big, mask);
        check("ws 16bit length frame",
                (bigFrame[1] & 0xFF) == (0x80 | 126)
                        && ((bigFrame[2] & 0xFF) << 8 | (bigFrame[3] & 0xFF)) == 1000
                        && bigFrame.length == 2 + 2 + 4 + 1000);
        byte[] huge = new byte[70000];
        byte[] hugeFrame = WsClient.buildFrame(0x2, huge, mask);
        check("ws 64bit length frame",
                (hugeFrame[1] & 0xFF) == (0x80 | 127)
                        && hugeFrame.length == 2 + 8 + 4 + 70000);
    }

    private static void testVoiceIp() {
        // 公開IPは許可 (Discordボイスサーバー前提)
        check("voice ip public v4 allowed",
                VoiceIp.isPublicIpLiteral("8.8.8.8")
                        && VoiceIp.isPublicIpLiteral("1.1.1.1")
                        && VoiceIp.isPublicIpLiteral("172.32.0.1")
                        && VoiceIp.isPublicIpLiteral("100.128.0.1"));
        check("voice ip public v6 allowed",
                VoiceIp.isPublicIpLiteral("2606:4700:4700::1111")
                        && VoiceIp.isPublicIpLiteral("2001:4860:4860::8888")
                        && VoiceIp.isPublicIpLiteral("::ffff:8.8.8.8"));
        // loopback / LAN / 私的・特殊用途は拒否
        String[] rejected = {
                "127.0.0.1", "10.0.0.1", "172.16.0.1", "172.31.255.255",
                "192.168.1.1", "169.254.1.1", "100.64.0.1", "0.0.0.0",
                "224.0.0.1", "255.255.255.255", "192.0.2.1",
                "198.51.100.1", "203.0.113.1", "198.18.0.1",
                "010.0.0.1", "999.1.1.1", "example.com", "",
                "::1", "::", "fe80::1", "fc00::1", "fd00::1", "ff02::1",
                "2001:db8::1", "::ffff:192.168.0.1", "::ffff:127.0.0.1",
                "fe80::1%eth0", "12345::1", "1:2:3",
                // 遷移・特殊用途 (6to4 / Teredo / ベンチマーク等)。
                // 埋め込みIPv4が私的でも公開でも遷移方式自体を拒否する
                "2002:7f00:0001::1", "2002:0808:0808::1", "2002::1",
                "2001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
                "2001:2::1", "2001:2:0:1::1", "2001:5::1",
                "2001:10::1", "2001:1f::1", "2001:20::1", "2001:2f::1",
                "2001:30::1", "3fff::1", "3fff:0fff::1",
        };
        boolean allRejected = true;
        for (String ip : rejected) {
            if (VoiceIp.isPublicIpLiteral(ip)) allRejected = false;
        }
        check("voice ip private/loopback/special rejected", allRejected);
        check("ws connect deadline remaining",
                WsClient.remainingMs(1000, 400) == 600
                        && WsClient.remainingMs(1000, 1500) == -500);
    }

    private static void putLe32(byte[] b, int off, int v) {
        for (int i = 0; i < 4; i++) b[off + i] = (byte) (v >> (8 * i));
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) sb.append(String.format("%02x", x));
        return sb.toString();
    }

    private static void testJsonDepthAndNaN() {
        StringBuilder deep = new StringBuilder();
        for (int i = 0; i < 500; i++) deep.append('[');
        for (int i = 0; i < 500; i++) deep.append(']');
        boolean rejected = false;
        try {
            Json.parse(deep.toString());
        } catch (IllegalArgumentException e) {
            rejected = true;
        } catch (StackOverflowError e) {
            rejected = false;
        }
        check("json deep nesting rejected without stack overflow", rejected);
        String out = Json.stringify(Json.map("v", Double.NaN, "w",
                Double.POSITIVE_INFINITY));
        check("json stringify NaN/Infinity as null",
                out.contains("\"v\":null") && out.contains("\"w\":null"));
    }

    private static void testTransportValidation() throws Exception {
        byte[] key = new byte[32];
        byte[] header = new byte[12];
        boolean rejected = false;
        try {
            TransportCrypto.encrypt("xsalsa20_poly1305", key, header,
                    new byte[4], 0);
        } catch (Exception e) {
            rejected = true;
        }
        check("transport unknown mode rejected", rejected);
        rejected = false;
        try {
            TransportCrypto.encrypt("aead_xchacha20_poly1305_rtpsize",
                    new byte[16], header, new byte[4], 0);
        } catch (Exception e) {
            rejected = true;
        }
        check("transport short key rejected", rejected);
        check("transport supported modes",
                TransportCrypto.isSupportedMode(
                        "aead_xchacha20_poly1305_rtpsize")
                        && TransportCrypto.isSupportedMode(
                                "aead_aes256_gcm_rtpsize")
                        && !TransportCrypto.isSupportedMode(null));
    }

    private static byte[] makeWavHeader(int channels, int sampleRate,
                                        int bits, int format, int dataBytes) {
        byte[] wav = new byte[44 + dataBytes];
        System.arraycopy("RIFF".getBytes(StandardCharsets.US_ASCII), 0, wav, 0, 4);
        putLe32(wav, 4, 36 + dataBytes);
        System.arraycopy("WAVEfmt ".getBytes(StandardCharsets.US_ASCII), 0, wav, 8, 8);
        putLe32(wav, 16, 16);
        wav[20] = (byte) format;
        wav[22] = (byte) channels;
        putLe32(wav, 24, sampleRate);
        putLe32(wav, 28, sampleRate * channels * bits / 8);
        wav[32] = (byte) (channels * bits / 8);
        wav[34] = (byte) bits;
        System.arraycopy("data".getBytes(StandardCharsets.US_ASCII), 0, wav, 36, 4);
        putLe32(wav, 40, dataBytes);
        return wav;
    }

    private static void testWavValidation() throws Exception {
        // 低レート指定 (リサンプル巨大化) は弾く
        boolean rejected = false;
        try {
            ReplyAudio.wavToPcm48Stereo(makeWavHeader(1, 100, 16, 1, 3200));
        } catch (ReplyAudio.DecodeException e) {
            rejected = true;
        }
        check("wav low sample rate rejected", rejected);
        rejected = false;
        try {
            ReplyAudio.wavToPcm48Stereo(makeWavHeader(8, 48000, 16, 1, 3200));
        } catch (ReplyAudio.DecodeException e) {
            rejected = true;
        }
        check("wav many channels rejected", rejected);
        rejected = false;
        try {
            // 8kHzで長時間 = 48kHz化後に上限超過
            ReplyAudio.wavToPcm48Stereo(
                    makeWavHeader(1, 8000, 16, 1, 8000 * 2 * 400));
        } catch (ReplyAudio.DecodeException e) {
            rejected = true;
        }
        check("wav too long after resample rejected", rejected);
        // float wav の NaN は無音になる
        byte[] wav = makeWavHeader(1, 48000, 32, 3, 8);
        putLe32(wav, 44, Float.floatToIntBits(Float.NaN));
        putLe32(wav, 48, Float.floatToIntBits(0.5f));
        byte[] pcm = ReplyAudio.wavToPcm48Stereo(wav);
        check("wav float NaN becomes silence",
                pcm.length == 8 && pcm[0] == 0 && pcm[1] == 0);
    }

    private static void testPcmNormalize() {
        // float32 ステレオ (サイズ判別では到達不能だった経路)
        java.nio.ByteBuffer buf = java.nio.ByteBuffer.allocate(16)
                .order(java.nio.ByteOrder.LITTLE_ENDIAN);
        buf.putFloat(0.5f); buf.putFloat(-0.5f);
        buf.putFloat(1.0f); buf.putFloat(-1.0f);
        byte[] out = PcmNormalize.normalize(buf.array(), 2, 48000,
                PcmNormalize.ENCODING_PCM_FLOAT);
        check("pcm float stereo normalized",
                out != null && out.length == 8
                        && ((out[0] & 0xFF) | (out[1] << 8)) > 16000
                        && ((out[2] & 0xFF) | (out[3] << 8)) < -16000);
        // float32 モノラル -> ステレオ複製
        buf = java.nio.ByteBuffer.allocate(4)
                .order(java.nio.ByteOrder.LITTLE_ENDIAN);
        buf.putFloat(0.25f);
        out = PcmNormalize.normalize(buf.array(), 1, 48000,
                PcmNormalize.ENCODING_PCM_FLOAT);
        check("pcm float mono duplicated",
                out != null && out.length == 4
                        && out[0] == out[2] && out[1] == out[3]);
        // int16 モノラル 24kHz -> 48kHzステレオ
        byte[] mono = new byte[24000 * 2];
        out = PcmNormalize.normalize(mono, 1, 24000,
                PcmNormalize.ENCODING_PCM_16BIT);
        check("pcm mono 24k resampled", out != null && out.length == 48000 * 4);
        // 未知エンコーディング・長さ不整合は null
        check("pcm unknown encoding rejected",
                PcmNormalize.normalize(new byte[8], 2, 48000, 99) == null);
        check("pcm misaligned rejected",
                PcmNormalize.normalize(new byte[7], 2, 48000,
                        PcmNormalize.ENCODING_PCM_FLOAT) == null);
    }

    private static void testRtpReplay() {
        RtpReplay replay = new RtpReplay();
        check("replay first ok", replay.check(1, 100));
        check("replay duplicate rejected", !replay.check(1, 100));
        check("replay next ok", replay.check(1, 101));
        check("replay out of order once ok", replay.check(1, 99));
        check("replay out of order duplicate rejected", !replay.check(1, 99));
        check("replay other ssrc independent", replay.check(2, 100));
        // 16bit wrap
        RtpReplay wrap = new RtpReplay();
        check("replay wrap setup", wrap.check(1, 65535));
        check("replay wrap next ok", wrap.check(1, 0));
        check("replay wrap duplicate rejected", !wrap.check(1, 65535));
        check("replay too old rejected", !wrap.check(1, 65000));
    }

    private static void testRtp() {
        // Discord 音声RTP: 先頭 0x80 (V=2)、第2バイト PT=120 (0x78)
        byte[] audio = new byte[12];
        audio[0] = (byte) 0x80;
        audio[1] = 0x78;
        check("rtp audio version", Rtp.version(audio, audio.length) == 2);
        check("rtp audio pt", Rtp.payloadType(audio, audio.length) == 120);
        check("rtp audio isAudio", Rtp.isAudio(audio, audio.length));
        check("rtp audio not rtcp", !Rtp.isRtcp(audio, audio.length));
        // マーカービット付き (0xF8) でも PT=120
        audio[1] = (byte) 0xF8;
        check("rtp audio marker pt", Rtp.payloadType(audio, audio.length) == 120);
        check("rtp audio marker isAudio", Rtp.isAudio(audio, audio.length));
        // 拡張ヘッダ付き (0x90) でもバージョン2
        audio[0] = (byte) 0x90;
        audio[1] = 0x78;
        check("rtp extended isAudio", Rtp.isAudio(audio, audio.length));
        // RTCP Sender Report: 第2バイト 200 -> PT 72
        byte[] rtcp = new byte[12];
        rtcp[0] = (byte) 0x80;
        rtcp[1] = (byte) 200;
        check("rtcp pt", Rtp.payloadType(rtcp, rtcp.length) == 72);
        check("rtcp isRtcp", Rtp.isRtcp(rtcp, rtcp.length));
        check("rtcp not audio", !Rtp.isAudio(rtcp, rtcp.length));
        // バージョン違い・短いパケット
        byte[] bad = new byte[12];
        bad[0] = 0x40;
        bad[1] = 0x78;
        check("rtp bad version", !Rtp.isAudio(bad, bad.length));
        check("rtp short", Rtp.version(bad, 0) == -1
                && Rtp.payloadType(bad, 1) == -1
                && !Rtp.isAudio(bad, 1));
    }

    private static void testWsUrlValidation() {
        // wss + Discordホストのみ許可
        check("ws url gateway ok", wsUrlOk(
                "wss://gateway.discord.gg/?v=10&encoding=json"));
        check("ws url resume subdomain ok", wsUrlOk(
                "wss://gateway-us-east1-b.discord.gg/?v=10&encoding=json"));
        check("ws url voice media ok", wsUrlOk(
                "wss://c-abc123.discord.media:443/?v=8"));
        check("ws url plain ws rejected", !wsUrlOk(
                "ws://gateway.discord.gg/?v=10"));
        check("ws url http rejected", !wsUrlOk(
                "https://gateway.discord.gg/"));
        check("ws url evil host rejected", !wsUrlOk(
                "wss://evil.example.com/?v=10"));
        check("ws url suffix trick rejected", !wsUrlOk(
                "wss://discord.gg.evil.example.com/"));
        check("ws url prefix trick rejected", !wsUrlOk(
                "wss://evildiscord.gg/"));
        check("ws url userinfo rejected", !wsUrlOk(
                "wss://gateway.discord.gg@evil.example.com/"));
        check("ws url userinfo2 rejected", !wsUrlOk(
                "wss://user@gateway.discord.gg/"));
        check("ws url fragment rejected", !wsUrlOk(
                "wss://gateway.discord.gg/#frag"));
        check("ws url path rejected", !wsUrlOk(
                "wss://gateway.discord.gg/evil"));
        check("ws url voice channel path ok", wsUrlOk(
                "wss://seas.discord.media:443/123456789012345678/?v=8"));
        check("ws url voice channel path no slash ok", wsUrlOk(
                "wss://seas.discord.media:443/123456789012345678?v=8"));
        check("ws url ip rejected", !wsUrlOk("wss://127.0.0.1/"));
        check("ws url null rejected", !wsUrlOk(null));
    }

    private static boolean wsUrlOk(String url) {
        try {
            WsClient.validateDiscordWsUrl(url);
            return true;
        } catch (Exception e) {
            return false;
        }
    }

    private static void testJsonStrictness() {
        boolean rejected = false;
        try {
            Json.parse("{\"a\":\"x\ny\"}");
        } catch (IllegalArgumentException e) {
            rejected = true;
        }
        check("json raw control char in string rejected", rejected);
        Map<String, Object> msg = Json.obj(Json.parse(
                "{\"ssrc\":4294967296,\"port\":443}"));
        check("json integer overflow falls back",
                Json.integer(msg, "ssrc", -1) == -1
                        && Json.integer(msg, "port", -1) == 443);
    }

    private static void testLogRedact() {
        // :: の後にグループを挟むIPv4埋め込みも伏せる (第5回レビュー)
        String[] ips = {
                "::ffff:0:192.0.2.1", "::ffff:192.0.2.1",
                "::192.0.2.1", "64:ff9b::192.0.2.1",
                "1:2::ffff:0:192.0.2.1%eth0", "2001:db8::1",
                "fe80::1%wlan0", "192.0.2.1",
        };
        boolean allRedacted = true;
        for (String ip : ips) {
            String out = LogStore.redact("peer " + ip + " connected");
            if (!out.equals("peer <ip> connected")) {
                allRedacted = false;
                System.out.println("  redact leak: " + ip + " -> " + out);
            }
        }
        check("log redact ipv6/ipv4 forms", allRedacted);
        check("log redact keeps time",
                LogStore.redact("at 12:34:56 ok").equals("at 12:34:56 ok"));
    }

    private static void testOggOpusMuxer() {
        java.util.List<byte[]> packets = new java.util.ArrayList<>();
        packets.add(new byte[]{(byte) 0xfc, 1, 2, 3});
        packets.add(new byte[300]); // 255超えパケットのセグメント分割
        packets.add(new byte[]{(byte) 0xfc, 9});
        byte[] ogg = OggOpusMuxer.mux(
                OggOpusMuxer.opusHead16kMono(312), packets, 960, 312,
                960L * 3);
        check("ogg mux not null", ogg != null);
        check("ogg mux magic", ogg[0] == 'O' && ogg[1] == 'g'
                && ogg[2] == 'g' && ogg[3] == 'S');
        String head = new String(ogg, 0, Math.min(ogg.length, 128),
                StandardCharsets.ISO_8859_1);
        check("ogg mux OpusHead", head.contains("OpusHead"));
        // 全ページのCRC検証 + 最終ページEOS
        int pos = 0;
        int pages = 0;
        boolean crcOk = true;
        boolean eos = false;
        while (pos + 27 <= ogg.length) {
            int segments = ogg[pos + 26] & 0xFF;
            int bodyLen = 0;
            for (int i = 0; i < segments; i++) {
                bodyLen += ogg[pos + 27 + i] & 0xFF;
            }
            int pageLen = 27 + segments + bodyLen;
            byte[] page = Arrays.copyOfRange(ogg, pos, pos + pageLen);
            int stored = (page[22] & 0xFF) | ((page[23] & 0xFF) << 8)
                    | ((page[24] & 0xFF) << 16) | (page[25] << 24);
            page[22] = page[23] = page[24] = page[25] = 0;
            if (OggOpusMuxer.oggCrc(page, 0, page.length) != stored) {
                crcOk = false;
            }
            eos = (ogg[pos + 5] & 0x04) != 0;
            pos += pageLen;
            pages++;
        }
        check("ogg mux pages", pages == 5 && pos == ogg.length);
        check("ogg mux crc", crcOk);
        check("ogg mux eos on last page", eos);
        // csd-0正規化: 素のOpusHeadはそのまま、AOPUSHDR形式は
        // 埋め込まれたOpusHeadだけを取り出す
        byte[] plainHead = OggOpusMuxer.opusHead16kMono(312);
        check("normalize plain head",
                Arrays.equals(
                        OggOpusMuxer.normalizeOpusHead(plainHead),
                        plainHead));
        byte[] androidCsd0 = new byte[16 + plainHead.length + 3 + 48];
        System.arraycopy("AOPUSHDR".getBytes(StandardCharsets.US_ASCII),
                0, androidCsd0, 0, 8);
        androidCsd0[8] = (byte) (plainHead.length + 3);
        System.arraycopy(plainHead, 0, androidCsd0, 16,
                plainHead.length);
        check("normalize AOPUSHDR head",
                Arrays.equals(
                        OggOpusMuxer.normalizeOpusHead(androidCsd0),
                        plainHead));
        check("normalize garbage null",
                OggOpusMuxer.normalizeOpusHead(new byte[32]) == null
                        && OggOpusMuxer.normalizeOpusHead(null) == null);
        check("ogg mux empty packets null",
                OggOpusMuxer.mux(OggOpusMuxer.opusHead16kMono(0),
                        new java.util.ArrayList<>(), 960, 0, 0) == null);
    }

    private static void testChibiVoice() {
        check("chibi voice default mio",
                "mio".equals(ChibiVoice.normalize(null))
                        && "mio".equals(ChibiVoice.normalize(""))
                        && "mio".equals(ChibiVoice.normalize("unknown")));
        check("chibi voice yamato kept",
                "yamato".equals(ChibiVoice.normalize("yamato"))
                        && "mio".equals(ChibiVoice.normalize(" mio ")));
        // 24kHzモノラル -> 48kHzステレオ (各サンプル2フレーム複製)
        byte[] mono = {0x01, 0x02, (byte) 0xFE, (byte) 0xFF};
        byte[] stereo = ChibiVoice.pcm24MonoTo48Stereo(mono);
        check("chibi pcm conversion length", stereo.length == 16);
        check("chibi pcm conversion duplicates samples",
                stereo[0] == 0x01 && stereo[1] == 0x02
                        && stereo[2] == 0x01 && stereo[3] == 0x02
                        && stereo[4] == 0x01 && stereo[5] == 0x02
                        && stereo[8] == (byte) 0xFE
                        && stereo[9] == (byte) 0xFF
                        && stereo[14] == (byte) 0xFE
                        && stereo[15] == (byte) 0xFF);
        check("chibi pcm conversion empty",
                ChibiVoice.pcm24MonoTo48Stereo(null).length == 0
                        && ChibiVoice.pcm24MonoTo48Stereo(new byte[0]).length == 0
                        && ChibiVoice.pcm24MonoTo48Stereo(new byte[1]).length == 0);
    }
}
