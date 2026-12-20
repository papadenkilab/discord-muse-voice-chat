package io.github.papadenkilab.discordmusevoice;

import android.content.Context;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.webkit.JavascriptInterface;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.net.URLConnection;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;

/**
 * 同梱 chibi-runtime (WASM) を不可視WebViewで動かす端末内合成。
 * 方式は RSS読み上げアプリの ChibiTtsRuntime と同じで、こちらは
 * フォアグラウンドサービス常駐のため Activity に貼らず
 * applicationContext の WebView を画面に付けずに使う。
 * アセット配信は shouldInterceptRequest で APK 内 assets/chibi/ のみに
 * 限定し、外部ネットワークへは出さない (文もモデルも端末内完結)。
 *
 * 合成は speakLock で直列化する (並行合成はCPU競合で大幅に遅くなる)。
 * 初期化失敗 (古いWebView等) は例外として返し、呼び出し側がその文を
 * 読み飛ばす。アプリ自体は落とさない。失敗後30秒以上空けて
 * warmUp() が呼ばれたら WebView を作り直して再試行する。
 */
final class ChibiTtsRuntime {
    static final class Result {
        /** 24kHzモノラル16bit PCM。 */
        final byte[] pcm;
        final int sampleRate;
        final int samples;

        Result(byte[] pcm, int sampleRate, int samples) {
            this.pcm = pcm;
            this.sampleRate = sampleRate;
            this.samples = samples;
        }
    }

    private static final String ASSET_HOST = "appassets.androidplatform.net";
    private static final String PAGE_URL =
            "https://" + ASSET_HOST + "/assets/chibi/index.html";
    private static final long RETRY_AFTER_FAILURE_MS = 30_000L;

    private final Context context;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Object stateLock = new Object();
    private final Object speakLock = new Object();
    private final ConcurrentHashMap<String, Pending> pending =
            new ConcurrentHashMap<>();
    private volatile WebView webView;
    private volatile boolean ready;
    private volatile boolean closed;
    private volatile String initError;
    private volatile long initStartedAtMs;
    private volatile long initFailedAtMs;
    private int nextRequest;

    ChibiTtsRuntime(Context context) {
        this.context = context.getApplicationContext();
    }

    /** 先行初期化 (サービス開始・VC参加時)。失敗しても例外は出さない。 */
    void warmUp() {
        if (closed || ready) return;
        synchronized (stateLock) {
            if (closed || ready) return;
            if (initError != null) {
                if (System.currentTimeMillis() - initFailedAtMs
                        < RETRY_AFTER_FAILURE_MS) {
                    return;
                }
                // 前回失敗から時間が空いたら作り直して再試行する
                initError = null;
                destroyWebViewLocked();
            }
            if (webView == null) {
                initStartedAtMs = System.currentTimeMillis();
                mainHandler.post(this::createWebView);
            }
        }
    }

    boolean isReady() {
        return ready;
    }

    /**
     * 1文を合成する (直列)。cancelled が真になったら待ちを打ち切る
     * (WASM側の合成自体は止められないが、結果は捨てられ次の合成は
     * Worker内で順番待ちになるため直列性は保たれる)。
     */
    Result speak(String text, String voice, BooleanSupplier cancelled)
            throws Exception {
        synchronized (speakLock) {
            ensureReady(cancelled);
            String id = "chibi-" + System.nanoTime() + "-" + (++nextRequest);
            Pending result = new Pending();
            pending.put(id, result);
            String script = "window.ChibiApp.speak(" + JSONObject.quote(id)
                    + "," + JSONObject.quote(text) + ","
                    + JSONObject.quote(ChibiVoice.normalize(voice)) + ",1.0);";
            mainHandler.post(() -> {
                WebView view = webView;
                if (closed || view == null) {
                    finishWithError(id, result,
                            "chibi-tts WebViewを利用できません");
                    return;
                }
                try {
                    view.evaluateJavascript(script, null);
                } catch (Exception error) {
                    finishWithError(id, result, error.toString());
                }
            });
            long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(120);
            try {
                while (!result.done.await(200, TimeUnit.MILLISECONDS)) {
                    if (cancelled.getAsBoolean() || closed) {
                        throw new InterruptedIOException();
                    }
                    if (System.nanoTime() >= deadline) {
                        throw new IOException(
                                "chibi-ttsの音声生成がタイムアウトしました");
                    }
                }
                if (result.error != null) {
                    throw new IOException("chibi-tts: " + result.error);
                }
                if (result.sampleRate != ChibiVoice.SAMPLE_RATE
                        || result.sampleCount <= 0
                        || result.pcm.size() != result.sampleCount * 2) {
                    throw new IOException(
                            "chibi-ttsから不完全な音声データが返りました");
                }
                return new Result(result.pcm.toByteArray(),
                        result.sampleRate, result.sampleCount);
            } finally {
                pending.remove(id, result);
            }
        }
    }

