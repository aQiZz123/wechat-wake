#!/system/bin/sh
# 开机启动守护进程（KernelSU / Magisk 均支持 service.sh）
MODDIR=${0%/*}
until [ "$(getprop sys.boot_completed)" = "1" ]; do sleep 5; done
sleep 5
mkdir -p /data/adb/wechat-wake
chmod 755 "$MODDIR/bin/wake-client"
while true; do
    # 配置优先 /data/adb/wechat-wake/config.env（设置页写入，热加载），
    # 其次模块目录 config.env（预填版）。未配置时守护进程等待配置不退出。
    "$MODDIR/bin/wake-client" "$MODDIR/config.env" >> /data/local/tmp/wechat-wake.log 2>&1
    sleep 10
done
