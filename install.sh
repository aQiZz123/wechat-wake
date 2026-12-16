#!/usr/bin/env bash
# ============================================================
# 微信唤醒 一键安装脚本
# 云服务器跑 Linux 微信容器（AT-SPI 监听会话列表）
# + wake-server 信号服务（默认 18787）
# 手机 Magisk 模块长连接信号服务，有新消息唤醒微信弹原生通知。
#
# 用法（在服务器上以 root 执行）：
# sudo bash install.sh
# 可选环境变量：
# SERVER_IP=1.2.3.4 手机模块里预填的服务器公网 IP（默认自动探测）
# WAKE_PORT=18787 信号服务端口
# ADMIN_PORT=18789 Web 后台端口（扫码登录/多账号管理/下载模块/看状态）
# WECHAT_ACCOUNTS=1 微信账号数（多账号：一账号一容器，默认 1；
#   每账号约占 0.4-0.6GB 内存，也可装完在 Web 后台「添加账号」）
# RESET_ADMIN_PASSWORD=1 重置后台管理员密码（默认重跑沿用旧密码）
# SKIP_DOCKER_INSTALL=1 跳过 Docker 自动安装（已装好时）
# 脚本幂等：重跑不会覆盖已有令牌和微信数据。
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" && pwd)"
WAKE_PORT="${WAKE_PORT:-18787}"
ADMIN_PORT="${ADMIN_PORT:-18789}"
WECHAT_ACCOUNTS="${WECHAT_ACCOUNTS:-1}"
WAKE_DIR="/opt/wechat-wake"
CLOUD_DIR="/opt/wechat-cloud"
MODULE_ZIP="/root/wechat-wake-magisk.zip"
# ---------- 自举：curl | bash 时本地没有项目文件，自动下载仓库 ----------
REPO_URL="${REPO_URL:-https://github.com/aQiZz123/wechat-wake}"
if [ ! -f "$SCRIPT_DIR/wechat-cloud/Dockerfile" ] || [ ! -d "$SCRIPT_DIR/magisk" ]; then
  echo "[安装] 本地无项目文件，从仓库下载：$REPO_URL"
  case "$REPO_URL" in
    *"<OWNER>"*)
      echo "[失败] 仓库地址还是占位符。请先在 install.sh 里把 <OWNER>/<REPO> 换成实际仓库，" >&2
      echo "       或运行：curl -fsSL <install.sh地址> | REPO_URL=https://github.com/你的账号/你的仓库 sudo -E bash" >&2
      exit 1 ;;
  esac
  command -v curl >/dev/null 2>&1 || { echo "[失败] 需要 curl 下载项目文件" >&2; exit 1; }
  TMP_DL="$(mktemp -d)"
  case "$REPO_URL" in
    *.tar.gz|*.tgz) TARBALL_URL="$REPO_URL" ;;
    *) TARBALL_URL="${REPO_URL%/}/archive/refs/heads/main.tar.gz" ;;
  esac
  # 国内直连 GitHub 压缩包常卡住：依次试直连与镜像，单次限时避免无限等待
  DL_OK=0
  for DL_URL in "$TARBALL_URL" "https://gh-proxy.com/$TARBALL_URL" "https://ghproxy.net/$TARBALL_URL"; do
    echo "[安装] 下载项目包：$DL_URL"
    if curl -fsSL --connect-timeout 10 --max-time 120 "$DL_URL" -o "$TMP_DL/repo.tar.gz" && [ -s "$TMP_DL/repo.tar.gz" ]; then
      DL_OK=1; break
    fi
    echo "[安装] 该地址下载失败，换下一个…" >&2
  done
  [ "$DL_OK" = "1" ] || { echo "[失败] 项目包下载失败，可手动下载仓库 zip 解压后运行 bash install.sh" >&2; exit 1; }
  tar xzf "$TMP_DL/repo.tar.gz" -C "$TMP_DL"
  EXTRACTED="$(find "$TMP_DL" -maxdepth 2 -name install.sh -type f | head -n1)"
  [ -n "$EXTRACTED" ] || { echo "[失败] 下载包里没找到 install.sh" >&2; exit 1; }
  SCRIPT_DIR="$(dirname "$EXTRACTED")"
  echo "[安装] 项目文件已下载到 $SCRIPT_DIR，继续安装…"
