package io.github.papadenkilab.discordmusevoice;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.net.Inet4Address;
import java.net.Inet6Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * 設定画面。Botトークン / VC ID / bridge_token / ポートを端末内
 * (アプリ専用 SharedPreferences、allowBackup=false) に保存する。
 * トークン類は Android Keystore の鍵で暗号化して保存する (SecretStore)。
 * Botトークンは端末の外へ送らない。
 */
public class MainActivity extends Activity {
    private static final int REQ_NOTIFICATIONS = 1001;
    private static final int REQ_SAVE_LOG = 1002;

    private EditText botTokenField;
    private EditText vcIdField;
    private EditText bridgeTokenField;
    private EditText portField;
    private EditText bindHostField;
    private RadioGroup chibiVoiceGroup;
    /** 保存済みトークンが復号不能だったか。空欄保存で消さないため。 */
    private boolean botTokenUnreadable = false;
    private boolean bridgeTokenUnreadable = false;
    private CheckBox showSecretsBox;
    private TextView statusView;
    private LinearLayout addressLayout;
    private String shownAddresses = "";
    private TextView logView;
    private ScrollView logScroll;
    private long shownLogVersion = -1;
    private long lastAddressRefreshAt = 0;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable ticker = new Runnable() {
        @Override public void run() {
            refreshStatus();
            handler.postDelayed(this, 1000);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // トークン入力欄・IPアドレス・ログが画面に出るため、
        // スクリーンショットと最近使ったアプリのサムネイルを禁止する
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_SECURE,
                WindowManager.LayoutParams.FLAG_SECURE);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(48, 48, 48, 48);

        TextView title = new TextView(this);
        String version = BridgeServer.VERSION;
        try {
            version = getPackageManager()
                    .getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception ignored) { }
        title.setText("Discord Voice Relay v" + version);
        title.setTextSize(20);
        root.addView(title);

        TextView notice = new TextView(this);
        notice.setText("⚠ v0.1.3 試作: text返答を端末内 chibi-tts で"
                + "合成して再生します (ワーカー reply_delivery=text 用。"
                + "音声返答も従来どおり再生できます)。"
                + "対象VCに人がいる間だけ参加します (arm64・Android 10以降)。");
        notice.setTextColor(Color.rgb(0xB0, 0x5A, 0x00));
        notice.setPadding(0, 16, 0, 16);
        root.addView(notice);

        statusView = new TextView(this);
        root.addView(statusView);
        TextView addressLabel = new TextView(this);
        addressLabel.setText("端末のIPアドレス (タップでコピー)");
        addressLabel.setPadding(0, 16, 0, 4);
        root.addView(addressLabel);
        addressLayout = new LinearLayout(this);
        addressLayout.setOrientation(LinearLayout.VERTICAL);
        root.addView(addressLayout);

        botTokenField = addField(root, "Discord Botトークン (端末内のみ)",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        vcIdField = addField(root, "対象ボイスチャンネルID (数字)",
                InputType.TYPE_CLASS_NUMBER);
        bridgeTokenField = addField(root,
                "bridge_token (16文字以上・ASCII、VMワーカーと共有)",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        portField = addField(root, "待ち受けポート",
                InputType.TYPE_CLASS_NUMBER);
        bindHostField = addField(root,
                "待ち受けアドレス (IPのみ。0.0.0.0=全IF、127.0.0.1=端末内のみ、"
                        + "特定IP指定可)",
                InputType.TYPE_CLASS_TEXT);
        TextView chibiVoiceLabel = new TextView(this);
        chibiVoiceLabel.setText("chibi-ttsの声 (text返答の端末内合成用)");
        chibiVoiceLabel.setPadding(0, 24, 0, 4);
        root.addView(chibiVoiceLabel);
        chibiVoiceGroup = new RadioGroup(this);
        chibiVoiceGroup.setOrientation(LinearLayout.HORIZONTAL);
        for (String voice : ChibiVoice.VOICES) {
            RadioButton button = new RadioButton(this);
            button.setId(View.generateViewId());
            button.setText(voice);
            button.setTag(voice);
            chibiVoiceGroup.addView(button);
        }
        root.addView(chibiVoiceGroup);
        // トークン欄は画面回転等の instance state へ保存しない
        botTokenField.setSaveEnabled(false);
        bridgeTokenField.setSaveEnabled(false);

        CheckBox showSecrets = new CheckBox(this);
        showSecretsBox = showSecrets;
        showSecrets.setText("トークンを表示する");
        showSecrets.setChecked(false); // 開いたときは非表示。本人が操作したときだけ表示
        showSecrets.setOnCheckedChangeListener((button, checked) -> {
            int type = checked
                    ? InputType.TYPE_CLASS_TEXT
                    : InputType.TYPE_CLASS_TEXT
                            | InputType.TYPE_TEXT_VARIATION_PASSWORD;
            botTokenField.setInputType(type);
            bridgeTokenField.setInputType(type);
        });
        root.addView(showSecrets);

        Button generateButton = new Button(this);
        generateButton.setText("bridge_tokenを生成");
        generateButton.setOnClickListener(v -> {
            bridgeTokenField.setText(generateToken());
            toast("生成しました。保存して、同じ値をワーカー側にも設定してください");
        });
        root.addView(generateButton);

        LinearLayout buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.HORIZONTAL);
        Button saveButton = new Button(this);
        saveButton.setText("保存");
        saveButton.setOnClickListener(v -> {
            if (saveSettings()) toast("保存しました");
        });
        buttons.addView(saveButton);
        Button startButton = new Button(this);
        startButton.setText("開始");
        startButton.setOnClickListener(v -> startRelay());
        buttons.addView(startButton);
        Button stopButton = new Button(this);
        stopButton.setText("停止");
        stopButton.setOnClickListener(v -> {
            try {
                Intent intent = new Intent(this, RelayService.class)
                        .setAction(RelayService.ACTION_STOP);
                startService(intent);
            } catch (Exception e) {
                toast("停止要求に失敗しました: " + e.getMessage());
            }
        });
        buttons.addView(stopButton);
        root.addView(buttons);

        Button batteryButton = new Button(this);
        batteryButton.setText("電池最適化の除外を開く (常駐用)");
        batteryButton.setOnClickListener(v -> openBatterySettings());
        root.addView(batteryButton);

        TextView logLabel = new TextView(this);
        logLabel.setText("ログ");
        logLabel.setPadding(0, 24, 0, 8);
        root.addView(logLabel);

        logView = new TextView(this);
        logView.setTextSize(12);
        logView.setTypeface(android.graphics.Typeface.MONOSPACE);
        logScroll = new ScrollView(this);
        logScroll.addView(logView);
        logScroll.setLayoutParams(new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 600));
        root.addView(logScroll);

        Button clearLogButton = new Button(this);
        clearLogButton.setText("ログを消去");
        clearLogButton.setOnClickListener(v -> LogStore.clear());
        root.addView(clearLogButton);

        LinearLayout logButtons = new LinearLayout(this);
        logButtons.setOrientation(LinearLayout.HORIZONTAL);
        Button saveLogButton = new Button(this);
        saveLogButton.setText("ログを保存");
        saveLogButton.setOnClickListener(v -> saveLog());
        logButtons.addView(saveLogButton);
        Button shareLogButton = new Button(this);
        shareLogButton.setText("ログを共有");
        shareLogButton.setOnClickListener(v -> shareLog());
        logButtons.addView(shareLogButton);
        root.addView(logButtons);

        ScrollView pageScroll = new ScrollView(this);
        pageScroll.setFillViewport(true);
        pageScroll.addView(root);
        setContentView(pageScroll);
        loadSettings();
        logStartupAddresses();

        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                    new String[]{android.Manifest.permission.POST_NOTIFICATIONS},
                    REQ_NOTIFICATIONS);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        // 画面に戻るたびトークンは非表示に戻す (表示は本人の操作時だけ)
        int hidden = InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_VARIATION_PASSWORD;
        if (botTokenField != null) botTokenField.setInputType(hidden);
        if (bridgeTokenField != null) bridgeTokenField.setInputType(hidden);
        if (showSecretsBox != null) showSecretsBox.setChecked(false);
        handler.post(ticker);
    }

    @Override
    protected void onPause() {
        handler.removeCallbacks(ticker);
        super.onPause();
    }

    private EditText addField(LinearLayout root, String label, int inputType) {
        TextView labelView = new TextView(this);
        labelView.setText(label);
        labelView.setPadding(0, 24, 0, 4);
        root.addView(labelView);
        EditText field = new EditText(this);
        field.setInputType(inputType);
        field.setSingleLine(true);
        root.addView(field);
        return field;
    }

    private void loadSettings() {
        SharedPreferences prefs = getSharedPreferences(
                RelayService.PREFS, MODE_PRIVATE);
        SecretStore.Result bot =
                SecretStore.load(prefs, RelayService.KEY_BOT_TOKEN);
        SecretStore.Result bridge =
                SecretStore.load(prefs, RelayService.KEY_BRIDGE_TOKEN);
        botTokenUnreadable = bot.unreadable;
        bridgeTokenUnreadable = bridge.unreadable;
        botTokenField.setText(bot.value);
        if (bot.unreadable) {
            botTokenField.setHint("復号できません。再入力すると置き換えます"
                    + " (空欄保存では消えません)");
        }
        try {
            vcIdField.setText(prefs.getString(RelayService.KEY_VC_ID, ""));
        } catch (ClassCastException e) {
            vcIdField.setText("");
        }
        bridgeTokenField.setText(bridge.value);
        if (bridge.unreadable) {
            bridgeTokenField.setHint("復号できません。再入力すると置き換えます"
                    + " (空欄保存では消えません)");
        }
        int port = RelayService.DEFAULT_PORT;
        try {
            port = prefs.getInt(RelayService.KEY_PORT,
                    RelayService.DEFAULT_PORT);
        } catch (ClassCastException ignored) { }
        portField.setText(String.valueOf(port));
        String bindHost = RelayService.DEFAULT_BIND_HOST;
        try {
            bindHost = prefs.getString(RelayService.KEY_BIND_HOST,
                    RelayService.DEFAULT_BIND_HOST);
        } catch (ClassCastException ignored) { }
        bindHostField.setText(bindHost == null || bindHost.trim().isEmpty()
                ? RelayService.DEFAULT_BIND_HOST : bindHost);
        String chibiVoice;
        try {
            chibiVoice = prefs.getString(RelayService.KEY_CHIBI_VOICE,
                    ChibiVoice.DEFAULT_VOICE);
        } catch (ClassCastException e) {
            chibiVoice = ChibiVoice.DEFAULT_VOICE;
        }
        chibiVoice = ChibiVoice.normalize(chibiVoice);
        for (int i = 0; i < chibiVoiceGroup.getChildCount(); i++) {
            RadioButton button = (RadioButton) chibiVoiceGroup.getChildAt(i);
            button.setChecked(chibiVoice.equals(button.getTag()));
        }
        if (bot.unreadable || bridge.unreadable) {
            toast("保存済みトークンを復号できません。再入力してください"
                    + " (保存データは消していません)");
        }
    }

    /** @return 保存できたら true */
    private boolean saveSettings() {
        String vcId = vcIdField.getText().toString().trim();
        if (!vcId.isEmpty() && !vcId.matches("\\d{1,20}")) {
            toast("VC IDは20桁以内の数字で入力してください");
            return false;
        }
        int port;
        try {
            port = Integer.parseInt(portField.getText().toString().trim());
        } catch (NumberFormatException e) {
            toast("ポートが数値ではありません");
            return false;
        }
        if (port < 1 || port > 65535) {
            toast("ポートは1〜65535で入力してください");
            return false;
        }
        String bindHost = bindHostField.getText().toString().trim();
        if (bindHost.isEmpty()) bindHost = RelayService.DEFAULT_BIND_HOST;
        if (!BridgeServer.isValidBindHost(bindHost)) {
            toast("待ち受けアドレスはIPリテラルで入力してください"
                    + " (例: 0.0.0.0 / 127.0.0.1 / 端末のLANアドレス)");
            return false;
        }
        String botToken = botTokenField.getText().toString().trim();
        String bridgeToken = bridgeTokenField.getText().toString().trim();
        if (botToken.length() > RelayService.MAX_TOKEN_LENGTH
                || bridgeToken.length() > RelayService.MAX_TOKEN_LENGTH) {
            toast("トークンが長すぎます");
            return false;
        }
        // 稼働中に不正な bridge_token を保存すると、次回起動時に
        // 起動できなくなる。稼働中は保存自体を止める
        // (サービス側でも旧設定継続として二重に守る)。
        // 復号不能で空欄の場合は既存データを保持するので対象外。
        String bridgeTokenError =
                BridgeServer.bridgeTokenError(bridgeToken);
        if (RelayService.isRunning() && !bridgeTokenUnreadable
                && bridgeTokenError != null) {
            toast("稼働中は不正な bridge_token を保存できません: "
                    + bridgeTokenError
                    + " (止める場合は先に停止してください)");
            return false;
        }
        String encBotToken;
        String encBridgeToken;
        try {
            encBotToken = SecretStore.encryptValue(botToken);
            encBridgeToken = SecretStore.encryptValue(bridgeToken);
        } catch (Exception e) {
            // 平文保存へは落とさない (fail-close)
            toast("トークンを暗号化保存できませんでした (Keystoreエラー)。"
                    + "保存を中止します");
            return false;
        }
        SharedPreferences.Editor editor =
                getSharedPreferences(RelayService.PREFS, MODE_PRIVATE).edit();
        // 復号不能だったトークンは、空欄保存では消さず保持する。
        // 再入力された場合だけ置き換える。
        boolean preserveBot = botTokenUnreadable && botToken.isEmpty();
        boolean preserveBridge = bridgeTokenUnreadable && bridgeToken.isEmpty();
        if (!preserveBot) {
            if (encBotToken == null) {
                editor.remove(SecretStore.encKey(RelayService.KEY_BOT_TOKEN));
            } else {
                editor.putString(SecretStore.encKey(RelayService.KEY_BOT_TOKEN),
                        encBotToken);
            }
            editor.remove(RelayService.KEY_BOT_TOKEN);
        }
        if (!preserveBridge) {
            if (encBridgeToken == null) {
                editor.remove(
                        SecretStore.encKey(RelayService.KEY_BRIDGE_TOKEN));
            } else {
                editor.putString(
                        SecretStore.encKey(RelayService.KEY_BRIDGE_TOKEN),
                        encBridgeToken);
            }
            editor.remove(RelayService.KEY_BRIDGE_TOKEN);
        }
        String chibiVoice = ChibiVoice.DEFAULT_VOICE;
        int checkedId = chibiVoiceGroup.getCheckedRadioButtonId();
        if (checkedId != -1) {
            Object tag = findViewById(checkedId).getTag();
            if (tag instanceof String) chibiVoice = (String) tag;
        }
        boolean ok = editor
                .putString(RelayService.KEY_CHIBI_VOICE,
                        ChibiVoice.normalize(chibiVoice))
                .putString(RelayService.KEY_VC_ID, vcId)
                .putInt(RelayService.KEY_PORT, port)
                .putString(RelayService.KEY_BIND_HOST, bindHost)
                .commit();
        if (!ok) {
            toast("保存に失敗しました");
            return false;
        }
        if (!preserveBot) botTokenUnreadable = false;
        if (!preserveBridge) bridgeTokenUnreadable = false;
        if (preserveBot || preserveBridge) {
            toast("復号できないトークンは消さずに保持しました。"
                    + "再入力すると置き換えます");
        }
        if (RelayService.isRunning()) {
            // 稼働中の設定変更を反映させる (サービス側で検証してから
            // 切替。不正なら旧設定で継続する)
            try {
                Intent intent = new Intent(this, RelayService.class)
                        .setAction(RelayService.ACTION_START);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    startForegroundService(intent);
                } else {
                    startService(intent);
                }
            } catch (Exception e) {
                toast("保存しましたが、稼働中サービスへの反映要求に失敗しました。"
                        + "停止→開始してください");
            }
        }
        return true;
    }

    private void startRelay() {
        if (!saveSettings()) return;
        String bridgeToken = bridgeTokenField.getText().toString().trim();
        if (bridgeTokenUnreadable && bridgeToken.isEmpty()) {
            toast("保存済み bridge_token を復号できません。"
                    + "再入力してください (保存データは消していません)");
            return;
        }
        String bridgeTokenError =
                BridgeServer.bridgeTokenError(bridgeToken);
        if (bridgeTokenError != null) {
            toast(bridgeTokenError);
            return;
        }
        Intent intent = new Intent(this, RelayService.class)
                .setAction(RelayService.ACTION_START);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(intent);
            } else {
                startService(intent);
            }
        } catch (Exception e) {
            toast("開始できませんでした: " + e.getMessage());
            return;
        }
        LogStore.add("[ui] 開始を要求しました");
    }

    private void openBatterySettings() {
        try {
            PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
            if (pm != null && pm.isIgnoringBatteryOptimizations(getPackageName())) {
                toast("すでに電池最適化の対象外です");
                return;
            }
            Intent intent = new Intent(
                    Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:" + getPackageName()));
            startActivity(intent);
        } catch (Exception e) {
            toast("設定画面を開けませんでした: " + e.getMessage());
        }
    }

    /** 起動時のIPv4/IPv6をログへ出力する (画面では伏せ字、出力ファイルには含む)。 */
    private void logStartupAddresses() {
        List<String> v4 = new ArrayList<>();
        List<String> v6 = new ArrayList<>();
        collectAddresses(v4, v6);
        String info = "起動時IPアドレス IPv4: "
                + (v4.isEmpty() ? "(なし)" : String.join(", ", v4))
                + " / IPv6: "
                + (v6.isEmpty() ? "(なし)" : String.join(", ", v6));
        LogStore.setStartupInfo(info);
        LogStore.add("[ui] " + info);
    }

    private void collectAddresses(List<String> v4, List<String> v6) {
        try {
            for (NetworkInterface ni
                    : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InetAddress addr
                        : Collections.list(ni.getInetAddresses())) {
                    if (addr.isLoopbackAddress() || addr.isLinkLocalAddress()) continue;
                    String host = addr.getHostAddress();
                    if (host == null) continue;
                    int zone = host.indexOf('%');
                    if (zone >= 0) host = host.substring(0, zone);
                    if (host.startsWith("2001:db8:") || host.equals("2001:db8::")) continue;
                    if (addr instanceof Inet4Address) {
                        if (!v4.contains(host)) v4.add(host);
                    } else if (addr instanceof Inet6Address) {
                        if (!v6.contains(host)) v6.add(host);
                    }
                }
            }
        } catch (Exception ignored) { }
    }

    private void saveLog() {
        Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("text/plain");
        intent.putExtra(Intent.EXTRA_TITLE, "voice-relay-log.txt");
        try {
            startActivityForResult(intent, REQ_SAVE_LOG);
        } catch (Exception e) {
            toast("保存画面を開けませんでした: " + e.getMessage());
        }
    }

    private void shareLog() {
        Intent intent = new Intent(Intent.ACTION_SEND);
        intent.setType("text/plain");
        intent.putExtra(Intent.EXTRA_SUBJECT, "Discord Voice Relay ログ");
        intent.putExtra(Intent.EXTRA_TEXT, LogStore.exportText());
        try {
            startActivity(Intent.createChooser(intent, "ログを共有"));
        } catch (Exception e) {
            toast("共有できませんでした: " + e.getMessage());
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQ_SAVE_LOG || resultCode != RESULT_OK
                || data == null || data.getData() == null) return;
        try (java.io.OutputStream out =
                getContentResolver().openOutputStream(data.getData())) {
            if (out == null) throw new java.io.IOException("出力先を開けません");
            out.write(LogStore.exportText()
                    .getBytes(java.nio.charset.StandardCharsets.UTF_8));
            toast("ログを保存しました");
        } catch (Exception e) {
            toast("ログ保存に失敗しました: " + e.getMessage());
        }
    }

    private void refreshStatus() {
        boolean running = RelayService.isRunning();
        statusView.setText(running
                ? "状態: 稼働中 (port " + RelayService.runningPort() + ")"
                : "状態: 停止中");
        // 全インターフェース列挙は毎秒やらず5秒間隔に抑える
        long nowMs = System.currentTimeMillis();
        if (nowMs - lastAddressRefreshAt >= 5000) {
            lastAddressRefreshAt = nowMs;
            refreshAddresses(running);
        }
        long v = LogStore.version();
        if (v != shownLogVersion) {
            shownLogVersion = v;
            logView.setText(LogStore.text());
            logScroll.post(() -> logScroll.fullScroll(View.FOCUS_DOWN));
        }
    }

    /** IPv4 / IPv6 を分けて表示し、各行タップでそのアドレスだけコピーする。 */
    private void refreshAddresses(boolean running) {
        List<String> v4 = new ArrayList<>();
        List<String> v6 = new ArrayList<>();
        collectAddresses(v4, v6);
        String key = running + "|" + v4 + "|" + v6;
        if (key.equals(shownAddresses)) return;
        shownAddresses = key;
        addressLayout.removeAllViews();
        if (v4.isEmpty() && v6.isEmpty()) {
            TextView empty = new TextView(this);
            empty.setText("  (IPアドレス取得不可。Wi-Fi / モバイル接続を確認)");
            addressLayout.addView(empty);
            return;
        }
        for (String ip : v4) addAddressRow("IPv4", ip, running);
        for (String ip : v6) addAddressRow("IPv6", ip, running);
    }

    private void addAddressRow(String kind, String ip, boolean running) {
        TextView row = new TextView(this);
        // 待ち受けていないアドレス族のURLは出さない
        // (既定 0.0.0.0 はIPv4のみで、IPv6 URLは繋がらない)
        String bindHost = RelayService.runningBindHost();
        boolean reachable = running && bindHost != null
                && (ip.contains(":")
                        ? bindHost.contains(":")
                        : !bindHost.contains(":"));
        String suffix = reachable
                ? "  (http://" + (ip.contains(":") ? "[" + ip + "]" : ip)
                        + ":" + RelayService.runningPort() + ")"
                : "";
        row.setText(kind + ": " + ip + suffix);
        row.setTextSize(14);
        row.setPadding(16, 14, 16, 14);
        row.setBackgroundColor(Color.rgb(0xEE, 0xF2, 0xF7));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.setMargins(0, 4, 0, 4);
        row.setLayoutParams(lp);
        row.setOnClickListener(v -> copyToClipboard(ip));
        addressLayout.addView(row);
    }

    private void copyToClipboard(String text) {
        ClipboardManager cm = (ClipboardManager)
                getSystemService(Context.CLIPBOARD_SERVICE);
        if (cm == null) {
            toast("コピーできませんでした");
            return;
        }
        cm.setPrimaryClip(ClipData.newPlainText("IPアドレス", text));
        toast("コピーしました: " + text);
    }

    private String generateToken() {
        String chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                + "abcdefghijklmnopqrstuvwxyz0123456789-_";
        SecureRandom random = new SecureRandom();
        StringBuilder sb = new StringBuilder(32);
        for (int i = 0; i < 32; i++) {
            sb.append(chars.charAt(random.nextInt(chars.length())));
        }
        return sb.toString();
    }

    private void toast(String message) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show();
    }
}
