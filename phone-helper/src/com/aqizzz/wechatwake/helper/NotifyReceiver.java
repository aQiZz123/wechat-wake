package com.aqizzz.wechatwake.helper;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

/** 接收守护进程广播，弹高优先级本地通知（掉线/恢复提醒）。 */
public class NotifyReceiver extends BroadcastReceiver {
    static final String CHANNEL_ID = "wechat_wake_alerts";

    @Override
    public void onReceive(Context context, Intent intent) {
        String title = intent.getStringExtra("title");
        String text = intent.getStringExtra("text");
        if (title == null || title.isEmpty()) title = "微信唤醒";
        if (text == null) text = "";

        NotificationManager nm =
                (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel ch = new NotificationChannel(
                    CHANNEL_ID, "微信唤醒", NotificationManager.IMPORTANCE_HIGH);
            ch.setDescription("云端微信掉线/恢复提醒");
            ch.enableVibration(true);
            nm.createNotificationChannel(ch);
        }

        Intent launch = context.getPackageManager()
                .getLaunchIntentForPackage("com.tencent.mm");
        PendingIntent pi = null;
        if (launch != null) {
            launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            pi = PendingIntent.getActivity(context, 0, launch,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        }

        Notification.Builder b = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(context, CHANNEL_ID)
                : new Notification.Builder(context);
        b.setSmallIcon(android.R.drawable.ic_dialog_email)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setAutoCancel(true)
                .setPriority(Notification.PRIORITY_HIGH)
                .setDefaults(Notification.DEFAULT_ALL);
        if (pi != null) b.setContentIntent(pi);
        nm.notify((int) (System.currentTimeMillis() & 0x7fffffff), b.build());
    }
}