fi


log() { echo -e "\033[1;32m[安装]\033[0m $*";}
warn() { echo -e "\033[1;33m[警告]\033[0m $*";}
die() { echo -e "\033[1;31m[失败]\033[0m $*" >&2; exit 1;}

# ---------- 0. 前置检查 ----------
[ "$(id -u)" = "0" ] || die "请以 root 运行：sudo bash install.sh"
command -v systemctl >/dev/null 2>&1 || die "需要 systemd 的 Linux（Debian/Ubuntu/CentOS/OpenCloudOS/RHEL）"

ARCH_RAW="$(uname -m)"
case "$ARCH_RAW" in
x86_64|amd64) ARCH="amd64";;
aarch64|arm64) ARCH="arm64";;
*) die "不支持的架构：$ARCH_RAW（仅 x86_64 / arm64）";;
esac
log "系统架构：$ARCH_RAW -> $ARCH"

OS_ID="unknown"; OS_LIKE=""
if [ -r /etc/os-release ]; then
# shellcheck disable=SC1091
. /etc/os-release
OS_ID="${ID:-unknown}"; OS_LIKE="${ID_LIKE:-}"
fi
log "操作系统：$OS_ID ${VERSION_ID:-}"

case "$WECHAT_ACCOUNTS" in
''|*[!0-9]*) die "WECHAT_ACCOUNTS 必须是正整数（当前：$WECHAT_ACCOUNTS）" ;;
esac
[ "$WECHAT_ACCOUNTS" -ge 1 ] && [ "$WECHAT_ACCOUNTS" -le 20 ] \
  || die "WECHAT_ACCOUNTS 范围 1-20（当前：$WECHAT_ACCOUNTS）"
log "微信账号数：$WECHAT_ACCOUNTS（一账号一容器，任一账号来消息都唤醒同一台手机）"
command -v python3 >/dev/null 2>&1 || die "需要 python3（Web 后台与多账号配置生成），请安装后重跑"

# 内存提示（不强制）：每账号约 0.4-0.6GB，限额 1100MB/账号
MEM_MB="$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)"
SWAP_MB="$(awk '/SwapTotal/{print int($2/1024)}' /proc/meminfo)"
log "内存 ${MEM_MB}MB，Swap ${SWAP_MB}MB"
NEED_MB=$((WECHAT_ACCOUNTS * 600 + 512))
if [ "$MEM_MB" -lt "$NEED_MB" ]; then
warn "$WECHAT_ACCOUNTS 个账号预计需约 ${NEED_MB}MB 内存（每账号约 0.4-0.6GB），当前 ${MEM_MB}MB 偏紧，建议加 swap 或减少账号数"
fi
if [ "$MEM_MB" -lt 1800 ] && [ "$SWAP_MB" -lt 1024 ]; then
warn "内存偏小：微信容器限 1100MB/账号，建议内存≥2GB（多账号按每账号 +0.6GB 估），或先加 swap："
warn " fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile"
warn " echo '/swapfile none swap sw 0 0' >> /etc/fstab"
fi

