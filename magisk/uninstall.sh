#!/system/bin/sh
pkill -f wake-client 2>/dev/null
pm uninstall com.aqizzz.wechatwake.helper >/dev/null 2>&1
rm -f /data/local/tmp/wechat-wake.log
# /data/adb/wechat-wake/config.env 保留，重装模块可继续用；彻底清除请手动删除该目录
