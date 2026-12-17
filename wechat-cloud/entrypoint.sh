#!/bin/bash
# Cloud WeChat container: Xvfb + Openbox + D-Bus + AT-SPI + official Linux
# WeChat (accessibility env) + AT-SPI watcher posting wake events to host.
set -uo pipefail
export HOME=/home/wechat XDG_RUNTIME_DIR=/run/user/1000
export DISPLAY="${DISPLAY:-:99}" RESOLUTION="${RESOLUTION:-1280x1600}"
export QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
export GTK_MODULES=gail:atk-bridge NO_AT_BRIDGE=0
CACHE=/opt/wechat-cache
mkdir -p "$HOME" "$CACHE" "$XDG_RUNTIME_DIR"
log() { echo "[wechat-cloud] $*"; }

# 官方 Linux 微信下载地址（按架构选，可用 WECHAT_URL 覆盖）
case "$(uname -m)" in
  aarch64|arm64) DEFAULT_URL="https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_arm64.deb" ;;
  *)             DEFAULT_URL="https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb" ;;
esac
URL="${WECHAT_URL:-$DEFAULT_URL}"
find_wechat_bin() {
  local cand
  for cand in "$CACHE/app/opt/wechat/wechat" "$CACHE/app/usr/bin/wechat" \
              "$CACHE/app/opt/WeChat/wechat"; do
    [ -x "$cand" ] && { echo "$cand"; return 0; }
  done
  find "$CACHE/app" -maxdepth 5 -type f -name wechat -perm -u+x 2>/dev/null | head -n 1
}
# 多账号共享 cache: 用 flock 串行化首次下载/解压, 避免多个容器同时写坏缓存
if [ -z "$(find_wechat_bin)" ]; then
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$CACHE/.download.lock"
    flock 9 || true
  fi
  if [ -z "$(find_wechat_bin)" ]; then
    log "downloading official Linux WeChat from $URL ..."
    curl -fL --retry 3 --connect-timeout 20 -o "$CACHE/wechat.deb" "$URL" || {
      log "download failed"; exit 1; }
    rm -rf "$CACHE/app.tmp.$$" "$CACHE/app"; mkdir -p "$CACHE/app.tmp.$$"
    dpkg-deb -x "$CACHE/wechat.deb" "$CACHE/app.tmp.$$"
    mv "$CACHE/app.tmp.$$" "$CACHE/app"
  fi
  if command -v flock >/dev/null 2>&1; then
    flock -u 9 || true
    exec 9>&-
  fi
fi
log "account id=${ACCOUNT_ID:-1} (multi-account: one container per WeChat account)"
WECHAT_BIN="$(find_wechat_bin)"
[ -n "$WECHAT_BIN" ] || { log "wechat binary not found"; exit 1; }
log "wechat bin: $WECHAT_BIN"

# Persist machine-id in the data volume: a recreated container (hot
# update) must keep the same device identity, or WeChat may treat it
# as a new device and drop the login. Hostname/MAC are pinned in the
# generated compose file for the same reason.
if [ "$(id -u)" = "0" ]; then
  MID_FILE="$HOME/.machine-id"
  if grep -Eq '^[0-9a-f]{32}$' "$MID_FILE" 2>/dev/null; then
    MID="$(cat "$MID_FILE")"
  elif grep -Eq '^[0-9a-f]{32}$' /etc/machine-id 2>/dev/null; then
    MID="$(cat /etc/machine-id)"
    printf '%s\n' "$MID" > "$MID_FILE"
  else
    MID="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    printf '%s\n' "$MID" > "$MID_FILE"
  fi
  printf '%s\n' "$MID" > /etc/machine-id 2>/dev/null || true
  mkdir -p /var/lib/dbus 2>/dev/null || true
  printf '%s\n' "$MID" > /var/lib/dbus/machine-id 2>/dev/null || true
  chown wechat:wechat "$MID_FILE" 2>/dev/null || true
  chmod 644 "$MID_FILE" 2>/dev/null || true
fi