# ---------- 1. Docker ----------
install_docker() {
log "未检测到 Docker，开始自动安装（官方脚本 get.docker.com）…"
if command -v curl >/dev/null 2>&1; then
curl -fsSL https://get.docker.com | sh || true
fi
if ! command -v docker >/dev/null 2>&1; then
log "官方脚本未成功，尝试系统包管理器…"
case " $OS_ID $OS_LIKE " in
*" debian "*|*" ubuntu "*)
apt-get update && apt-get install -y docker.io docker-compose-v2 \
|| apt-get install -y docker.io docker-compose \
|| die "Docker 安装失败，请手动安装后重跑：https://docs.docker.com/engine/install/"
;;
*" rhel "*|*" centos "*|*" fedora "*|*" opencloudos "*)
(command -v dnf >/dev/null && dnf install -y docker docker-compose-plugin) \
|| (command -v yum >/dev/null && yum install -y docker) \
|| die "Docker 安装失败。OpenCloudOS/CentOS 可参考：https://docs.docker.com/engine/install/centos/ 手动装好后重跑本脚本"
;;
*)
die "无法自动识别发行版安装 Docker，请手动安装 Docker + Compose 插件后重跑"
;;
esac
fi
}

if command -v docker >/dev/null 2>&1; then
log "Docker 已安装：$(docker --version)"
elif [ "${SKIP_DOCKER_INSTALL:-0}" = "1" ]; then
die "未检测到 Docker 且 SKIP_DOCKER_INSTALL=1，请先装 Docker"
else
install_docker
fi
systemctl enable --now docker >/dev/null 2>&1 || service docker start || true
docker info >/dev/null 2>&1 || die "Docker 守护进程未运行，请检查：systemctl status docker"

# Compose 命令探测（插件版优先）
if docker compose version >/dev/null 2>&1; then
COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
COMPOSE="docker-compose"
else
die "未找到 Docker Compose（docker compose 插件或 docker-compose），请安装后重跑"
fi
log "Compose 命令：$COMPOSE"

# ---------- 2. 令牌（幂等：已有则复用） ----------
mkdir -p "$WAKE_DIR" "$CLOUD_DIR"
if [ -f "$WAKE_DIR/wake.env" ] && grep -q '^WAKE_TOKEN=.\+' "$WAKE_DIR/wake.env"; then
TOKEN="$(sed -n 's/^WAKE_TOKEN=//p' "$WAKE_DIR/wake.env" | head -n1)"
log "检测到已有令牌，复用（重跑不换令牌，手机模块不用重刷）"
else
if command -v openssl >/dev/null 2>&1; then
TOKEN="$(openssl rand -hex 24)"
else
TOKEN="$(head -c 48 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-48)"
fi
log "已生成随机令牌"
fi
[ -n "$TOKEN" ] || die "令牌生成失败"

# ---------- 3. wake-server 信号服务 ----------
log "部署 wake-server 到 $WAKE_DIR …"
if [ "${BUILD_FROM_SOURCE:-0}" = "1" ] && command -v go >/dev/null 2>&1; then
  log "用本机 Go 从源码编译 wake-server…"
  (cd "$SCRIPT_DIR/server" && CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o "$WAKE_DIR/wake-server" .)
else
  install -m 755 "$SCRIPT_DIR/bin/wake-server-linux-$ARCH" "$WAKE_DIR/wake-server"
fi
umask 077
cat > "$WAKE_DIR/wake.env" <<EOF
WAKE_TOKEN=$TOKEN
WAKE_PORT=$WAKE_PORT
EOF
chmod 600 "$WAKE_DIR/wake.env"

cat > /etc/systemd/system/wechat-wake.service <<EOF
[Unit]
Description=WeChat wake signal server
After=network.target
[Service]
EnvironmentFile=$WAKE_DIR/wake.env
ExecStart=$WAKE_DIR/wake-server
Restart=always
RestartSec=3
MemoryMax=64M
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now wechat-wake >/dev/null 2>&1 || systemctl restart wechat-wake
sleep 1
if command -v curl >/dev/null 2>&1; then
HEALTH="$(curl -s -m 5 "http://127.0.0.1:$WAKE_PORT/health" || true)"
log "wake-server 健康检查：${HEALTH:-无响应（稍后看 journalctl -u wechat-wake）}"
fi

