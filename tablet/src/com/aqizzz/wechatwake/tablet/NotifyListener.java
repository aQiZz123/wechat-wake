package com.aqizzz.wechatwake.tablet;

import android.app.Notification;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;
import android.util.Log;

import java.util.HashMap;
import java.util.Map;

/**
 * 监听微信（com.tencent.mm）通知，有新消息/来电就 POST 唤醒信号，
 * 手机端 KSU 模块收到后拉起手机微信弹原生通知。
 * 平板登录的是微信 Pad 版（独立设备类），与 PC 微信、手机互不互踢。
 */
public class NotifyListener extends NotificationListenerService {
    private static final String TAG = "WechatWakeTablet";
    private static final String WECHAT_PKG = "com.tencent.mm";
    private static final long DEDUP_MS = 5000;
    private static final String[] CALL_KEYWORDS = {
            "语音通话", "视频通话", "邀请你", "正在呼叫",
            "Voice Call", "Video Call"
    };

    private final Map<String, Long> recent = new HashMap<>();

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        if (sbn == null) return;
        String pkg = sbn.getPackageName();
        if (pkg == null || pkg.equals(getPackageName())) return; // 忽略自身
        if (!WECHAT_PKG.equals(pkg)) return;

        Notification n = sbn.getNotification();
        if (n == null) return;
        // 分组汇总通知不单独发，避免和子通知重复
        if ((n.flags & Notification.FLAG_GROUP_SUMMARY) != 0) return;

        Bundle extras = n.extras;
        String title = charSeq(extras, Notification.EXTRA_TITLE);
        String text = charSeq(extras, Notification.EXTRA_TEXT);
        if (text.isEmpty()) text = charSeq(extras, Notification.EXTRA_BIG_TEXT);
        if (text.isEmpty()) text = charSeq(extras, Notification.EXTRA_SUB_TEXT);
        if (title.isEmpty() && text.isEmpty()) return;

        // 5 秒内相同 title+text 去重（通知更新/重复投递）
        long now = System.currentTimeMillis();
        String key = title + "\n" + text;
        synchronized (recent) {
            Long last = recent.get(key);
            if (last != null && now - last < DEDUP_MS) return;
            recent.put(key, now);
            if (recent.size() > 100) {
                java.util.Iterator<Map.Entry<String, Long>> it =
                        recent.entrySet().iterator();
                while (it.hasNext()) {
                    if (now - it.next().getValue() > 60000) it.remove();
                }
            }
        }

        String type = isCall(title, text) ? "call" : "wake";
        Log.i(TAG, "wechat notify type=" + type + " title=" + title);
        WakeSender.send(this, type, title, text, null);
    }

    @Override
    public void onListenerConnected() {
        Log.i(TAG, "notification listener connected");
        KeepAliveService.start(this);
    }

    static boolean isCall(String title, String text) {
        String all = (title == null ? "" : title) + " " + (text == null ? "" : text);
        for (String kw : CALL_KEYWORDS) {
            if (all.contains(kw)) return true;
        }
        return false;
    }

    private static String charSeq(Bundle extras, String key) {
        if (extras == null) return "";
        CharSequence cs = extras.getCharSequence(key);
        return cs == null ? "" : cs.toString().trim();
    }
}
