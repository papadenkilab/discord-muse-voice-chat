import io.github.papadenkilab.discordmusevoice.BridgeServer;
import io.github.papadenkilab.discordmusevoice.BridgeStore;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/**
 * BridgeServer のデスクトップ単体テスト (APKには含まれない)。
 * 実行: javac -d /tmp/vrtest src/io/github/papadenkilab/discordmusevoice/BridgeStore.java \
 *         src/io/github/papadenkilab/discordmusevoice/BridgeServer.java tests/BridgeServerTest.java
 *       java -cp /tmp/vrtest BridgeServerTest
 */
public class BridgeServerTest {
    static int passed = 0;
    static int failed = 0;
    static String base;
    static final String TOKEN = "test-bridge-token-0123456789";

    public static void main(String[] args) throws Exception {
        File dir = Files.createTempDirectory("vrtest").toFile();
        BridgeStore store = new BridgeStore(dir);
        BridgeServer server = new BridgeServer(store, TOKEN, "127.0.0.1", 0,
                line -> System.out.println("  " + line));
        server.start();
        base = "http://127.0.0.1:" + server.getPort();
        try {
            storeChecks();
            // loopback HTTP が使えない環境向けにストア単体だけ実行できる
            if (args.length == 0 || !"store-only".equals(args[0])) {
                run();
            }
        } finally {
            server.shutdown();
        }
        System.out.println("passed=" + passed + " failed=" + failed);
        if (failed > 0) System.exit(1);
    }