# ---------- 4. 微信容器 ----------
log "部署微信容器文件到 $CLOUD_DIR …"
# 只覆盖程序文件，不动 config/（微信数据）和 cache/（已下载微信）
cp -f "$SCRIPT_DIR/wechat-cloud/Dockerfile" \
"$SCRIPT_DIR/wechat-cloud/entrypoint.sh" \
"$SCRIPT_DIR/wechat-cloud/docker-compose.yml" \
"$SCRIPT_DIR/wechat-cloud/watcher.py" \
"$SCRIPT_DIR/wechat-cloud/atspi_common.py" \
"$SCRIPT_DIR/wechat-cloud/atspi_live.py" \
"$SCRIPT_DIR/wechat-cloud/probe.py" \
"$CLOUD_DIR/"
chmod 755 "$CLOUD_DIR/entrypoint.sh"
mkdir -p "$CLOUD_DIR/config" "$CLOUD_DIR/cache"
# 多账号：生成/更新 accounts.json + docker-compose.yml + 每账号 relay.env
# 账号1兼容旧部署（容器 wechat-cloud、数据 config/、端口 18788，不丢登录）；
# 新账号容器 wechat-cloud-<id>、数据 accounts/<id>/config、桌面端口递增
# （跳过信号/后台端口）。已有账号与数据不覆盖，WECHAT_ACCOUNTS 只增不减。
log "初始化 $WECHAT_ACCOUNTS 个微信账号（已有账号保留）…"
CLOUD_DIR="$CLOUD_DIR" WAKE_ENV="$WAKE_DIR/wake.env" WAKE_PORT="$WAKE_PORT" \
  ADMIN_PORT="$ADMIN_PORT" \
  python3 "$SCRIPT_DIR/admin/admin.py" --init-accounts "$WECHAT_ACCOUNTS"

log "构建并启动微信容器（$WECHAT_ACCOUNTS 个账号；首次构建装依赖+下载微信，可能几分钟）…"
cd "$CLOUD_DIR"
# shellcheck disable=SC2086
$COMPOSE up -d --build
log "容器状态："
docker ps --filter name=wechat-cloud --format ' {{.Names}} {{.Status}} {{.Ports}}' || true

# ---------- 5. 防火墙 ----------
log "防火墙：需要放行 TCP $WAKE_PORT（手机长连接信号服务）"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi 'active'; then
ufw allow "$WAKE_PORT/tcp" >/dev/null && log " 已用 ufw 放行 $WAKE_PORT/tcp"
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
firewall-cmd --permanent --add-port="$WAKE_PORT/tcp" >/dev/null \
&& firewall-cmd --reload >/dev/null \
&& log " 已用 firewalld 放行 $WAKE_PORT/tcp"
else
warn " 未检测到启用的 ufw/firewalld，本机防火墙未改动"
fi
warn " 云服务器还需在控制台「安全组」放行 TCP $WAKE_PORT，否则手机连不上"
warn " 各账号网页桌面端口（18788 起递增）只绑 127.0.0.1，不要在安全组放行"
warn " Web 后台端口 $ADMIN_PORT 不自动放行：确认要公网访问后台时，"
warn " 再手动放行本机防火墙与安全组 TCP $ADMIN_PORT（后台有随机密码登录，"
warn " 但仍强烈建议配合反代 HTTPS 或只在内网/VPN/SSH 隧道里访问）"

# ---------- 6. 生成预填 Magisk 模块 ----------
SERVER_IP="${SERVER_IP:-}"
if [ -z "$SERVER_IP" ] && command -v curl >/dev/null 2>&1; then
for u in https://ifconfig.me https://api.ipify.org https://ipinfo.io/ip; do
SERVER_IP="$(curl -s -m 5 "$u" 2>/dev/null | tr -d ' \n' || true)"
case "$SERVER_IP" in *.*.*.*) break;; *) SERVER_IP="";; esac
done
fi
if [ -z "$SERVER_IP" ]; then
SERVER_IP="你的服务器公网IP"
warn "未能自动探测公网 IP，模块里先填占位符；刷入前请改，或用 SERVER_IP=x.x.x.x 重跑"
fi
log "服务器公网 IP：$SERVER_IP"

