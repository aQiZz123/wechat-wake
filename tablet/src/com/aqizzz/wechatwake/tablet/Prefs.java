package com.aqizzz.wechatwake.tablet;

import android.content.Context;
import android.content.SharedPreferences;

/** 配置存储与服务器地址规范化。 */
public final class Prefs {
    private static final String NAME = "config";
    public static final String KEY_SERVER = "server";
    public static final String KEY_TOKEN = "token";
    public static final String KEY_ACCOUNT = "account_name";
    public static final String KEY_LAST_RESULT = "last_result";
    public static final String KEY_LAST_TIME = "last_time";

    private Prefs() {}

    public static SharedPreferences get(Context ctx) {
        return ctx.getSharedPreferences(NAME, Context.MODE_PRIVATE);
    }

    public static String server(Context ctx) {
        return get(ctx).getString(KEY_SERVER, "");
    }

    public static String token(Context ctx) {
        return get(ctx).getString(KEY_TOKEN, "");
    }

    public static String accountName(Context ctx) {
        String v = get(ctx).getString(KEY_ACCOUNT, "平板");
        return (v == null || v.trim().isEmpty()) ? "平板" : v.trim();
    }

    public static boolean configured(Context ctx) {
        return !server(ctx).trim().isEmpty() && !token(ctx).trim().isEmpty();
    }

    public static void saveLastResult(Context ctx, String result) {
        get(ctx).edit()
                .putString(KEY_LAST_RESULT, result)
                .putLong(KEY_LAST_TIME, System.currentTimeMillis())
                .apply();
    }

    /**
     * 规范化服务器地址：只填 IP/域名自动补 http://host:18787；
     * 已带端口保持；https（反代）保持不补端口。
     * 返回空串表示输入为空。
     */
    public static String normalizeServer(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if (s.isEmpty()) return "";
        // 去掉末尾斜杠
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        String lower = s.toLowerCase();
        if (lower.startsWith("https://")) {
            return s; // https 反代通常自带端口/默认 443，不补
        }
        if (lower.startsWith("http://")) {
            String rest = s.substring("http://".length());
            return hasPort(rest) ? s : "http://" + rest + ":18787";
        }
        // 裸 IP/域名，可能带端口
        return hasPort(s) ? "http://" + s : "http://" + s + ":18787";
    }

    /** host[:port][/path] 是否已带端口（兼容 IPv6 [::1]:port 写法）。 */
    private static boolean hasPort(String hostPart) {
        String host = hostPart;
        int slash = host.indexOf('/');
        if (slash >= 0) host = host.substring(0, slash);
        if (host.startsWith("[")) {
            int close = host.indexOf(']');
            return close >= 0 && host.length() > close + 1 && host.charAt(close + 1) == ':';
        }
        int colon = host.lastIndexOf(':');
        if (colon < 0) return false;
        String port = host.substring(colon + 1);
        if (port.isEmpty()) return false;
        for (int i = 0; i < port.length(); i++) {
            if (!Character.isDigit(port.charAt(i))) return false;
        }
        return true;
    }
}