    private void ensureReady(BooleanSupplier cancelled) throws Exception {
        warmUp();
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(180);
        synchronized (stateLock) {
            while (!ready && initError == null && !closed) {
                if (cancelled.getAsBoolean()) {
                    throw new InterruptedIOException();
                }
                long remaining = deadline - System.nanoTime();
                if (remaining <= 0) {
                    throw new IOException(
                            "chibi-ttsの初期化がタイムアウトしました");
                }
                TimeUnit.NANOSECONDS.timedWait(stateLock,
                        Math.min(remaining, TimeUnit.MILLISECONDS.toNanos(200)));
            }
        }
        if (closed) throw new InterruptedIOException();
        if (!ready) {
            throw new IOException(
                    "chibi-ttsの初期化に失敗しました: " + initError);
        }
    }

    /** メインスレッドで呼ぶこと。 */
    private void createWebView() {
        synchronized (stateLock) {
            if (closed || webView != null) return;
        }
        WebView view;
        try {
            view = new WebView(context);
            WebSettings settings = view.getSettings();
            settings.setJavaScriptEnabled(true);
            settings.setDomStorageEnabled(false);
            settings.setAllowFileAccess(false);
            settings.setAllowContentAccess(false);
            settings.setJavaScriptCanOpenWindowsAutomatically(false);
            if (Build.VERSION.SDK_INT >= 21) {
                settings.setMixedContentMode(
                        WebSettings.MIXED_CONTENT_NEVER_ALLOW);
            }
            view.addJavascriptInterface(new Bridge(), "ChibiAndroid");
            view.setWebViewClient(new WebViewClient() {
                @Override public WebResourceResponse shouldInterceptRequest(
                        WebView view, WebResourceRequest request) {
                    return intercept(request.getUrl());
                }

                @SuppressWarnings("deprecation")
                @Override public WebResourceResponse shouldInterceptRequest(
                        WebView view, String url) {
                    return intercept(Uri.parse(url));
                }

                @Override public void onReceivedError(WebView view,
                        WebResourceRequest request, WebResourceError error) {
                    if (request.isForMainFrame()) {
                        setInitError("アプリ内のchibi-ttsページを読み込め"
                                + "ませんでした: " + error.getDescription());
                    }
                }

                @Override public boolean onRenderProcessGone(WebView view,
                        RenderProcessGoneDetail detail) {
                    // レンダラ死亡でアプリごと落とさない。次回warmUpで再試行。
                    setInitError("chibi-tts WebViewのレンダラが終了しました");
                    synchronized (stateLock) {
                        if (webView == view) webView = null;
                    }
                    try { view.destroy(); } catch (Exception ignored) { }
                    return true;
                }
            });
        } catch (Exception error) {
            setInitError(error.toString());
            return;
        }
        synchronized (stateLock) {
            if (closed || webView != null) {
                try { view.destroy(); } catch (Exception ignored) { }
                return;
            }
            webView = view;
        }
        try {
            view.loadUrl(PAGE_URL);
        } catch (Exception error) {
            setInitError(error.toString());
        }
    }

    private WebResourceResponse intercept(Uri uri) {
        if (!ASSET_HOST.equals(uri.getHost())) {
            return response("text/plain", 403, "Blocked",
                    new ByteArrayInputStream(new byte[0]));
        }
        String path = uri.getPath();
        if (path == null || !path.startsWith("/assets/chibi/")) {
            return response("text/plain", 404, "Not Found",
                    new ByteArrayInputStream(new byte[0]));
        }
        String asset = path.substring("/assets/".length());
        // assets/chibi/ の外へ出るパスは配信しない
        if (asset.contains("..")) {
            return response("text/plain", 404, "Not Found",
                    new ByteArrayInputStream(new byte[0]));
        }
        try {
            InputStream stream = context.getAssets().open(asset);
            return response(mimeType(asset), 200, "OK", stream);
        } catch (IOException error) {
            return response("text/plain", 404, "Not Found",
                    new ByteArrayInputStream(new byte[0]));
        }
    }

    private WebResourceResponse response(String mime, int status,
                                         String reason, InputStream body) {
        Map<String, String> headers = new HashMap<>();
        headers.put("Cache-Control", "no-store");
        headers.put("X-Content-Type-Options", "nosniff");
        headers.put("Access-Control-Allow-Origin", "https://" + ASSET_HOST);
        String encoding = mime.startsWith("text/")
                || mime.contains("javascript") ? "UTF-8" : null;
        return new WebResourceResponse(mime, encoding, status, reason,
                headers, body);
    }

    private String mimeType(String asset) {
        String lower = asset.toLowerCase(Locale.ROOT);
        if (lower.endsWith(".html")) return "text/html";
        if (lower.endsWith(".mjs") || lower.endsWith(".js")) {
            return "application/javascript";
        }
        if (lower.endsWith(".wasm")) return "application/wasm";
        if (lower.endsWith(".tsv")) return "text/tab-separated-values";
        if (lower.endsWith(".gguf")) return "application/octet-stream";
        String guessed = URLConnection.guessContentTypeFromName(asset);
        return guessed != null ? guessed : "application/octet-stream";
    }