log "生成预填地址+令牌的 Magisk 模块 zip …"
TMP_MOD="$(mktemp -d)"
trap 'rm -rf "$TMP_MOD"' EXIT
cp -r "$SCRIPT_DIR/magisk/." "$TMP_MOD/"
[ -f "$TMP_MOD/bin/wake-client" ] || { mkdir -p "$TMP_MOD/bin"; cp "$SCRIPT_DIR/bin/wake-client-android-arm64" "$TMP_MOD/bin/wake-client"; }
sed -e "s|__SERVER_URL__|http://$SERVER_IP:$WAKE_PORT|" \
-e "s|__TOKEN__|$TOKEN|" \
"$SCRIPT_DIR/magisk/config.env.template" > "$TMP_MOD/config.env"
rm -f "$TMP_MOD/config.env.template"
chmod 755 "$TMP_MOD/service.sh" "$TMP_MOD/uninstall.sh" "$TMP_MOD/bin/wake-client"
chmod 600 "$TMP_MOD/config.env"
rm -f "$MODULE_ZIP"
if command -v zip >/dev/null 2>&1; then
(cd "$TMP_MOD" && zip -qr "$MODULE_ZIP" .)
elif command -v python3 >/dev/null 2>&1; then
python3 - "$TMP_MOD" "$MODULE_ZIP" <<'PYEOF'
import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
for root, _dirs, files in os.walk(src):
for f in files:
p = os.path.join(root, f)
z.write(p, os.path.relpath(p, src))
PYEOF
else
die "需要 zip 或 python3 来打包 Magisk 模块，请安装后重跑（其余已部署完成）"
fi
log "Magisk 模块已生成：$MODULE_ZIP"


# ---------- 6.5 Web 后台（扫码/下载模块/看状态，不用 SSH 隧道） ----------
log "部署 Web 后台到 $WAKE_DIR/admin.py（端口 $ADMIN_PORT）…"
command -v python3 >/dev/null 2>&1 || die "Web 后台需要 python3，请安装后重跑"
install -m 755 "$SCRIPT_DIR/admin/admin.py" "$WAKE_DIR/admin.py"
# 版本标识：后台显示当前版本并据此检查/热更新
if [ -f "$SCRIPT_DIR/VERSION" ]; then
  install -m 644 "$SCRIPT_DIR/VERSION" "$WAKE_DIR/VERSION"
  log "当前版本：$(cat "$WAKE_DIR/VERSION")（后台「版本与更新」可检查/热更新）"
fi
ADMIN_ENV="$WAKE_DIR/admin.env"
ADMIN_PASSWORD=""
if [ -f "$ADMIN_ENV" ] && grep -q '^ADMIN_PASSWORD_HASH=pbkdf2' "$ADMIN_ENV" \
   && [ "${RESET_ADMIN_PASSWORD:-0}" != "1" ]; then
  log "检测到已有后台密码，沿用（忘记密码用 RESET_ADMIN_PASSWORD=1 重跑重置）"
  # 保留旧哈希，只更新端口等配置
  OLD_HASH="$(sed -n 's/^ADMIN_PASSWORD_HASH=//p' "$ADMIN_ENV" | head -n1)"
else
  if command -v openssl >/dev/null 2>&1; then
    ADMIN_PASSWORD="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-16)"
  else
    ADMIN_PASSWORD="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-16)"
  fi
  OLD_HASH="$(python3 "$WAKE_DIR/admin.py" --hash-password "$ADMIN_PASSWORD")"
  log "已生成后台管理员随机密码（结束时打印，只显示这一次）"
