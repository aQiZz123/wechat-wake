package com.aqizzz.wechatwake.helper;

import android.app.Activity;
import android.os.Bundle;
import android.widget.TextView;

/** 说明页：本应用由微信唤醒 root 模块自动安装，仅用于弹掉线通知。 */
public class MainActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        TextView tv = new TextView(this);
        tv.setText("微信唤醒通知助手\n\n"
                + "本应用由微信唤醒 root 模块自动安装，"
                + "仅用于在云端微信掉线/恢复时弹出本地通知，"
                + "不联网、不收集数据、无后台常驻。\n\n"
                + "卸载微信唤醒模块时会自动卸载本应用。");
        tv.setTextSize(16);
        tv.setPadding(48, 48, 48, 48);
        setContentView(tv);
    }
}