    private void setReady(int sampleRate, String voicesJson) {
        boolean hasYamato = false;
        boolean hasMio = false;
        try {
            JSONArray voices = new JSONArray(voicesJson);
            for (int i = 0; i < voices.length(); i++) {
                String voice = voices.getString(i);
                if (voice.equals("yamato")) hasYamato = true;
                if (voice.equals("mio")) hasMio = true;
            }
        } catch (Exception error) {
            setInitError("chibi-ttsの話者一覧を読み取れません: "
                    + error.getMessage());
            return;
        }
        if (sampleRate != ChibiVoice.SAMPLE_RATE || !hasYamato || !hasMio) {
            setInitError("同梱モデルの構成を確認できません");
            return;
        }
        double seconds = initStartedAtMs > 0
                ? (System.currentTimeMillis() - initStartedAtMs) / 1000.0
                : 0;
        synchronized (stateLock) {
            ready = true;
            initError = null;
            stateLock.notifyAll();
        }
        LogStore.add("[chibi] chibi ready (voices=mio,yamato sample_rate="
                + sampleRate + " 初期化"
                + String.format(Locale.US, "%.2f", seconds) + "秒)");
    }

    private void setInitError(String message) {
        boolean firstFailure;
        synchronized (stateLock) {
            firstFailure = initError == null && !closed;
            ready = false;
            if (!closed) {
                initError = message;
                initFailedAtMs = System.currentTimeMillis();
            }
            stateLock.notifyAll();
        }
        if (firstFailure) {
            LogStore.add("[chibi] chibi-tts初期化失敗: " + message
                    + " (text返答は読み飛ばします。ワーカー"
                    + " reply_delivery=audio なら従来どおり再生できます)");
        }
        for (Map.Entry<String, Pending> entry : pending.entrySet()) {
            finishWithError(entry.getKey(), entry.getValue(), message);
        }
    }

    private void finishWithError(String id, Pending result, String message) {
        synchronized (result) {
            if (result.finished) return;
            result.error = message;
            result.finished = true;
            result.done.countDown();
        }
        pending.remove(id, result);
    }

    private final class Bridge {
        @JavascriptInterface public void onReady(int sampleRate,
                                                 String voices) {
            setReady(sampleRate, voices);
        }

        @JavascriptInterface public void onInitError(String message) {
            setInitError(message);
        }

        @JavascriptInterface public void onSpeakError(String id,
                                                      String message) {
            Pending result = pending.get(id);
            if (result != null) finishWithError(id, result, message);
        }

        @JavascriptInterface public void onAudioChunk(String id, int sequence,
                String base64, boolean last, int sampleRate,
                int sampleCount) {
            Pending result = pending.get(id);
            if (result == null) return;
            synchronized (result) {
                if (result.finished) return;
                try {
                    if (sequence != result.nextSequence) {
                        throw new IOException("音声チャンクの順序が不正です");
                    }
                    if (result.nextSequence == 0) {
                        result.sampleRate = sampleRate;
                        result.sampleCount = sampleCount;
                    } else if (result.sampleRate != sampleRate
                            || result.sampleCount != sampleCount) {
                        throw new IOException(
                                "音声チャンクの情報が一致しません");
                    }
                    byte[] bytes = android.util.Base64.decode(
                            base64, android.util.Base64.DEFAULT);
                    result.pcm.write(bytes, 0, bytes.length);
                    result.nextSequence++;
                    if (last) {
                        if (result.pcm.size() != result.sampleCount * 2) {
                            throw new IOException(
                                    "音声データの長さが一致しません");
                        }
                        result.finished = true;
                        result.done.countDown();
                        pending.remove(id, result);
                    }
                } catch (Exception error) {
                    result.error = error.getMessage();
                    result.finished = true;
                    result.done.countDown();
                    pending.remove(id, result);
                }
            }
        }
    }

    private static final class Pending {
        final ByteArrayOutputStream pcm = new ByteArrayOutputStream();
        final CountDownLatch done = new CountDownLatch(1);
        int sampleRate;
        int sampleCount;
        int nextSequence;
        String error;
        boolean finished;
    }

    /** stateLock 保持前提。破棄はメインスレッドへ投げる。 */
    private void destroyWebViewLocked() {
        final WebView view = webView;
        webView = null;
        ready = false;
        if (view == null) return;
        mainHandler.post(() -> {
            try { view.stopLoading(); } catch (Exception ignored) { }
            try {
                view.removeJavascriptInterface("ChibiAndroid");
            } catch (Exception ignored) { }
            try { view.destroy(); } catch (Exception ignored) { }
        });
    }

    void close() {
        synchronized (stateLock) {
            if (closed) return;
            closed = true;
            ready = false;
            destroyWebViewLocked();
            stateLock.notifyAll();
        }
        for (Map.Entry<String, Pending> entry : pending.entrySet()) {
            finishWithError(entry.getKey(), entry.getValue(),
                    "chibi-ttsの利用を終了しました");
        }
    }
}
