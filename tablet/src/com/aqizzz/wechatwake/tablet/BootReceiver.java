package com.aqizzz.wechatwake.tablet;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** 开机/更新后拉起前台常驻服务（通知监听由系统自动重新绑定）。 */
public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        KeepAliveService.start(context);
    }
}
