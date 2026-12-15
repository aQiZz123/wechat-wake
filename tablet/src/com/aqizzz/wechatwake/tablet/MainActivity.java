package com.aqizzz.wechatwake.tablet;

import android.Manifest;
import android.app.Activity;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.net.Uri;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

/** 设置界面：服务器地址/令牌/账号名、测试唤醒、通知监听权限入口、最近发送结果。 */
public class MainActivity extends Activity {
    private EditText serverInput;
    private EditText tokenInput;
    private EditText accountInput;
    private TextView statusView;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable refresher = new Runnable() {
        @Override
        public void run() {
            refreshStatus();
            handler.postDelayed(this, 2000);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = dp(20);
        root.setPadding(pad, pad, pad, pad);

        TextView title = new TextView(this);
        title.setText("微信唤醒 · 平板监听");
        title.setTextSize(22);
        root.addView(title);

        TextView intro = new TextView(this);
        intro.setText("平板登录微信 Pad 版后，本 App 监听微信通知，"
                + "有新消息就给信号服务发唤醒信号，手机模块拉起微信弹原生通知。"
                + "平板与 PC 微信、手机互不互踢。");
        intro.setPadding(0, dp(8), 0, dp(16));
        root.addView(intro);

        root.addView(label("服务器地址（只填 IP/域名即可，端口自动补 18787）"));
        serverInput = input("例如 1.2.3.4", InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_VARIATION_URI);
        serverInput.setText(Prefs.server(this));
        root.addView(serverInput);

        root.addView(label("令牌（Web 后台「通用模块填写信息」里的令牌）"));
        tokenInput = input("粘贴令牌", InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        tokenInput.setText(Prefs.token(this));
        root.addView(tokenInput);

        root.addView(label("账号名（掉线/唤醒日志里区分账号用）"));
        accountInput = input("平板", InputType.TYPE_CLASS_TEXT);
        accountInput.setText(Prefs.accountName(this));
        root.addView(accountInput);

        Button save = button("保存设置");
        save.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                saveConfig();
                String normalized = Prefs.normalizeServer(serverInput.getText().toString());
                Toast.makeText(MainActivity.this,
                        normalized.isEmpty() ? "已保存（地址为空）" : "已保存，信号地址：" + normalized,
                        Toast.LENGTH_LONG).show();
                refreshStatus();
            }
        });
        root.addView(save);

        Button perm = button("打开通知监听权限设置");
        perm.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                try {
                    startActivity(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "打不开权限设置，请到系统设置里找「通知使用权」",
                            Toast.LENGTH_LONG).show();
                }
            }
        });
        root.addView(perm);

        Button battery = button("关闭电池优化（锁屏不断连，必开）");
        battery.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                try {
                    PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
                    if (pm != null && pm.isIgnoringBatteryOptimizations(getPackageName())) {
                        Toast.makeText(MainActivity.this, "已关闭电池优化", Toast.LENGTH_SHORT).show();
                        return;
                    }
                    Intent i = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                            Uri.parse("package:" + getPackageName()));
                    startActivity(i);
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "请到系统设置里把本 App 和微信都设为「无限制」",
                            Toast.LENGTH_LONG).show();
                }
            }
        });
        root.addView(battery);

        Button test = button("发送测试唤醒");
        test.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                saveConfig();
                if (!Prefs.configured(MainActivity.this)) {
                    Toast.makeText(MainActivity.this, "先填服务器地址和令牌", Toast.LENGTH_SHORT).show();
                    return;
                }
                Toast.makeText(MainActivity.this, "发送中…", Toast.LENGTH_SHORT).show();
                WakeSender.send(MainActivity.this, "wake", "平板监听测试",
                        "这是一条测试唤醒信号", new WakeSender.Callback() {
                            @Override
                            public void onResult(final boolean ok, final String message) {
                                runOnUiThread(new Runnable() {
                                    @Override
                                    public void run() {
                                        Toast.makeText(MainActivity.this, message,
                                                Toast.LENGTH_LONG).show();
                                        refreshStatus();
                                    }
                                });
                            }
                        });
            }
        });
        root.addView(test);

        statusView = new TextView(this);
        statusView.setPadding(0, dp(16), 0, 0);
        statusView.setTextSize(15);
        root.addView(statusView);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(root);
        setContentView(scroll);

        // Android 13+ 常驻通知需要通知权限
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 1);
        }
        KeepAliveService.start(this);
    }

    @Override
    protected void onResume() {
        super.onResume();
        handler.post(refresher);
    }

    @Override
    protected void onPause() {
        super.onPause();
        handler.removeCallbacks(refresher);
    }

    private void saveConfig() {
        Prefs.get(this).edit()
                .putString(Prefs.KEY_SERVER, serverInput.getText().toString().trim())
                .putString(Prefs.KEY_TOKEN, tokenInput.getText().toString().trim())
                .putString(Prefs.KEY_ACCOUNT, accountInput.getText().toString().trim())
                .apply();
        KeepAliveService.start(this);
    }

    private void refreshStatus() {
        boolean listenerOn = isListenerEnabled();
        String last = Prefs.get(this).getString(Prefs.KEY_LAST_RESULT, "暂无");
        String normalized = Prefs.normalizeServer(Prefs.server(this));
        statusView.setText(
                "通知监听权限：" + (listenerOn ? "已开启 ✅" : "未开启 ❌（点上面按钮开启）") + "\n"
                        + "信号地址：" + (normalized.isEmpty() ? "未填写" : normalized) + "\n"
                        + "最近一次发送：" + last);
    }

    private boolean isListenerEnabled() {
        String enabled = Settings.Secure.getString(
                getContentResolver(), "enabled_notification_listeners");
        if (enabled == null) return false;
        ComponentName cn = new ComponentName(this, NotifyListener.class);
        return enabled.contains(cn.flattenToString())
                || enabled.contains(getPackageName());
    }

    private TextView label(String text) {
        TextView tv = new TextView(this);
        tv.setText(text);
        tv.setPadding(0, dp(12), 0, dp(4));
        return tv;
    }

    private EditText input(String hint, int type) {
        EditText et = new EditText(this);
        et.setHint(hint);
        et.setInputType(type);
        et.setSingleLine(true);
        return et;
    }

    private Button button(String text) {
        Button b = new Button(this);
        b.setText(text);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(12);
        b.setLayoutParams(lp);
        return b;
    }

    private int dp(int v) {
        return (int) (v * getResources().getDisplayMetrics().density + 0.5f);
    }
}