fi
umask 077
cat > "$ADMIN_ENV" <<EOF
ADMIN_BIND=0.0.0.0
ADMIN_PORT=$ADMIN_PORT
ADMIN_PASSWORD_HASH=$OLD_HASH
ADMIN_ENV_FILE=$ADMIN_ENV
WAKE_PORT=$WAKE_PORT
MODULE_ZIP=$MODULE_ZIP
CLOUD_DIR=$CLOUD_DIR
EOF
chmod 600 "$ADMIN_ENV"
cat > /etc/systemd/system/wechat-wake-admin.service <<EOF
[Unit]
Description=WeChat wake web admin
After=network.target docker.service
[Service]
EnvironmentFile=$ADMIN_ENV
ExecStart=/usr/bin/python3 $WAKE_DIR/admin.py
Restart=always
RestartSec=3
MemoryMax=128M
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now wechat-wake-admin >/dev/null 2>&1 || systemctl restart wechat-wake-admin
sleep 1
if command -v curl >/dev/null 2>&1; then
  ADMIN_HEALTH="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$ADMIN_PORT/" || true)"
  log "Web 后台健康检查：HTTP ${ADMIN_HEALTH:-无响应}（200 正常）"
fi

# ---------- 7. 收尾说明 ----------
cat <<EOF

============================================================
✅ 安装完成！还剩两步手动操作：

【方式一·推荐】Web 后台扫码 + 下载模块（不用 SSH 隧道）
浏览器打开后台（先在云控制台安全组放行 TCP $ADMIN_PORT）：
http://$SERVER_IP:$ADMIN_PORT
EOF
if [ -n "$ADMIN_PASSWORD" ]; then
  echo "管理员密码：$ADMIN_PASSWORD   ← 只显示这一次，请记好"
else
  echo "管理员密码：沿用上次安装的密码（忘记了用 RESET_ADMIN_PASSWORD=1 重跑本脚本重置）"
fi
cat <<EOF
登录后在后台页面里：扫码登录云上微信（多账号在「微信账号」列表切换
账号、逐个扫码；也可点「添加账号」再加）、一键下载手机模块、
看手机连接状态和日志。首次启动容器要下载微信，等 1-2 分钟再扫码。
本次共 $WECHAT_ACCOUNTS 个账号，每账号分别用对应微信号扫码。
⚠️ 后台是明文 HTTP 且能看到微信画面：强烈建议配反代 HTTPS，
   或只在内网/VPN 访问；不用时可在安全组关闭 $ADMIN_PORT。

【方式二】SSH 隧道扫码（不暴露后台端口时）
在你自己电脑终端执行（保持窗口开着）：
ssh -L 18788:127.0.0.1:18788 root@$SERVER_IP
然后浏览器打开：
http://127.0.0.1:18788/vnc.html?autoconnect=true&resize=scale
手机微信扫码登录。（多账号把 18788 换成该账号桌面端口，
后台账号列表里可见，18788 起递增、跳过后台端口）

手机模块（二选一）
A. 预填版（已生成 $MODULE_ZIP）：后台一键下载或
   scp root@$SERVER_IP:$MODULE_ZIP .
   刷入重启即可，地址令牌已预填。
B. 通用版（仓库 Release 的 wechat-wake-magisk-generic.zip）：
   刷入重启后自己填服务器地址：
   - KernelSU：管理器打开本模块设置页，填
     服务器地址 http://$SERVER_IP:$WAKE_PORT 和令牌，保存自动重连
   - Magisk：手机浏览器打开 http://127.0.0.1:18790 填写保存
   令牌在 Web 后台「通用模块填写信息」里查看（登录后可见）

验证
后台首页看「手机连接数」应为 1；或服务器上：
curl http://127.0.0.1:$WAKE_PORT/health
然后划掉手机微信后台，用另一个号发消息，
微信应被唤醒并弹出原生通知。

常用命令：
信号服务日志：journalctl -u wechat-wake -f
后台日志：journalctl -u wechat-wake-admin -f
微信容器日志：docker logs -f wechat-cloud（多账号 wechat-cloud-<id>）
watcher 日志：docker exec wechat-cloud tail -f /home/wechat/watcher.log
重启全部账号：cd $CLOUD_DIR && $COMPOSE restart
账号列表文件：$CLOUD_DIR/accounts.json（后台增删改名自动维护）
============================================================
EOF