# Run the whole session as non-root user (Qt AT-SPI does not register as root)
if [ "$(id -u)" = "0" ]; then
  chown -R wechat:wechat "$HOME" "$CACHE" "$XDG_RUNTIME_DIR" 2>/dev/null || true
  chmod 700 "$XDG_RUNTIME_DIR" 2>/dev/null || true
  exec gosu wechat "$0" "$@"
fi

rm -f "/tmp/.X${DISPLAY#:}-lock" "/tmp/.X11-unix/X${DISPLAY#:}" 2>/dev/null || true
Xvfb "$DISPLAY" -screen 0 "${RESOLUTION}x24" -nolisten tcp &
for _ in $(seq 1 50); do xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 && break; sleep 0.2; done
eval "$(dbus-launch --sh-syntax)"
# Pin the accessibility bus address: a stray second at-spi bus
# (e.g. from a docker exec without XDG_RUNTIME_DIR) can hijack
# org.a11y.Bus discovery, after which a restarted watcher finds
# an empty bus and never sees WeChat again.
export AT_SPI_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/at-spi/bus_${DISPLAY#:}"
cat > /tmp/atspi-env.sh <<EOT
export DISPLAY=$DISPLAY
export DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS
export AT_SPI_BUS_ADDRESS=$AT_SPI_BUS_ADDRESS
export XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR
export HOME=$HOME
export QT_ACCESSIBILITY=1
export GTK_MODULES=gail:atk-bridge
export NO_AT_BRIDGE=0
EOT
for cand in /usr/libexec/at-spi-bus-launcher /usr/lib/at-spi2-core/at-spi-bus-launcher; do
  [ -x "$cand" ] && { "$cand" --launch-immediately & break; }
done
# Single desktop: otherwise mouse wheel over the web desktop switches
# Openbox workspaces and the WeChat window "disappears".
mkdir -p "$HOME/.config/openbox"
sed -e 's|<number>4</number>|<number>1</number>|' \
    /etc/xdg/openbox/rc.xml > "$HOME/.config/openbox/rc.xml" 2>/dev/null || true
openbox >/dev/null 2>&1 &
x11vnc -display "$DISPLAY" -localhost -forever -shared -nopw -rfbport 5900 \
  -noxdamage -wait 5 -defer 5 -threads >/dev/null 2>&1 &
websockify --web=/usr/share/novnc 6080 localhost:5900 >/dev/null 2>&1 &
log "web desktop ready on 6080 (container-internal, host binds 127.0.0.1:18788)"

# Watcher: posts wake events to host wake-server. Token from mounted env file.
if [ -f /run/secrets/relay.env ]; then
  (
    set -a; . /run/secrets/relay.env; set +a
    export RELAY_URL="${RELAY_URL:-http://host.docker.internal:18787/wake}"
    unset WXPUSHER_SPT
    cd /opt/prototype
    while true; do
      python3 watcher.py --interval 2 --quiet 1 >> "$HOME/watcher.log" 2>&1
      echo "[watcher] exited, restart in 10s" >> "$HOME/watcher.log"
      sleep 10
    done
  ) &
  log "watcher started"
else
  log "no /run/secrets/relay.env, watcher disabled"
fi

# Graceful stop: docker stop sends TERM to PID 1 (this script).
# Forward it to WeChat and wait, so it can flush login state instead
# of being SIGKILLed after the grace period (compose sets 30s).
STOPPING=0
WECHAT_PID=""
on_term() {
  STOPPING=1
  log "received TERM, stopping wechat gracefully"
  if [ -n "$WECHAT_PID" ]; then
    kill -TERM "$WECHAT_PID" 2>/dev/null || true
  fi
}
trap on_term TERM INT

while [ "$STOPPING" = "0" ]; do
  "$WECHAT_BIN" &
  WECHAT_PID=$!
  wait "$WECHAT_PID" || true
  WECHAT_PID=""
  [ "$STOPPING" = "1" ] && break
  log "wechat exited, restart in 5s"
  sleep 5
done
log "entrypoint exiting"
