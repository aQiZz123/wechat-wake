#!/system/bin/sh
# Magisk「执行」按钮 / KSU 兜底：显示当前配置与连接状态
echo "== 微信唤醒 =="
CFG=/data/adb/wechat-wake/config.env
[ -f "$CFG" ] || CFG="${0%/*}/config.env"
if [ -f "$CFG" ]; then
  echo "配置文件: $CFG"
  grep -E '^(SERVER_URL|WAKE_MODE)=' "$CFG"
  grep -q '^TOKEN=.\+' "$CFG" && echo "TOKEN=******（已设置）" || echo "TOKEN=（未设置）"
else
  echo "尚未配置"
fi
echo ""
echo "连接状态:"
curl -s -m 3 http://127.0.0.1:18790/api/status 2>/dev/null \
  || toybox wget -qO- http://127.0.0.1:18790/api/status 2>/dev/null \
  || echo "守护进程未响应（刚刷入请重启手机）"
echo ""
echo "设置地址: KernelSU 打开模块设置页；Magisk 浏览器打开 http://127.0.0.1:18790"
echo "日志: /data/local/tmp/wechat-wake.log"
