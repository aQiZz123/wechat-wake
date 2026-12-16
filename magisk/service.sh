#!/system/bin/sh
# 开机启动守护进程（KernelSU / Magisk 均支持 service.sh）
MODDIR=${0%/*}
until [ "$(getprop sys.boot_completed)" = "1" ]; do sleep 5; done
sleep 5
mkdir -p /data/adb/wechat-wake
chmod 755 "$MODDIR/bin/wake-client"
# 掉线通知助手 APK: cmd notification 的 shell_cmd 通道在小米等系统上
# 被压制不显示, 改由助手应用发高优先级通知。自动安装+预授权通知权限,
# 失败不阻塞守护进程。
if [ -f "$MODDIR/helper.apk" ]; then
    if ! pm path com.aqizzz.wechatwake.helper >/dev/null 2>&1; then
        # 开机时 pm 可能未就绪, 静默安装会失败: 重试最多 5 次
        i=0
        while [ $i -lt 5 ]; do
            if pm install -r "$MODDIR/helper.apk" >> /data/local/tmp/wechat-wake.log 2>&1; then
                break
            fi
            i=$((i + 1))
            sleep 10
        done
        # 新装应用处于 stopped 状态收不到广播: 启动一次说明页解除
        # (仅首次安装时弹一次, 之后开机不再启动)
        am start -n com.aqizzz.wechatwake.helper/.MainActivity >/dev/null 2>&1
    fi
    pm grant com.aqizzz.wechatwake.helper android.permission.POST_NOTIFICATIONS >/dev/null 2>&1
fi
while true; do
    # 配置优先 /data/adb/wechat-wake/config.env（设置页写入，热加载），
    # 其次模块目录 config.env（预填版）。未配置时守护进程等待配置不退出。
    "$MODDIR/bin/wake-client" "$MODDIR/config.env" >> /data/local/tmp/wechat-wake.log 2>&1
    sleep 10
done
