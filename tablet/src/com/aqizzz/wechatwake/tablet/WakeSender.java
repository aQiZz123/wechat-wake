package com.aqizzz.wechatwake.tablet;

import android.content.Context;
import android.util.Log;

import org.json.JSONObject;

import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 向 wake-server POST /wake 发送唤醒信号。
 * 与云容器 watcher 用同一协议：X-Relay-Token 鉴权，
 * payload {type:wake|call, account_id:0, account_name, title, text}。
 * 超时 5 秒，失败重试 2 次（间隔 2 秒）。
 */
public final class WakeSender {
    private static final String TAG = "WechatWakeTablet";
    private static final ExecutorService POOL = Executors.newSingleThreadExecutor();

    private WakeSender() {}

    public interface Callback {
        void onResult(boolean ok, String message);
    }

    public static void send(final Context ctx, final String type,
                            final String title, final String text,
                            final Callback cb) {
        final Context app = ctx.getApplicationContext();
        POOL.execute(new Runnable() {
            @Override
            public void run() {
                String base = Prefs.normalizeServer(Prefs.server(app));
                String token = Prefs.token(app).trim();
                if (base.isEmpty() || token.isEmpty()) {
                    finish(app, cb, false, "未配置服务器地址或令牌");
                    return;
                }
                String payload;
                try {
                    JSONObject o = new JSONObject();
                    o.put("type", type);
                    o.put("source", "tablet");
                    o.put("account_id", 0);
                    o.put("account_name", Prefs.accountName(app));
                    o.put("title", title == null ? "" : title);
                    o.put("text", text == null ? "" : text);
                    payload = o.toString();
                } catch (Exception e) {
                    finish(app, cb, false, "构造请求失败: " + e.getMessage());
                    return;
                }

                String lastError = "";
                for (int attempt = 0; attempt < 3; attempt++) {
                    if (attempt > 0) {
                        try { Thread.sleep(2000); } catch (InterruptedException ignored) {}
                    }
                    try {
                        int code = post(base + "/wake", token, payload);
                        if (code >= 200 && code < 300) {
                            finish(app, cb, true,
                                    ("call".equals(type) ? "来电唤醒" : "唤醒") + "发送成功 (HTTP " + code + ")");
                            return;
                        }
                        lastError = "HTTP " + code + (code == 401 ? "（令牌不对）" : "");
                        if (code == 401) break; // 令牌错误重试无意义
                    } catch (Exception e) {
                        lastError = String.valueOf(e.getMessage());
                    }
                }
                finish(app, cb, false, "发送失败: " + lastError);
            }
        });
    }

    private static int post(String url, String token, String payload) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) new URL(url).openConnection();
        conn.setConnectTimeout(5000);
        conn.setReadTimeout(5000);
        conn.setRequestMethod("POST");
        conn.setDoOutput(true);
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
        conn.setRequestProperty("X-Relay-Token", token);
        byte[] body = payload.getBytes(StandardCharsets.UTF_8);
        conn.setFixedLengthStreamingMode(body.length);
        OutputStream os = conn.getOutputStream();
        os.write(body);
        os.flush();
        os.close();
        int code = conn.getResponseCode();
        conn.disconnect();
        return code;
    }

    private static void finish(Context app, Callback cb, boolean ok, String message) {
        String time = new SimpleDateFormat("MM-dd HH:mm:ss", Locale.getDefault())
                .format(new Date());
        Prefs.saveLastResult(app, time + " " + message);
        Log.i(TAG, message);
        if (cb != null) cb.onResult(ok, message);
    }
}