    static void run() throws Exception {
        // 認証なし -> 401
        Resp r = req("GET", "/api/voice_bridge/health", null, null, null);
        check("health without auth is 401", r.status == 401);
        // 誤トークン -> 401
        r = req("GET", "/api/voice_bridge/health", "wrong-token-0123456789",
                null, null);
        check("health with wrong token is 401", r.status == 401);
        // health OK (/api あり・なし両方)
        r = req("GET", "/api/voice_bridge/health", TOKEN, null, null);
        check("health ok", r.status == 200 && r.body.contains("\"status\":\"ok\""));
        check("health version 0.1.3", r.body.contains("\"version\":\"0.1.3\""));
        check("health marks discord_voice not_started",
                r.body.contains("\"discord_voice\":\"not_started\""));
        r = req("GET", "/voice_bridge/health", TOKEN, null, null);
        check("health without /api ok", r.status == 200);

        // after 未指定の一覧は空 + latest_id (空でも高水位で 0 に戻らない)
        r = req("GET", "/api/voice_bridge/utterances", TOKEN, null, null);
        check("list without after is empty with high-water latest_id",
                r.status == 200 && r.body.contains("\"utterances\":[]")
                        && !r.body.contains("\"latest_id\":\"0\"")
                        && Long.parseLong(extractLatest(r.body)) > 0);

        // 不正な after/wait は全件返却・待ちなしに落とさず 400
        for (String bad : new String[]{
                "/api/voice_bridge/utterances?after=garbage",
                "/api/voice_bridge/utterances?after=-1",
                "/api/voice_bridge/utterances?after=",
                "/api/voice_bridge/utterances?after=1.5",
                "/api/voice_bridge/utterances?after=0&wait=abc",
                "/api/voice_bridge/utterances?after=0&wait=-1",
                "/api/voice_bridge/utterances?after=0&wait=NaN",
                "/api/voice_bridge/utterances?after=0&wait=Infinity"}) {
            r = req("GET", bad, TOKEN, null, null);
            check("invalid after/wait rejected 400: " + bad, r.status == 400);
        }

        // utterance 投稿 (wav)
        byte[] wav = makeWav();
        String boundary = "----testboundary1234";
        byte[] mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "テスト話者"}, {"seconds", "1.5"},
                        {"user_id", "123456789012345678"},
                        {"client_id", "utt-client-1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("utterance post ok", r.status == 200 && r.body.contains("\"id\":"));
        String uttId = extractId(r.body);

        // 一覧 after=0 で取得、名前・秒数が入る
        r = req("GET", "/api/voice_bridge/utterances?after=0", TOKEN, null, null);
        check("utterance listed", r.body.contains("テスト話者")
                && r.body.contains("\"seconds\":1.5")
                && r.body.contains("\"user_id\":\"123456789012345678\"")
                && !r.body.contains("client_id"));

        // client_id 冪等: 同じ client_id の再送は同じIDで二重登録しない
        mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "別名"}, {"seconds", "9"},
                        {"client_id", "utt-client-1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("utterance client_id deduped",
                r.status == 200 && extractId(r.body).equals(uttId));
        r = req("GET", "/api/voice_bridge/utterances?after=0", TOKEN, null, null);
        check("deduped utterance not double-listed",
                !r.body.contains("別名"));

        // 不正な user_id は 400
        mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "x"}, {"user_id", "not-a-number"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("invalid user_id rejected 400", r.status == 400);
        // ファイル取得が一致
        Resp fr = reqBytes("GET", "/api/voice_bridge/utterance/" + uttId,
                TOKEN, null, null);
        check("utterance file roundtrip", fr.status == 200
                && fr.bytes.length == wav.length
                && fr.contentType.contains("audio/wav"));

        // wav でない utterance は 400
        mp = multipart(boundary, "x.wav", "not wav".getBytes(StandardCharsets.UTF_8),
                new String[][]{{"name", "x"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("non-audio utterance rejected", r.status == 400
                && r.body.contains("not a wav or ogg opus file"));

        // utterance 投稿 (ogg opus) と取得
        byte[] uttOpus = makeOggOpus();
        mp = multipart(boundary, "utterance.opus", uttOpus,
                new String[][]{{"name", "圧縮話者"}, {"seconds", "2"},
                        {"client_id", "utt-opus-1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("opus utterance post ok", r.status == 200
                && r.body.contains("\"content_type\":\"audio/opus\""));
        String opusUttId = extractId(r.body);
        fr = reqBytes("GET", "/api/voice_bridge/utterance/" + opusUttId,
                TOKEN, null, null);
        check("opus utterance file roundtrip", fr.status == 200
                && fr.bytes.length == uttOpus.length
                && fr.contentType.contains("audio/opus"));
        r = req("GET", "/api/voice_bridge/utterances?after=0", TOKEN,
                null, null);
        check("opus utterance listed with filename",
                r.body.contains("\"filename\":\"" + opusUttId + ".opus\""));

        // reply 投稿 (ogg opus) と取得
        byte[] opus = makeOggOpus();
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "こんにちは"}, {"in_reply_to", uttId},
                        {"client_id", "reply-client-1"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("reply post ok", r.status == 200
                && r.body.contains("\"content_type\":\"audio/ogg\""));
        String replyId = extractId(r.body);
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "再送"}, {"client_id", "reply-client-1"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("reply client_id deduped",
                r.status == 200 && extractId(r.body).equals(replyId));

        // idempotency_key (ワーカー形式: フィールド+ヘッダー同値) 冪等
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "冪等返答"}, {"in_reply_to", uttId},
                        {"idempotency_key", "hybrid-testkey0001"}});
        r = reqIdem("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp,
                "hybrid-testkey0001");
        check("reply idempotency_key post ok", r.status == 200);
        String idemReplyId = extractId(r.body);
        // 再送 (フィールドのみ) は同じIDで二重登録しない
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "冪等再送"},
                        {"idempotency_key", "hybrid-testkey0001"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("reply idempotency_key field deduped",
                r.status == 200 && extractId(r.body).equals(idemReplyId));
        // 再送 (ヘッダーのみ) も同じID
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "冪等再送2"}});
        r = reqIdem("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp,
                "hybrid-testkey0001");
        check("reply Idempotency-Key header deduped",
                r.status == 200 && extractId(r.body).equals(idemReplyId));
        r = req("GET", "/api/voice_bridge/replies?after=0", TOKEN, null, null);
        check("deduped reply not double-listed (no double playback)",
                r.body.contains("冪等返答") && !r.body.contains("冪等再送")
                        && !r.body.contains("idempotency_key"));
        // フィールドとヘッダーの不一致は400
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "不一致"},
                        {"idempotency_key", "hybrid-aaa"}});
        r = reqIdem("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp,
                "hybrid-bbb");
        check("idempotency key mismatch rejected 400", r.status == 400);
        // client_id と idempotency_key の食い違いも400 (同一キー空間)
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "不一致2"},
                        {"client_id", "hybrid-ccc"},
                        {"idempotency_key", "hybrid-ddd"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("client_id/idempotency_key differ rejected 400",
                r.status == 400);
        // 形式不正キー (空白入り) は400
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "不正キー"},
                        {"idempotency_key", "bad key"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("malformed idempotency_key rejected 400", r.status == 400);
        // event の小数キーは400 (Python版は int のみ文字列化する)
        r = req("POST", "/api/voice_bridge/event", TOKEN,
                "application/json",
                "{\"type\":\"left\",\"idempotency_key\":1.5}"
                        .getBytes(StandardCharsets.UTF_8));
        check("float idempotency_key rejected 400", r.status == 400);
        // 別キーは新規登録
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "別キー返答"},
                        {"idempotency_key", "hybrid-testkey0002"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("different idempotency_key is new reply",
                r.status == 200 && !extractId(r.body).equals(idemReplyId));
        r = req("GET", "/api/voice_bridge/replies?after=0", TOKEN, null, null);
        check("reply listed", r.body.contains("こんにちは")
                && r.body.contains("\"in_reply_to\":\"" + uttId + "\""));
        fr = reqBytes("GET", "/api/voice_bridge/reply/" + replyId,
                TOKEN, null, null);
        check("reply file roundtrip", fr.status == 200
                && fr.bytes.length == opus.length);

        // 不正な reply は 400
        mp = multipart(boundary, "x.mp3", "ID3....".getBytes(StandardCharsets.UTF_8),
                new String[][]{{"text", "x"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("non-audio reply rejected", r.status == 400);

        // text返答 (delivery=text、fileなし): 端末内chibi合成用
        mp = multipartFields(boundary, new String[][]{
                {"text", "テキスト返答です。"}, {"in_reply_to", uttId},
                {"delivery", "text"}, {"idempotency_key", "hybrid-text-1"}});
        r = reqIdem("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp,
                "hybrid-text-1");
        check("text reply post ok", r.status == 200
                && r.body.contains("\"delivery\":\"text\"")
                && r.body.contains("\"filename\":null")
                && r.body.contains("\"content_type\":\"text/plain\""));
        String textReplyId = extractId(r.body);
        // 同じ冪等キーの再送は重複保存しない
        r = reqIdem("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp,
                "hybrid-text-1");
        check("text reply idempotency deduped",
                r.status == 200 && extractId(r.body).equals(textReplyId));
        // 一覧に delivery=text で出る。音声返答は delivery=audio
        r = req("GET", "/api/voice_bridge/replies?after=0", TOKEN, null, null);
        check("text reply listed with delivery text",
                r.body.contains("\"delivery\":\"text\"")
                        && r.body.contains("テキスト返答です。"));
        check("audio reply listed with delivery audio",
                r.body.contains("\"delivery\":\"audio\""));
        // text返答の音声ファイル取得は404
        fr = reqBytes("GET", "/api/voice_bridge/reply/" + textReplyId,
                TOKEN, null, null);
        check("text reply file is 404", fr.status == 404);
        // 空文のtext返答は400 (ワーカーがaudioへフォールバックできる)
        mp = multipartFields(boundary, new String[][]{
                {"text", "  "}, {"delivery", "text"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("empty text reply rejected", r.status == 400);
        // deliveryなし・fileなしは従来どおり400
        mp = multipartFields(boundary, new String[][]{{"text", "x"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("reply without file or delivery rejected", r.status == 400);
        // delivery=text でも file があれば音声返答として扱う (HA統合と同一)
        mp = multipart(boundary, "reply.ogg", opus,
                new String[][]{{"text", "音声優先"}, {"delivery", "text"}});
        r = req("POST", "/api/voice_bridge/reply", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("delivery text with file is audio reply", r.status == 200
                && r.body.contains("\"delivery\":\"audio\""));

        // event 投稿と payload (type が payload から除かれる)
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                ("{\"type\":\"joined\",\"names\":[\"誰か\"],"
                        + "\"user_ids\":[\"111111111111111111\","
                        + "\"222222222222222222\"],"
                        + "\"client_id\":\"evt-client-1\"}")
                        .getBytes(StandardCharsets.UTF_8));
        check("event post ok", r.status == 200);
        String eventId = extractId(r.body);
        // client_id 冪等: 再送は同じID
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                "{\"type\":\"joined\",\"client_id\":\"evt-client-1\"}"
                        .getBytes(StandardCharsets.UTF_8));
        check("event client_id deduped",
                r.status == 200 && extractId(r.body).equals(eventId));
        // event idempotency_key 冪等 (payload に残さない)
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                ("{\"type\":\"left\","
                        + "\"idempotency_key\":\"hybrid-evt-1\"}")
                        .getBytes(StandardCharsets.UTF_8));
        check("event idempotency_key post ok", r.status == 200);
        String idemEventId = extractId(r.body);
        r = reqIdem("POST", "/api/voice_bridge/event", TOKEN,
                "application/json",
                "{\"type\":\"left\"}".getBytes(StandardCharsets.UTF_8),
                "hybrid-evt-1");
        check("event Idempotency-Key header deduped",
                r.status == 200 && extractId(r.body).equals(idemEventId));
        // utterance idempotency_key 冪等
        mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "冪等話者"},
                        {"idempotency_key", "hybrid-utt-1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("utterance idempotency_key post ok", r.status == 200);
        String idemUttId = extractId(r.body);
        mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "冪等話者再送"},
                        {"idempotency_key", "hybrid-utt-1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("utterance idempotency_key deduped",
                r.status == 200 && extractId(r.body).equals(idemUttId));
        r = req("GET", "/api/voice_bridge/events?after=0", TOKEN, null, null);
        check("event listed with user_ids, payload without type/client_id",
                r.body.contains("\"type\":\"joined\"")
                        && r.body.contains("\"user_ids\":[\"111111111111111111\"")
                        && r.body.contains("\"payload\":{\"names\":[\"誰か\"],"
                                + "\"user_ids\":[\"111111111111111111\"")
                        && !r.body.contains("client_id")
                        && !r.body.contains("idempotency_key"));
        // type なし event は 400、不正JSONも 400
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                "{\"name\":\"x\"}".getBytes(StandardCharsets.UTF_8));
        check("event without type rejected", r.status == 400
                && r.body.contains("type is required"));
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                "not json".getBytes(StandardCharsets.UTF_8));
        check("invalid json event rejected", r.status == 400);

        // 存在しないファイル・経路は 404
        r = req("GET", "/api/voice_bridge/utterance/999999999", TOKEN, null, null);
        check("missing utterance 404", r.status == 404);
        r = req("GET", "/api/voice_bridge/nope", TOKEN, null, null);
        check("unknown route 404", r.status == 404);

        // event サイズ上限 (Python版と同一の16KB。保存上限超は400、
        // 本文上限 16KB+4KB 超は413)
        StringBuilder midEvent = new StringBuilder("{\"type\":\"x\",\"data\":\"");
        for (int i = 0; i < 17000; i++) midEvent.append('a');
        midEvent.append("\"}");
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                midEvent.toString().getBytes(StandardCharsets.UTF_8));
        check("event payload over 16KB rejected 400", r.status == 400);
        StringBuilder bigEvent = new StringBuilder("{\"type\":\"x\",\"data\":\"");
        for (int i = 0; i < 70000; i++) bigEvent.append('a');
        bigEvent.append("\"}");
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                bigEvent.toString().getBytes(StandardCharsets.UTF_8));
        check("oversized event rejected 413", r.status == 413);

        // 深いネストJSON event は StackOverflow せず400
        StringBuilder deep = new StringBuilder("{\"type\":\"x\",\"d\":");
        for (int i = 0; i < 500; i++) deep.append('[');
        for (int i = 0; i < 500; i++) deep.append(']');
        deep.append('}');
        r = req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                deep.toString().getBytes(StandardCharsets.UTF_8));
        check("deep nested event rejected 400", r.status == 400);

        // seconds=NaN は不正JSONを出さず 0.0 になる
        mp = multipart(boundary, "utterance.wav", wav,
                new String[][]{{"name", "nan"}, {"seconds", "NaN"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("utterance seconds NaN accepted sanitized", r.status == 200);
        r = req("GET", "/api/voice_bridge/utterances?after=0", TOKEN, null, null);
        check("seconds NaN not in json",
                !r.body.contains("NaN") && r.body.contains("\"seconds\":0.0"));

        // multipart: ファイル末尾・フィールド末尾の "--" を切り詰めない
        byte[] wavDash = new byte[wav.length + 2];
        System.arraycopy(wav, 0, wavDash, 0, wav.length);
        wavDash[wav.length] = '-';
        wavDash[wav.length + 1] = '-';
        mp = multipart(boundary, "utterance.wav", wavDash,
                new String[][]{{"name", "dash--"}, {"seconds", "1"}});
        r = req("POST", "/api/voice_bridge/utterance", TOKEN,
                "multipart/form-data; boundary=" + boundary, mp);
        check("multipart trailing -- utterance accepted", r.status == 200);
        String dashId = extractId(r.body);
        fr = reqBytes("GET", "/api/voice_bridge/utterance/" + dashId,
                TOKEN, null, null);
        boolean dashExact = fr.bytes.length == wavDash.length;
        if (dashExact) {
            for (int i = 0; i < wavDash.length; i++) {
                if (fr.bytes[i] != wavDash[i]) { dashExact = false; break; }
            }
        }
        check("multipart file ending -- not truncated", dashExact);
        r = req("GET", "/api/voice_bridge/utterances?after=0", TOKEN, null, null);
        check("multipart field ending -- not truncated",
                r.body.contains("dash--"));

        // health の discord_voice はJSONエスケープされる
        BridgeServer.discordVoiceStatus = "bad\"status\\x";
        r = req("GET", "/api/voice_bridge/health", TOKEN, null, null);
        check("health discord_voice escaped",
                r.body.contains("\"discord_voice\":\"bad\\\"status\\\\x\""));
        BridgeServer.discordVoiceStatus = "not_started";

        // 認証前は本文を読まない: 本文を送らなくても401が返る
        check("unauthorized answered before body read",
                unauthorizedBeforeBody());

        // ロングポーリング: 新着が来たら wait 前に返る
        r = req("GET", "/api/voice_bridge/events", TOKEN, null, null);
        final String latest = extractLatest(r.body);
        Thread poster = new Thread(() -> {
            try {
                Thread.sleep(300);
                req("POST", "/api/voice_bridge/event", TOKEN, "application/json",
                        "{\"type\":\"left\"}".getBytes(StandardCharsets.UTF_8));
            } catch (Exception ignored) { }
        });
        poster.start();
        long t0 = System.currentTimeMillis();
        r = req("GET", "/api/voice_bridge/events?after=" + latest + "&wait=10",
                TOKEN, null, null);
        long elapsed = System.currentTimeMillis() - t0;
        check("long poll wakes on new event",
                r.body.contains("\"type\":\"left\"") && elapsed < 5000);
        poster.join();

        // ロングポーリング: 新着なしは wait で戻る
        t0 = System.currentTimeMillis();
        r = req("GET", "/api/voice_bridge/events?after=999999999999&wait=1",
                TOKEN, null, null);
        elapsed = System.currentTimeMillis() - t0;
        check("long poll times out", r.status == 200
                && r.body.contains("\"events\":[]") && elapsed >= 900);

        // 認証失敗レート制限: 連続失敗で429、正しいトークンは通る
        int lastStatus = 0;
        for (int i = 0; i < 15; i++) {
            Resp fr2 = req("GET", "/api/voice_bridge/health",
                    "wrong-token-0123456789", null, null);
            lastStatus = fr2.status;
        }
        check("auth failures rate limited 429", lastStatus == 429);
        // 制限判定は認証より前。制限中は正しいトークンでも 429
        // (総当たりの成否判定そのものを止めるため)。
        r = req("GET", "/api/voice_bridge/health", TOKEN, null, null);
        check("correct token also 429 while rate limited", r.status == 429);
    }

    /** Content-Length だけ宣言して本文を送らず、401が返るか見る。 */
    static boolean unauthorizedBeforeBody() throws Exception {
        int port = Integer.parseInt(base.substring(base.lastIndexOf(':') + 1));
        try (java.net.Socket socket = new java.net.Socket("127.0.0.1", port)) {
            socket.setSoTimeout(5000);
            OutputStream out = socket.getOutputStream();
            out.write(("POST /api/voice_bridge/utterance HTTP/1.1\r\n"
                    + "Host: 127.0.0.1\r\n"
                    + "Authorization: Bearer wrong-token-0123456789\r\n"
                    + "Content-Length: 1000000\r\n\r\n")
                    .getBytes(StandardCharsets.US_ASCII));
            out.flush();
            byte[] buf = new byte[4096];
            int n = socket.getInputStream().read(buf);
            if (n <= 0) return false;
            String resp = new String(buf, 0, n, StandardCharsets.US_ASCII);
            return resp.contains(" 401");
        }
    }

    /** 孤児掃除・期限切れのストア単体確認。 */
    static void storeChecks() throws Exception {
        File dir = Files.createTempDirectory("vrstore").toFile();
        File uttDir = new File(dir, "utterances");
        //noinspection ResultOfMethodCallIgnored
        uttDir.mkdirs();
        File orphan = new File(uttDir, "12345.wav");
        Files.write(orphan.toPath(), new byte[100]);
        // 生成名でないファイルは孤児掃除で消さない
        File keep1 = new File(uttDir, "notes.txt");
        File keep2 = new File(uttDir, "12345.txt");
        File keep3 = new File(uttDir, "0123.wav");
        File keep4 = new File(uttDir, "999.mp3");
        for (File f : new File[]{keep1, keep2, keep3, keep4}) {
            Files.write(f.toPath(), new byte[10]);
        }
        File repDir = new File(dir, "replies");
        repDir.mkdirs();
        File repOrphan = new File(repDir, "67890.opus");
        Files.write(repOrphan.toPath(), new byte[10]);
        BridgeStore store = new BridgeStore(dir);
        check("orphan file cleaned on startup", !orphan.exists());
        check("reply orphan cleaned on startup", !repOrphan.exists());
        check("non-generated files survive orphan cleanup",
                keep1.exists() && keep2.exists() && keep3.exists()
                        && keep4.exists());
        // event 本文上限は読み取り前に経路で絞られる
        check("event body read cap is 16KB+4KB",
                BridgeServer.maxBodyBytesFor("POST", "/voice_bridge/event")
                        == BridgeStore.MAX_EVENT_PAYLOAD_BYTES + 4096
                        && BridgeServer.MAX_EVENT_BODY_BYTES
                                == BridgeStore.MAX_EVENT_PAYLOAD_BYTES + 4096);
        check("utterance body read cap stays large",
                BridgeServer.maxBodyBytesFor("POST", "/voice_bridge/utterance")
                        > BridgeServer.MAX_EVENT_BODY_BYTES);

        // wav ヘッダー検証: 細工wavは保存前に弾く
        byte[][] badWavs = {
            makeWav(0, 16000, 16, 1, 3200),      // チャンネル0
            makeWav(8, 48000, 16, 1, 3200),      // チャンネル過多
            makeWav(1, 100, 16, 1, 3200),        // 低レート細工
            makeWav(1, 999999, 16, 1, 3200),     // 高レート
            makeWav(1, 16000, 12, 1, 3200),      // サンプル幅不正
            makeWav(1, 16000, 16, 3, 3200),      // float は32bitのみ
            makeWav(1, 16000, 16, 6, 3200),      // a-law 対象外
            makeWav(1, 16000, 16, 1, 0),         // data 空
        };
        for (byte[] bad : badWavs) {
            boolean badRejected = false;
            try {
                store.addUtterance(bad, "x", 1.0);
            } catch (BridgeStore.StorageException e) {
                badRejected = true;
            }
            check("crafted wav utterance rejected", badRejected);
            badRejected = false;
            try {
                store.addReply(bad, "x", null, "reply.wav");
            } catch (BridgeStore.StorageException e) {
                badRejected = true;
            }
            check("crafted wav reply rejected", badRejected);
        }
        // 宣言サイズが実データを超える wav
        byte[] truncated = makeWav();
        putLe32(truncated, 40, 1000000);
        boolean truncRejected = false;
        try {
            store.addUtterance(truncated, "x", 1.0);
        } catch (BridgeStore.StorageException e) {
            truncRejected = true;
        }
        check("truncated wav rejected", truncRejected);
        check("valid wav reply accepted",
                store.addReply(makeWav(2, 48000, 16, 1, 3840),
                        "x", null, "reply.wav") != null);

        BridgeStore.Item item = store.addUtterance(makeWav(), "x", 1.0);
        File stored = new File(uttDir, item.filename);
        check("stored utterance exists", stored.isFile());
        check("fileInfo returns fresh item",
                store.fileInfo("utterances", String.valueOf(item.id)) != null);
        item.tsMs = System.currentTimeMillis() - BridgeStore.MAX_AGE_MS - 1000;
        check("fileInfo hides expired item",
                store.fileInfo("utterances", String.valueOf(item.id)) == null);
        check("expired file deleted", !stored.exists());
        check("counts excludes expired",
                store.counts().get("utterances") == 0);

        boolean rejected = false;
        try {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < BridgeStore.MAX_EVENT_PAYLOAD_BYTES + 1; i++) {
                sb.append('a');
            }
            store.addEvent("x", sb.toString());
        } catch (BridgeStore.StorageException e) {
            rejected = true;
        }
        check("store rejects oversized event payload", rejected);

        // ID単調性: 再起動 (ストア再生成) 後も発行済みIDへ巻き戻らない
        File dir2 = Files.createTempDirectory("vrseq").toFile();
        BridgeStore store1 = new BridgeStore(dir2);
        BridgeStore.Item e1 = store1.addEvent("joined", null);
        BridgeStore.Item e2 = store1.addEvent("left", null);
        check("ids increase", e2.id > e1.id);
        BridgeStore store2 = new BridgeStore(dir2);
        BridgeStore.Item e3 = store2.addEvent("joined", null);
        check("id does not rewind after restart", e3.id > e2.id);
        BridgeStore store3 = new BridgeStore(dir2);
        BridgeStore.Item e4 = store3.addEvent("left", null);
        check("id keeps increasing across restarts", e4.id > e3.id);

        // seqファイル破損時は黙って0へ戻さず失敗する
        Files.write(new File(dir2, "seq.txt").toPath(),
                "broken".getBytes(StandardCharsets.US_ASCII));
        boolean seqRejected = false;
        try {
            new BridgeStore(dir2);
        } catch (IllegalStateException e) {
            seqRejected = true;
        }
        check("corrupt seq file fails closed", seqRejected);
        // seq破損時は掃除より先に止まる (孤児を消してから失敗しない)
        File dirSeq = Files.createTempDirectory("vrseqbad").toFile();
        File seqUtt = new File(dirSeq, "utterances");
        seqUtt.mkdirs();
        File seqOrphan = new File(seqUtt, "424242.wav");
        Files.write(seqOrphan.toPath(), new byte[10]);
        Files.write(new File(dirSeq, "seq.txt").toPath(),
                "broken".getBytes(StandardCharsets.US_ASCII));
        boolean seqBadRejected = false;
        try {
            new BridgeStore(dirSeq);
        } catch (IllegalStateException e) {
            seqBadRejected = true;
        }
        check("corrupt seq fails before orphan cleanup",
                seqBadRejected && seqOrphan.exists());

        // latest_id 高水位: 空でも0でなく、期限切れで消えても巻き戻らない
        File dir3 = Files.createTempDirectory("vrhw").toFile();
        BridgeStore hw = new BridgeStore(dir3);
        check("empty latest_id is high-water not zero",
                Long.parseLong(hw.listAfter("events", null).latestId) > 0);
        BridgeStore.Item ev = hw.addEvent("joined",
                "{\"names\":[\"x\"],\"user_ids\":[\"333333333333333333\"]}",
                "evt-hw-1",
                java.util.Collections.singletonList("333333333333333333"));
        String evJson = BridgeStore.publicJson("events", ev);
        check("event public json has user_ids, no client_id",
                evJson.contains("\"user_ids\":[\"333333333333333333\"]")
                        && !evJson.contains("client_id"));
        BridgeStore.Item ev2 = hw.addEvent("joined", null, "evt-hw-1", null);
        check("store event client_id deduped", ev2.id == ev.id);
        ev.tsMs = System.currentTimeMillis() - BridgeStore.MAX_AGE_MS - 1000;
        BridgeStore.ListResult afterExpiry = hw.listAfter("events", null);
        check("latest_id does not rewind after expiry",
                afterExpiry.items.isEmpty()
                        && Long.parseLong(afterExpiry.latestId) == ev.id);
        // utterance の user_id 公開 + client_id 冪等 (ストア単体)
        BridgeStore.Item u1 = hw.addUtterance(makeWav(), "x", 1.0,
                "444444444444444444", "utt-hw-1");
        BridgeStore.Item u2 = hw.addUtterance(makeWav(), "y", 2.0,
                "555555555555555555", "utt-hw-1");
        check("store utterance client_id deduped", u2.id == u1.id);
        // idempotency_key 冪等 (ストア単体、reply/utterance/event)
        BridgeStore.Item rp1 = hw.addReply(makeOggOpus(), "冪等", null,
                "reply.ogg", null, "hybrid-store-1");
        BridgeStore.Item rp2 = hw.addReply(makeOggOpus(), "再送", null,
                "reply.ogg", null, "hybrid-store-1");
        check("store reply idempotency_key deduped", rp2.id == rp1.id);
        check("store deduped reply listed once",
                hw.listAfter("replies", "0").items.size() == 1);
        BridgeStore.Item rp3 = hw.addReply(makeOggOpus(), "別キー", null,
                "reply.ogg", null, "hybrid-store-2");
        check("store different idempotency_key is new", rp3.id != rp1.id);
        // client_id と idempotency_key は同じキー空間 (HA統合・
        // Python版relayと同一): 綴りを変えた再送も重複扱い
        BridgeStore.Item rp4 = hw.addReply(makeOggOpus(), "同値別綴り", null,
                "reply.ogg", "hybrid-store-1", null);
        check("client_id/idempotency_key same namespace",
                rp4.id == rp1.id);
        // client_id と idempotency_key が食い違う場合は拒否
        boolean differRejected = false;
        try {
            hw.addReply(makeOggOpus(), "x", null, "reply.ogg",
                    "key-a", "key-b");
        } catch (BridgeStore.StorageException e) {
            differRejected = true;
        }
        check("differing client_id/idempotency_key rejected",
                differRejected);
        // 形式不正キー (空白・改行・非ASCII) は切り詰め/破棄せず拒否
        for (String bad : new String[]{"bad key", "bad\nkey", "キー"}) {
            boolean badRejected = false;
            try {
                hw.addReply(makeOggOpus(), "x", null, "reply.ogg",
                        null, bad);
            } catch (BridgeStore.StorageException e) {
                badRejected = true;
            }
            check("malformed idempotency_key rejected: "
                    + bad.replace("\n", "\\n"), badRejected);
        }
        // client_id も同じ検証 (旧: 100文字切り詰めで別キーが衝突した)
        StringBuilder longClient = new StringBuilder();
        for (int i = 0; i < BridgeStore.MAX_IDEMPOTENCY_KEY_CHARS + 1; i++) {
            longClient.append('c');
        }
        boolean longClientRejected = false;
        try {
            hw.addReply(makeOggOpus(), "x", null, "reply.ogg",
                    longClient.toString(), null);
        } catch (BridgeStore.StorageException e) {
            longClientRejected = true;
        }
        check("overlong client_id rejected (not truncated)",
                longClientRejected);
        BridgeStore.Item u3 = hw.addUtterance(makeWav(), "x", 1.0,
                null, null, "hybrid-utt-store");
        BridgeStore.Item u4 = hw.addUtterance(makeWav(), "y", 1.0,
                null, null, "hybrid-utt-store");
        check("store utterance idempotency_key deduped", u4.id == u3.id);
        BridgeStore.Item eIdem1 = hw.addEvent("left", null, null, null,
                "hybrid-evt-store");
        BridgeStore.Item eIdem2 = hw.addEvent("left", null, null, null,
                "hybrid-evt-store");
        check("store event idempotency_key deduped",
                eIdem2.id == eIdem1.id);
        // 長すぎるキーは切り詰めず拒否
        StringBuilder longKey = new StringBuilder();
        for (int i = 0; i < BridgeStore.MAX_IDEMPOTENCY_KEY_CHARS + 1; i++) {
            longKey.append('k');
        }
        boolean longKeyRejected = false;
        try {
            hw.addReply(makeOggOpus(), "x", null, "reply.ogg", null,
                    longKey.toString());
        } catch (BridgeStore.StorageException e) {
            longKeyRejected = true;
        }
        check("overlong idempotency_key rejected", longKeyRejected);
        check("utterance public json has user_id, no client_id",
                BridgeStore.publicJson("utterances", u1)
                        .contains("\"user_id\":\"444444444444444444\"")
                        && !BridgeStore.publicJson("utterances", u1)
                                .contains("client_id"));
        check("event payload limit is 16KB (python parity)",
                BridgeStore.MAX_EVENT_PAYLOAD_BYTES == 16 * 1024);
        boolean afterRejected = false;
        try {
            hw.listAfter("events", "garbage");
        } catch (IllegalArgumentException e) {
            afterRejected = true;
        }
        check("store rejects invalid after", afterRejected);

        // bridge_token検証: ワーカー / Python版relayと整合
        // (空白・非ASCII・プレースホルダ・弱い反復を拒否)
        String[] badTokens = {
                null, "", "short-token",
                "has space token 123456", "tab\ttoken-1234567890",
                "あいうえおかきくけこさしすせそたちつてと",
                "change-me-please-123456", "changeme-please-1234567",
                "your-token-here-123456", "your_token_here_123456",
                "<your-token-here-1234>", "placeholder-token-1234",
                "example-token-12345678", "replace-me-please-1234",
                "todo-replace-this-12345", "xxxxxxxxxxxxxxxxxxxx",
                "xxxxxxxx-1234567890abcd",
                "aaaaaaaaaaaaaaaaaaaaaaaa", "abababababababababab",
        };
        boolean allBadRejected = true;
        for (String bad : badTokens) {
            if (BridgeServer.bridgeTokenError(bad) == null) {
                allBadRejected = false;
                System.out.println("  accepted bad token: " + bad);
            }
        }
        check("weak/placeholder bridge tokens rejected", allBadRejected);
        StringBuilder longToken = new StringBuilder();
        for (int i = 0; i < BridgeServer.MAX_BRIDGE_TOKEN_LENGTH + 1; i++) {
            longToken.append((char) ('a' + (i % 26)));
        }
        check("overlong bridge token rejected",
                BridgeServer.bridgeTokenError(longToken.toString()) != null);
        // 部分一致で弾かない: 定型句を含むだけの正規トークンは通る
        check("legit bridge tokens accepted",
                BridgeServer.bridgeTokenError(TOKEN) == null
                        && BridgeServer.bridgeTokenError(
                                "aB3todoXyZ9exampleQwErTy12") == null
                        && BridgeServer.bridgeTokenError(
                                "XxxxxY8kQ2mZpL4vN7sR1tW") == null
                        && BridgeServer.bridgeTokenError(
                                "abc<def>ghi1234567890XYZ") == null);
        boolean weakServerRejected = false;
        try {
            new BridgeServer(hw, "aaaaaaaaaaaaaaaaaaaaaaaa",
                    "127.0.0.1", 0, null);
        } catch (IllegalArgumentException e) {
            weakServerRejected = true;
        }
        check("server refuses weak bridge token", weakServerRejected);

        // レート制限器: 10回で制限 (Python版relayと整合。旧版は11回目)
        BridgeServer.AuthRateLimiter limiter =
                new BridgeServer.AuthRateLimiter();
        long now = 1_000_000L;
        boolean limitedEarly = false;
        for (int i = 0; i < BridgeServer.MAX_AUTH_FAILURES - 1; i++) {
            if (limiter.recordFailure("10.0.0.1", now)) limitedEarly = true;
        }
        check("not limited before 10th failure",
                !limitedEarly && !limiter.isLimited("10.0.0.1", now));
        check("limited at 10th failure",
                limiter.recordFailure("10.0.0.1", now)
                        && limiter.isLimited("10.0.0.1", now));
        check("other ip not limited", !limiter.isLimited("10.0.0.2", now));
        check("limit expires after window",
                !limiter.isLimited("10.0.0.1",
                        now + BridgeServer.AUTH_FAILURE_WINDOW_MS + 1));
        // IP数を上限超えまで増やしても、制限中IPの履歴が全消去されない
        BridgeServer.AuthRateLimiter limiter2 =
                new BridgeServer.AuthRateLimiter();
        for (int i = 0; i < BridgeServer.MAX_AUTH_FAILURES; i++) {
            limiter2.recordFailure("10.9.9.9", now);
        }
        for (int i = 0; i < BridgeServer.MAX_TRACKED_IPS + 100; i++) {
            limiter2.recordFailure("192.168." + (i / 256) + "." + (i % 256),
                    now + i);
        }
        check("tracked ips bounded",
                limiter2.trackedIps() <= BridgeServer.MAX_TRACKED_IPS);
        check("limited ip history survives ip flood",
                limiter2.isLimited("10.9.9.9", now + 200));

        // text返答ストア: 保存・順序・冪等・公開JSON (HA統合と同一契約)
        File dirText = Files.createTempDirectory("vrtext").toFile();
        BridgeStore textStore = new BridgeStore(dirText);
        BridgeStore.Item audio1 = textStore.addReply(makeWav(), "音声1",
                null, "reply.wav", null, "hybrid-audio-1");
        BridgeStore.Item text1 = textStore.addReplyText("  文1です。  ",
                String.valueOf(audio1.id), null, "hybrid-text-s1");
        BridgeStore.Item audio2 = textStore.addReply(makeWav(), "音声2",
                null, "reply.wav", null, "hybrid-audio-2");
        BridgeStore.Item text2 = textStore.addReplyText("文2です。",
                null, null, "hybrid-text-s2");
        check("text reply stored trimmed, no file",
                "文1です。".equals(text1.text)
                        && text1.filename == null
                        && "text".equals(text1.delivery)
                        && "text/plain".equals(text1.contentType));
        java.util.List<BridgeStore.Item> mixed =
                textStore.listAfter("replies", "0").items;
        check("mixed audio/text replies listed in id order",
                mixed.size() == 4
                        && mixed.get(0).id == audio1.id
                        && mixed.get(1).id == text1.id
                        && mixed.get(2).id == audio2.id
                        && mixed.get(3).id == text2.id);
        String textJson = BridgeStore.publicJson("replies", text1);
        check("text reply public json",
                textJson.contains("\"delivery\":\"text\"")
                        && textJson.contains("\"filename\":null")
                        && textJson.contains("\"content_type\":\"text/plain\"")
                        && textJson.contains("\"text\":\"文1です。\"")
                        && !textJson.contains("idempotency_key"));
        String audioJson = BridgeStore.publicJson("replies", audio1);
        check("audio reply public json has delivery audio",
                audioJson.contains("\"delivery\":\"audio\"")
                        && audioJson.contains("\"filename\":\""
                                + audio1.filename + "\""));
        check("text reply fileInfo is null",
                textStore.fileInfo("replies", String.valueOf(text1.id))
                        == null);
        BridgeStore.Item textDup = textStore.addReplyText("文1です。",
                null, null, "hybrid-text-s1");
        check("text reply idempotency deduped",
                textDup.id == text1.id
                        && textStore.listAfter("replies", "0").items.size()
                                == 4);
        boolean emptyRejected = false;
        try {
            textStore.addReplyText("   ", null, null, null);
        } catch (BridgeStore.StorageException e) {
            emptyRejected = true;
        }
        check("empty text reply rejected in store", emptyRejected);
        StringBuilder longText = new StringBuilder();
        for (int i = 0; i < BridgeStore.MAX_TEXT_CHARS + 100; i++) {
            longText.append('あ');
        }
        BridgeStore.Item capped = textStore.addReplyText(
                longText.toString(), null, null, null);
        check("text reply capped at MAX_TEXT_CHARS",
                capped.text.length() == BridgeStore.MAX_TEXT_CHARS);
        check("text replies counted",
                textStore.counts().get("replies") == 5);

        // 待ち受けアドレス検証 (IPリテラルのみ)
        check("bind host wildcard ok",
                BridgeServer.isValidBindHost("0.0.0.0"));
        check("bind host loopback ok",
                BridgeServer.isValidBindHost("127.0.0.1"));
        check("bind host lan ok",
                BridgeServer.isValidBindHost("192.168.1.10"));
        check("bind host ipv6 ok", BridgeServer.isValidBindHost("::1"));
        check("bind host hostname rejected",
                !BridgeServer.isValidBindHost("localhost"));
        check("bind host bad octet rejected",
                !BridgeServer.isValidBindHost("999.1.1.1"));
        check("bind host leading zero rejected",
                !BridgeServer.isValidBindHost("010.0.0.1"));
        check("bind host empty rejected",
                !BridgeServer.isValidBindHost(""));
        check("bind host null rejected",
                !BridgeServer.isValidBindHost(null));
    }

    static void check(String name, boolean ok) {
        System.out.println((ok ? "ok   " : "FAIL ") + name);
        if (ok) passed++; else failed++;
    }

    static class Resp {
        int status;
        String body;
        byte[] bytes;
        String contentType = "";
    }

    static Resp req(String method, String path, String token,
                    String contentType, byte[] body) throws Exception {
        Resp r = reqBytes(method, path, token, contentType, body);
        r.body = new String(r.bytes, StandardCharsets.UTF_8);
        return r;
    }

    static Resp reqIdem(String method, String path, String token,
                        String contentType, byte[] body,
                        String idempotencyKey) throws Exception {
        Resp r = reqBytes(method, path, token, contentType, body,
                idempotencyKey);
        r.body = new String(r.bytes, StandardCharsets.UTF_8);
        return r;
    }

    static Resp reqBytes(String method, String path, String token,
                         String contentType, byte[] body) throws Exception {
        return reqBytes(method, path, token, contentType, body, null);
    }

    static Resp reqBytes(String method, String path, String token,
                         String contentType, byte[] body,
                         String idempotencyKey) throws Exception {
        HttpURLConnection conn = (HttpURLConnection)
                new URL(base + path).openConnection(java.net.Proxy.NO_PROXY);
        conn.setRequestMethod(method);
        conn.setConnectTimeout(5000);
        conn.setReadTimeout(15000);
        if (token != null) conn.setRequestProperty("Authorization", "Bearer " + token);
        if (idempotencyKey != null) {
            conn.setRequestProperty("Idempotency-Key", idempotencyKey);
        }
        if (body != null) {
            conn.setDoOutput(true);
            if (contentType != null) conn.setRequestProperty("Content-Type", contentType);
            conn.setRequestProperty("Content-Length", String.valueOf(body.length));
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }
        }
        Resp r = new Resp();
        r.status = conn.getResponseCode();
        r.contentType = conn.getContentType() == null ? "" : conn.getContentType();
        InputStream in = r.status >= 400 ? conn.getErrorStream()
                : conn.getInputStream();
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        if (in != null) {
            byte[] tmp = new byte[8192];
            int n;
            while ((n = in.read(tmp)) != -1) buf.write(tmp, 0, n);
        }
        r.bytes = buf.toByteArray();
        r.body = new String(r.bytes, StandardCharsets.UTF_8);
        return r;
    }

    static byte[] multipart(String boundary, String filename, byte[] file,
                            String[][] fields) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (String[] f : fields) {
            out.write(("--" + boundary + "\r\n").getBytes(StandardCharsets.UTF_8));
            out.write(("Content-Disposition: form-data; name=\"" + f[0]
                    + "\"\r\n\r\n").getBytes(StandardCharsets.UTF_8));
            out.write(f[1].getBytes(StandardCharsets.UTF_8));
            out.write("\r\n".getBytes(StandardCharsets.UTF_8));
        }
        out.write(("--" + boundary + "\r\n").getBytes(StandardCharsets.UTF_8));
        out.write(("Content-Disposition: form-data; name=\"file\"; filename=\""
                + filename + "\"\r\n").getBytes(StandardCharsets.UTF_8));
        out.write("Content-Type: application/octet-stream\r\n\r\n"
                .getBytes(StandardCharsets.UTF_8));
        out.write(file);
        out.write("\r\n".getBytes(StandardCharsets.UTF_8));
        out.write(("--" + boundary + "--\r\n").getBytes(StandardCharsets.UTF_8));
        return out.toByteArray();
    }

    /** fileパートなし multipart (text返答用)。 */
    static byte[] multipartFields(String boundary, String[][] fields)
            throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (String[] f : fields) {
            out.write(("--" + boundary + "\r\n")
                    .getBytes(StandardCharsets.UTF_8));
            out.write(("Content-Disposition: form-data; name=\""
                    + f[0] + "\"\r\n\r\n").getBytes(StandardCharsets.UTF_8));
            out.write(f[1].getBytes(StandardCharsets.UTF_8));
            out.write("\r\n".getBytes(StandardCharsets.UTF_8));
        }
        out.write(("--" + boundary + "--\r\n")
                .getBytes(StandardCharsets.UTF_8));
        return out.toByteArray();
    }

    static byte[] makeWav() {
        return makeWav(1, 16000, 16, 1, 3200);
    }

    static byte[] makeWav(int channels, int rate, int bits, int format,
                          int dataBytes) {
        byte[] wav = new byte[44 + dataBytes];
        System.arraycopy("RIFF".getBytes(StandardCharsets.US_ASCII), 0, wav, 0, 4);
        putLe32(wav, 4, 36 + dataBytes);
        System.arraycopy("WAVE".getBytes(StandardCharsets.US_ASCII), 0, wav, 8, 4);
        System.arraycopy("fmt ".getBytes(StandardCharsets.US_ASCII), 0, wav, 12, 4);
        putLe32(wav, 16, 16);
        wav[20] = (byte) format;
        wav[22] = (byte) channels;
        putLe32(wav, 24, rate);
        putLe32(wav, 28, rate * channels * bits / 8);
        wav[32] = (byte) (channels * bits / 8);
        wav[34] = (byte) bits;
        System.arraycopy("data".getBytes(StandardCharsets.US_ASCII), 0, wav, 36, 4);
        putLe32(wav, 40, dataBytes);
        return wav;
    }

    static void putLe32(byte[] b, int off, int v) {
        b[off] = (byte) v;
        b[off + 1] = (byte) (v >> 8);
        b[off + 2] = (byte) (v >> 16);
        b[off + 3] = (byte) (v >> 24);
    }

    static byte[] makeOggOpus() {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] head = "OggS".getBytes(StandardCharsets.US_ASCII);
        out.write(head, 0, head.length);
        byte[] pad = new byte[23];
        out.write(pad, 0, pad.length);
        byte[] opusHead = "OpusHead".getBytes(StandardCharsets.US_ASCII);
        out.write(opusHead, 0, opusHead.length);
        byte[] rest = new byte[100];
        out.write(rest, 0, rest.length);
        return out.toByteArray();
    }

    static String extractId(String json) {
        java.util.regex.Matcher m = java.util.regex.Pattern
                .compile("\"id\":\"(\\d+)\"").matcher(json);
        return m.find() ? m.group(1) : "";
    }

    static String extractLatest(String json) {
        java.util.regex.Matcher m = java.util.regex.Pattern
                .compile("\"latest_id\":\"(\\d+)\"").matcher(json);
        return m.find() ? m.group(1) : "0";
    }
}
