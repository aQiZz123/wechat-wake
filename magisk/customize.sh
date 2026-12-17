#!/system/bin/sh
ui_print "*******************************"
ui_print " 微信唤醒 v2.2.7"
ui_print "*******************************"
ui_print "连接自建服务器信号，唤醒微信弹原生通知。"
ui_print "不保活微信，不经任何第三方推送。"
ui_print ""
ui_print "设置服务器地址："
ui_print " KernelSU：重启后在管理器打开本模块设置页填写"
ui_print " Magisk：重启后浏览器打开 http://127.0.0.1:18790"
ui_print "（预填版模块已带地址，可跳过设置）"
ui_print "日志: /data/local/tmp/wechat-wake.log"
mkdir -p /data/adb/wechat-wake
if [ ! -f /data/adb/wechat-wake/config.env ] && [ -f "$MODPATH/config.env" ] \
   && ! grep -q "__SERVER_URL__" "$MODPATH/config.env" 2>/dev/null; then
  cp "$MODPATH/config.env" /data/adb/wechat-wake/config.env
  chmod 600 /data/adb/wechat-wake/config.env
  ui_print "已导入预填服务器配置"
fi
# v2.2.4 起默认无冷却: 把旧版默认 COOLDOWN=20 迁移为 0 (自定义值不动)
if [ -f /data/adb/wechat-wake/config.env ] && grep -q "^COOLDOWN=20$" /data/adb/wechat-wake/config.env; then
  sed -i "s/^COOLDOWN=20$/COOLDOWN=0/" /data/adb/wechat-wake/config.env
  ui_print "已将旧版默认冷却 20 秒改为 0（信号来就唤醒）"
fi
set_perm "$MODPATH/service.sh" 0 0 0755
set_perm "$MODPATH/action.sh" 0 0 0755
set_perm "$MODPATH/bin/wake-client" 0 0 0755
set_perm "$MODPATH/config.env" 0 0 0600
set_perm "$MODPATH/uninstall.sh" 0 0 0755

# v2.2.7 起 activity 拉起后默认不回桌面 (旧默认 HOME_AFTER=1 会闪退式退回)
if [ -f /data/adb/wechat-wake/config.env ] && grep -q "^HOME_AFTER=1$" /data/adb/wechat-wake/config.env; then
  sed -i "s/^HOME_AFTER=1$/HOME_AFTER=0/" /data/adb/wechat-wake/config.env
  ui_print "已关闭拉起后回桌面（避免闪退式动画）"
fi
