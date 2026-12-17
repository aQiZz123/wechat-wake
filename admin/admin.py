#!/usr/bin/env python3
# 微信唤醒 Web 后台（零依赖，Python 标准库）
# 功能：密码登录 / 状态仪表盘 / 多微信账号管理（添加/改名/启停/删除）
#       / 内嵌 noVNC 扫码登录（按账号反向代理 HTTP+WebSocket）
#       / 下载预填 Magisk 模块 / 查看日志
#
# 多账号模型：一个微信账号 = 一个容器 (wechat-cloud / wechat-cloud-<id>)，
# 账号列表持久化在 $CLOUD_DIR/accounts.json，docker-compose.yml 由本程序
# 按账号列表生成。所有账号的 watcher 向同一 wake-server 发唤醒，
# 手机模块不变，任一账号来消息都唤醒同一台手机。
# 账号 1 兼容旧单账号部署：容器名 wechat-cloud、数据目录 config/、
# 网页桌面端口 18788，升级不丢登录数据。
#
# 配置走环境变量（install.sh 写入 /opt/wechat-wake/admin.env，chmod 600）：
#   ADMIN_BIND            监听地址，默认 0.0.0.0
#   ADMIN_PORT            监听端口，默认 18789
#   ADMIN_PASSWORD_HASH   pbkdf2 哈希（必填，无哈希拒绝启动）
#   ADMIN_ENV_FILE        admin.env 路径（改密码时回写哈希），
#                         默认 /opt/wechat-wake/admin.env
#   WAKE_PORT             信号服务端口，默认 18787（查 clients 数）
#   MODULE_ZIP            预填模块 zip 路径，默认 /root/wechat-wake-magisk.zip
#   CLOUD_DIR             微信容器目录，默认 /opt/wechat-cloud
#   ACCOUNTS_FILE         账号列表文件，默认 $CLOUD_DIR/accounts.json
#   DOCKER_BIN            docker 命令路径，默认 docker（测试可注入 mock）
#
# 注意：后台以 root 运行（systemd），添加/删除账号会调用 docker compose
# 创建/删除容器；所有接口都需管理员登录态，账号 id/名称严格校验防注入。
#
# 生成密码哈希：python3 admin.py --hash-password '你的密码'
# 初始化账号（install.sh 用）：python3 admin.py --init-accounts N
import fcntl
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import shutil
import socket
import platform
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BIND = os.environ.get("ADMIN_BIND", "0.0.0.0")
PORT = int(os.environ.get("ADMIN_PORT", "18789"))
PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
ADMIN_ENV_FILE = os.environ.get(
    "ADMIN_ENV_FILE", "/opt/wechat-wake/admin.env")
WAKE_PORT = int(os.environ.get("WAKE_PORT", "18787"))
MODULE_ZIP = os.environ.get("MODULE_ZIP", "/root/wechat-wake-magisk.zip")
WAKE_ENV = os.environ.get("WAKE_ENV", "/opt/wechat-wake/wake.env")
CLOUD_DIR = os.environ.get("CLOUD_DIR", "/opt/wechat-cloud")
ACCOUNTS_FILE = os.environ.get(
    "ACCOUNTS_FILE", os.path.join(CLOUD_DIR, "accounts.json"))
DOCKER_BIN = os.environ.get("DOCKER_BIN", "docker")
WAKE_DIR = os.environ.get(
    "WAKE_DIR", os.path.dirname(ADMIN_ENV_FILE) or "/opt/wechat-wake")
VERSION_FILE = os.environ.get(
    "VERSION_FILE", os.path.join(WAKE_DIR, "VERSION"))
UPDATE_STATE_FILE = os.environ.get(
    "UPDATE_STATE_FILE", os.path.join(WAKE_DIR, "update-state.json"))
UPDATE_LOCK_FILE = os.environ.get(
    "UPDATE_LOCK_FILE", os.path.join(WAKE_DIR, "update.lock"))
REPO_SLUG = "aQiZz123/wechat-wake"
REPO_URL = "https://github.com/" + REPO_SLUG
# 国内 raw.githubusercontent.com 常不通，优先 jsdelivr，镜像与官方兜底。
# 环境变量可覆盖（逗号分隔），主要供测试注入 mock。
VERSION_URLS = [u for u in os.environ.get("UPDATE_VERSION_URLS", "").split(",")
                if u.strip()] or [
    "https://cdn.jsdelivr.net/gh/%s@main/VERSION" % REPO_SLUG,
    "https://ghproxy.net/https://raw.githubusercontent.com/%s/main/VERSION"
    % REPO_SLUG,
    "https://raw.githubusercontent.com/%s/main/VERSION" % REPO_SLUG,
]
_TARBALL = REPO_URL + "/archive/refs/heads/main.tar.gz"
TARBALL_URLS = [u for u in os.environ.get("UPDATE_TARBALL_URLS", "").split(",")
                if u.strip()] or [
    _TARBALL,
    "https://gh-proxy.com/" + _TARBALL,
    "https://ghproxy.net/" + _TARBALL,
]
UPDATE_CHECK_TTL = 6 * 3600
SESSION_TTL = 12 * 3600
COOKIE_NAME = "ww_admin"
BASE_VNC_PORT = 18788
DEFAULT_MEM_MB = 1100
MAX_ACCOUNTS = 20

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
# 名称：中英文/数字/空格/-/_，防注入与 relay.env 破坏
_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff \-]{0,23}$", re.UNICODE)

_accounts_lock = threading.Lock()


def valid_name(name):
    return isinstance(name, str) and bool(_NAME_RE.match(name.strip()))


def default_account():
    return {
        "id": "1", "name": "主账号", "container": "wechat-cloud",
        "data_dir": "config", "relay_env": "relay.env",
        "vnc_host": "127.0.0.1", "vnc_port": BASE_VNC_PORT,
        "mem_limit_mb": DEFAULT_MEM_MB,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _normalize_account(raw, fallback_id):
    a = dict(raw) if isinstance(raw, dict) else {}
    acct_id = str(a.get("id") or fallback_id)
    if not _ID_RE.match(acct_id):
        acct_id = str(fallback_id)
    name = str(a.get("name") or ("主账号" if acct_id == "1"
                                 else "账号%s" % acct_id))
    if not valid_name(name):
        name = "账号%s" % acct_id
    container = str(a.get("container") or
                    ("wechat-cloud" if acct_id == "1"
                     else "wechat-cloud-%s" % acct_id))
    if not _CONTAINER_RE.match(container):
        container = "wechat-cloud-%s" % acct_id
    data_dir = str(a.get("data_dir") or
                   ("config" if acct_id == "1"
                    else "accounts/%s/config" % acct_id))
    relay_env = str(a.get("relay_env") or
                    ("relay.env" if acct_id == "1"
                     else "accounts/%s/relay.env" % acct_id))
    # 路径防穿越：只允许相对路径且不含 ..
    for key, val in (("data_dir", data_dir), ("relay_env", relay_env)):
        if val.startswith("/") or ".." in val.split("/"):
            val = ("config" if key == "data_dir" else "relay.env") \
                if acct_id == "1" else \
                ("accounts/%s/config" % acct_id if key == "data_dir"
                 else "accounts/%s/relay.env" % acct_id)
        if key == "data_dir":
            data_dir = val
        else:
            relay_env = val
    try:
        vnc_port = int(a.get("vnc_port") or BASE_VNC_PORT)
    except (TypeError, ValueError):
        vnc_port = BASE_VNC_PORT
    try:
        mem_mb = int(a.get("mem_limit_mb") or DEFAULT_MEM_MB)
    except (TypeError, ValueError):
        mem_mb = DEFAULT_MEM_MB
    mem_mb = max(512, min(mem_mb, 8192))
    return {
        "id": acct_id, "name": name.strip(), "container": container,
        "data_dir": data_dir, "relay_env": relay_env,
        "vnc_host": str(a.get("vnc_host") or "127.0.0.1"),
        "vnc_port": vnc_port, "mem_limit_mb": mem_mb,
        "created_at": str(a.get("created_at") or
                          time.strftime("%Y-%m-%dT%H:%M:%S")),
    }


def load_accounts_data():
    """读 accounts.json；不存在则按旧单账号/ACCOUNTS_JSON 种子初始化。"""
    try:
        with open(ACCOUNTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        accounts = [_normalize_account(a, i + 1)
                    for i, a in enumerate(data.get("accounts") or [])]
        if accounts:
            next_id = data.get("next_id")
            if not isinstance(next_id, int) or next_id < 2:
                nums = [int(a["id"]) for a in accounts if a["id"].isdigit()]
                next_id = (max(nums) + 1) if nums else len(accounts) + 1
            return {"version": 1, "next_id": next_id, "accounts": accounts}
    except Exception:
        pass
    # 种子：旧版 ACCOUNTS_JSON 环境变量（id main 映射为 1，兼容旧部署）
    raw = os.environ.get("ACCOUNTS_JSON", "").strip()
    if raw:
        try:
            seed = json.loads(raw)
            if isinstance(seed, list) and seed:
                accounts = []
                for i, a in enumerate(seed):
                    if isinstance(a, dict) and a.get("id") == "main":
                        a = dict(a, id="1")
                    accounts.append(_normalize_account(a, i + 1))
                nums = [int(a["id"]) for a in accounts if a["id"].isdigit()]
                return {"version": 1,
                        "next_id": (max(nums) + 1) if nums else 2,
                        "accounts": accounts}
        except Exception:
            pass
    return {"version": 1, "next_id": 2, "accounts": [default_account()]}


def save_accounts_data(data):
    os.makedirs(os.path.dirname(ACCOUNTS_FILE) or ".", exist_ok=True)
    tmp = ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ACCOUNTS_FILE)


def load_accounts():
    with _accounts_lock:
        return load_accounts_data()["accounts"]


def reserved_ports():
    return {WAKE_PORT, PORT}


def allocate_port(accounts):
    used = {a["vnc_port"] for a in accounts} | reserved_ports()
    port = BASE_VNC_PORT
    while port in used:
        port += 1
    return port


def read_wake_token():
    try:
        with open(WAKE_ENV, encoding="utf-8") as f:
            for line in f:
                if line.startswith("WAKE_TOKEN="):
                    return line.strip().split("=", 1)[1]
    except Exception:
        pass
    return ""


def write_account_files(account):
    """建数据目录并写该账号的 relay.env（令牌/唤醒地址/账号标识）。"""
    os.makedirs(os.path.join(CLOUD_DIR, account["data_dir"]), exist_ok=True)
    os.makedirs(os.path.join(CLOUD_DIR, "cache"), exist_ok=True)
    relay_path = os.path.join(CLOUD_DIR, account["relay_env"])
    os.makedirs(os.path.dirname(relay_path) or CLOUD_DIR, exist_ok=True)
    token = read_wake_token()
    if not token and os.path.isfile(relay_path):
        # 读不到令牌时不覆盖已有 relay.env，避免把令牌清掉
        return
    content = (
        "RELAY_TOKEN=%s\n"
        "RELAY_URL=http://host.docker.internal:%d/wake\n"
        "ACCOUNT_ID=%s\n"
        "ACCOUNT_NAME='%s'\n"
        % (token, WAKE_PORT, account["id"], account["name"]))
    # 原地写（不 rename），保证已挂载进容器的文件内容同步更新，
    # watcher 每条事件重读 ACCOUNT_NAME，改名无需重启容器。
    fd = os.open(relay_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode())
    finally:
        os.close(fd)
    try:
        # 容器内 watcher 以 uid 1000 运行，root 写的 600 文件它读不到，
        # 会导致唤醒信号发不出去；属主改为 1000 后保持 600。
        os.chown(relay_path, 1000, 1000)
        os.chmod(relay_path, 0o600)
    except OSError:
        try:
            os.chmod(relay_path, 0o644)
        except OSError:
            pass


def render_compose(accounts):
    lines = [
        "# 由 wechat-wake 后台/install.sh 按 accounts.json 生成，勿手改",
        "# 一个微信账号一个容器；网页桌面只绑 127.0.0.1，绝不暴露公网",
        "services:",
    ]
    for a in accounts:
        mem = a["mem_limit_mb"]
        # 固定 hostname/MAC：容器重建（热更新）时设备标识不变，
        # 否则微信可能把新容器当新设备、登录态失效需重扫。
        # machine-id 由 entrypoint 持久化到数据目录（见 entrypoint.sh）。
        try:
            acct_num = int(a["id"])
        except (TypeError, ValueError):
            acct_num = 0
        mac = "02:57:57:00:%02x:%02x" % ((acct_num >> 8) & 0xFF,
                                         acct_num & 0xFF)
        lines += [
            "  wechat-%s:" % a["id"],
            "    build: .",
            "    image: wechat-cloud:latest",
            "    container_name: %s" % a["container"],
            "    hostname: wechat-wake-%s" % a["id"],
            "    mac_address: \"%s\"" % mac,
            "    restart: unless-stopped",
            "    stop_grace_period: 30s",
            "    mem_limit: %dm" % mem,
            "    memswap_limit: %dm" % (mem * 2),
            "    cpus: 1.5",
            "    ports:",
            '      - "127.0.0.1:%d:6080"' % a["vnc_port"],
            "    extra_hosts:",
            '      - "host.docker.internal:host-gateway"',
            "    volumes:",
            "      - ./%s:/home/wechat" % a["data_dir"],
            "      - ./cache:/opt/wechat-cache",
            "      - ./%s:/run/secrets/relay.env:ro" % a["relay_env"],
            "    environment:",
            "      TZ: Asia/Shanghai",
            '      ACCOUNT_ID: "%s"' % a["id"],
            "    networks:",
            "      default:",
            '        mac_address: "%s"' % mac,
        ]
    return "\n".join(lines) + "\n"


def sync_compose(accounts):
    os.makedirs(CLOUD_DIR, exist_ok=True)
    path = os.path.join(CLOUD_DIR, "docker-compose.yml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(render_compose(accounts))


def ensure_accounts(count):
    """确保至少有 count 个账号记录（install.sh --init-accounts 用）。
    已有账号/数据不动；新账号分配 id/容器/目录/端口。返回账号列表。"""
    count = max(1, min(int(count), MAX_ACCOUNTS))
    with _accounts_lock:
        data = load_accounts_data()
        accounts = data["accounts"]
        while len(accounts) < count:
            acct_id = str(data["next_id"])
            data["next_id"] += 1
            accounts.append(_normalize_account({
                "id": acct_id, "name": "账号%s" % acct_id,
                "vnc_port": allocate_port(accounts),
            }, acct_id))
        for a in accounts:
            write_account_files(a)
        save_accounts_data(data)
        sync_compose(accounts)
        return accounts

# ---------------- 密码与会话 ----------------

def hash_password(password, iterations=200000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt.hex(), dk.hex())


def verify_password(password, stored):
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


_password_lock = threading.Lock()


def persist_password_hash(new_hash):
    """把新哈希原子写回 admin.env（保留其它配置行，权限 600）。

    文件不存在或写失败时抛 OSError，调用方不得更新内存中的哈希，
    避免出现「重启后密码变回旧的」。
    """
    with open(ADMIN_ENV_FILE, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    out, replaced = [], False
    for line in lines:
        if line.startswith("ADMIN_PASSWORD_HASH="):
            if not replaced:
                out.append("ADMIN_PASSWORD_HASH=" + new_hash)
                replaced = True
            # 重复的旧哈希行直接丢弃，避免 systemd 读到旧值
        else:
            out.append(line)
    if not replaced:
        out.append("ADMIN_PASSWORD_HASH=" + new_hash)
    tmp = ADMIN_ENV_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, ADMIN_ENV_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_sessions = {}
_sessions_lock = threading.Lock()
_login_fails = {}
_login_lock = threading.Lock()
MAX_FAILS = 5
LOCK_SECONDS = 300


def create_session():
    token = secrets.token_urlsafe(32)
    with _sessions_lock:
        _sessions[token] = time.time() + SESSION_TTL
    return token


def valid_session(token):
    if not token:
        return False
    with _sessions_lock:
        exp = _sessions.get(token)
        if exp is None:
            return False
        if exp < time.time():
            del _sessions[token]
            return False
        return True


def drop_session(token):
    with _sessions_lock:
        _sessions.pop(token, None)


def drop_all_sessions():
    with _sessions_lock:
        _sessions.clear()


def login_locked(ip):
    with _login_lock:
        rec = _login_fails.get(ip)
        return bool(rec and rec[1] > time.time())


def login_failed(ip):
    with _login_lock:
        rec = _login_fails.get(ip, [0, 0])
        rec[0] += 1
        if rec[0] >= MAX_FAILS:
            rec[1] = time.time() + LOCK_SECONDS
            rec[0] = 0
        _login_fails[ip] = rec


def login_succeeded(ip):
    with _login_lock:
        _login_fails.pop(ip, None)


# ---------------- 工具 / Docker ----------------

def run_cmd(args, timeout=8, cwd=None):
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, str(e)


_TOKEN_RE = re.compile(r"(?i)(token|password|secret)([=:\s]+)\S+")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def redact(text):
    text = _TOKEN_RE.sub(r"\1\2***", text)
    text = _HEX_RE.sub("***", text)
    return text


_compose_cmd = None
_compose_checked = False


def compose_cmd():
    global _compose_cmd, _compose_checked
    if _compose_checked:
        return _compose_cmd
    _compose_checked = True
    rc, _ = run_cmd([DOCKER_BIN, "compose", "version"], timeout=10)
    if rc == 0:
        _compose_cmd = [DOCKER_BIN, "compose"]
    elif shutil.which("docker-compose"):
        _compose_cmd = ["docker-compose"]
    else:
        _compose_cmd = None
    return _compose_cmd


def service_name(account):
    return "wechat-%s" % account["id"]


def docker_action(account, action):
    """启停/重启/删除/创建账号容器。返回 (ok, 错误信息)。"""
    container = account["container"]
    svc = service_name(account)
    compose = compose_cmd()
    if action == "create":
        if not compose:
            return False, "未找到 Docker Compose，无法创建账号容器"
        rc, out = run_cmd(compose + ["up", "-d", "--build", svc],
                          timeout=600, cwd=CLOUD_DIR)
    elif action == "start":
        if compose:
            rc, out = run_cmd(compose + ["up", "-d", svc],
                              timeout=300, cwd=CLOUD_DIR)
        else:
            rc, out = run_cmd([DOCKER_BIN, "start", container], timeout=60)
    elif action == "stop":
        if compose:
            rc, out = run_cmd(compose + ["stop", svc],
                              timeout=120, cwd=CLOUD_DIR)
        else:
            rc, out = run_cmd([DOCKER_BIN, "stop", container], timeout=120)
    elif action == "restart":
        if compose:
            rc, out = run_cmd(compose + ["restart", svc],
                              timeout=180, cwd=CLOUD_DIR)
        else:
            rc, out = run_cmd([DOCKER_BIN, "restart", container], timeout=180)
    elif action == "remove":
        if compose:
            rc, out = run_cmd(compose + ["rm", "-sf", svc],
                              timeout=120, cwd=CLOUD_DIR)
            if rc != 0:  # 容器可能已不存在，兜底强制删
                rc, out = run_cmd([DOCKER_BIN, "rm", "-f", container],
                                  timeout=60)
                if "No such container" in out:
                    rc = 0
        else:
            rc, out = run_cmd([DOCKER_BIN, "rm", "-f", container], timeout=60)
            if "No such container" in out:
                rc = 0
    else:
        return False, "未知操作"
    if rc == 0:
        return True, ""
    return False, redact(out.strip()[-500:]) or ("docker 操作失败 rc=%d" % rc)


def wake_health():
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/health" % WAKE_PORT, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def wait_wake_health(timeout_sec=30):
    """重启后等信号服务真正监听再判定。

    systemctl restart 返回时进程可能还没开始监听，单次探活连接被拒
    就判失败会触发回滚、白白重建一遍容器（登录态跟着掉）。
    这里轮询到超时才算真无响应。
    """
    deadline = time.time() + timeout_sec
    while True:
        health = wake_health()
        if health:
            return health
        if time.time() >= deadline:
            return None
        time.sleep(1)


def wake_recent():
    """信号服务最近事件（带账号名，需令牌鉴权）。"""
    token = read_wake_token()
    if not token:
        return []
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/recent" % WAKE_PORT,
            headers={"X-Relay-Token": token})
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode()).get("events") or []
    except Exception:
        return []


def container_status(name):
    rc, out = run_cmd(
        [DOCKER_BIN, "inspect", "--format",
         "{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}", name],
        timeout=5)
    if rc != 0:
        return {"status": "不存在/未启动", "started_at": "", "restarts": None}
    parts = out.strip().split("|")
    return {
        "status": parts[0] if parts else "unknown",
        "started_at": parts[1] if len(parts) > 1 else "",
        "restarts": int(parts[2]) if len(parts) > 2 and parts[2].isdigit()
        else None,
    }


def containers_memory():
    """{容器名: 内存MB}，一次 docker stats 拿全部。"""
    rc, out = run_cmd(
        [DOCKER_BIN, "stats", "--no-stream", "--format",
         "{{.Name}}|{{.MemUsage}}"], timeout=10)
    result = {}
    if rc != 0:
        return result
    for line in out.splitlines():
        name, _, usage = line.partition("|")
        m = re.match(r"\s*([\d.]+)\s*([KMGT]i?B)", usage)
        if not m:
            continue
        val = float(m.group(1))
        unit = m.group(2)
        factor = {"B": 1 / 1048576, "KB": 1 / 1024, "KiB": 1 / 1024,
                  "MB": 1, "MiB": 1, "GB": 1024, "GiB": 1024,
                  "TB": 1048576, "TiB": 1048576}.get(unit, 1)
        result[name.strip()] = round(val * factor)
    return result


def memory_info():
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.strip().split()[0]) // 1024
    except Exception:
        pass
    return {
        "total_mb": info.get("MemTotal"),
        "available_mb": info.get("MemAvailable"),
        "swap_total_mb": info.get("SwapTotal"),
        "swap_free_mb": info.get("SwapFree"),
    }


def watcher_state(container, limit=10):
    """(登录态推测, 最近事件脱敏列表)。基线会话行>0 推测已登录。"""
    rc, out = run_cmd(
        [DOCKER_BIN, "exec", container, "tail", "-n", "200",
         "/home/wechat/watcher.log"], timeout=6)
    if rc != 0:
        return "未知", []
    login = "未知"
    events = []
    for line in out.splitlines():
        m = re.search(r"基线.*识别到\s*(\d+)\s*条会话行", line)
        if m:
            login = "已登录(推测)" if int(m.group(1)) > 0 else "未登录/待扫码"
            events.append(redact(line.strip()))
        elif "检测到变化" in line:
            login = "已登录(推测)"
            events.append("检测到新消息，已发送唤醒信号（内容已隐藏）")
        elif "[relay]" in line:
            events.append(redact(line.strip()))
    return login, events[-limit:]


def fetch_logs(source, account, lines):
    lines = max(10, min(lines, 500))
    if source == "wake":
        rc, out = run_cmd(
            ["journalctl", "-u", "wechat-wake", "--no-pager",
             "-n", str(lines)], timeout=8)
    elif source == "admin":
        rc, out = run_cmd(
            ["journalctl", "-u", "wechat-wake-admin", "--no-pager",
             "-n", str(lines)], timeout=8)
    elif source == "container":
        rc, out = run_cmd(
            [DOCKER_BIN, "logs", "--tail", str(lines), account["container"]],
            timeout=8)
    else:
        rc, out = run_cmd(
            [DOCKER_BIN, "exec", account["container"], "tail", "-n",
             str(lines), "/home/wechat/watcher.log"], timeout=8)
    if rc != 0 and not out.strip():
        out = "（日志读取失败，服务可能未运行）"
    if source == "watcher":
        cleaned = []
        for line in out.splitlines():
            if "检测到变化" in line:
                line = "检测到变化: [内容已隐藏]"
            cleaned.append(line)
        out = "\n".join(cleaned)
    return redact(out)

# ---------------- 版本与热更新 ----------------

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse_version(text):
    m = _VERSION_RE.match(str(text or "").strip())
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def current_version():
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            v = f.read().strip()
        if parse_version(v):
            return v.lstrip("v")
    except Exception:
        pass
    return ""  # 老部署无 VERSION 文件


_update_cache = {"checked_at": 0, "latest": "", "error": ""}
_update_cache_lock = threading.Lock()


def fetch_latest_version():
    """依次试各镜像拉 VERSION，短超时；全部失败返回 ('', 错误)。"""
    last_err = ""
    for url in VERSION_URLS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "wechat-wake-admin"})
            with urllib.request.urlopen(req, timeout=6) as r:
                text = r.read(256).decode("utf-8", "ignore").strip()
            if parse_version(text):
                return text.lstrip("v"), ""
            last_err = "远程版本格式异常"
        except Exception as e:
            last_err = str(e)[:120]
    return "", last_err or "检查失败"


def check_update(force=False):
    """带 6 小时缓存的更新检查；网络失败静默返回 error 字段不抛异常。"""
    now = time.time()
    with _update_cache_lock:
        if not force and now - _update_cache["checked_at"] < UPDATE_CHECK_TTL \
                and _update_cache["checked_at"]:
            latest, error = _update_cache["latest"], _update_cache["error"]
            checked_at = _update_cache["checked_at"]
        else:
            latest = error = None
    if latest is None:
        latest, error = fetch_latest_version()
        checked_at = now
        with _update_cache_lock:
            _update_cache.update(checked_at=now, latest=latest, error=error)
    cur = current_version()
    cur_t, lat_t = parse_version(cur), parse_version(latest)
    has_update = bool(lat_t and (cur_t is None or lat_t > cur_t))
    return {
        "current": cur or "未知/旧版",
        "latest": latest,
        "has_update": has_update,
        "error": error if not latest else "",
        "checked_at": int(checked_at),
        "repo_url": REPO_URL,
        "releases_url": REPO_URL + "/releases",
        "module_note": "手机模块/平板 App 不热更新：有新版时到 Releases "
                       "下载通用模块 zip 覆盖刷入、平板 APK 覆盖安装。",
    }


def read_update_state():
    try:
        with open(UPDATE_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {"status": "idle", "step": "", "log": [], "error": ""}


def write_update_state(state):
    try:
        os.makedirs(os.path.dirname(UPDATE_STATE_FILE) or ".", exist_ok=True)
        tmp = UPDATE_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, UPDATE_STATE_FILE)
    except Exception:
        pass


def update_running():
    state = read_update_state()
    if state.get("status") != "running":
        return False
    # 状态长时间不更新视为进程已死，避免永久锁死
    return time.time() - float(state.get("updated_at") or 0) < 1800


# 热更新只覆盖程序文件，绝不动微信数据/令牌/密码/accounts.json
_CLOUD_PROGRAM_FILES = [
    "Dockerfile", "entrypoint.sh", "watcher.py", "atspi_common.py",
    "atspi_live.py", "probe.py",
]


def _arch():
    return "arm64" if platform.machine() in ("aarch64", "arm64") else "amd64"


class Updater:
    """后台热更新执行器（独立进程跑，admin 重启不影响它）。

    流程：下载代码包 -> 备份程序文件与旧镜像 -> 覆盖 -> 重建容器 ->
    重启信号服务 -> 写 VERSION -> 重启后台。任一步失败自动回滚。
    测试注入点：UPDATE_TARBALL_URLS=file://...、UPDATE_SKIP_DOCKER=1、
    UPDATE_SKIP_SYSTEMCTL=1、WAKE_DIR/CLOUD_DIR 指向临时目录。
    """

    def __init__(self):
        self.state = {"status": "running", "step": "准备",
                      "log": [], "error": "",
                      "started_at": int(time.time()),
                      "updated_at": time.time()}
        self.backup_dir = ""
        self.image_backup = ""
        self.admin_changed = False

    def log(self, step, msg=""):
        self.state["step"] = step
        self.state["updated_at"] = time.time()
        line = time.strftime("%H:%M:%S") + " " + step + \
            (("：" + msg) if msg else "")
        self.state["log"] = (self.state["log"] + [line])[-60:]
        write_update_state(self.state)

    def fail(self, msg):
        self.state["status"] = "failed"
        self.state["error"] = msg
        self.state["updated_at"] = time.time()
        write_update_state(self.state)

    def done(self, version):
        self.state["status"] = "done"
        self.state["step"] = "更新完成"
        self.state["version"] = version
        self.state["updated_at"] = time.time()
        self.state["log"] = (self.state["log"] +
                             ["更新完成，版本 " + version])[-60:]
        write_update_state(self.state)

    def download(self, dest):
        last_err = ""
        for url in TARBALL_URLS:
            self.log("下载最新代码包", url.split("/")[2] if "://" in url
                     else url)
            try:
                if url.startswith("file://"):
                    shutil.copyfile(url[len("file://"):], dest)
                else:
                    req = urllib.request.Request(
                        url, headers={"User-Agent": "wechat-wake-admin"})
                    with urllib.request.urlopen(req, timeout=120) as r, \
                            open(dest, "wb") as f:
                        shutil.copyfileobj(r, f)
                if os.path.getsize(dest) > 1024:
                    return
                last_err = "下载包过小"
            except Exception as e:
                last_err = str(e)[:160]
        raise RuntimeError("代码包下载失败：" + last_err)

    def extract(self, tarball, dest):
        with tarfile.open(tarball, "r:gz") as tf:
            for member in tf.getmembers():
                name = member.name
                if name.startswith("/") or ".." in name.split("/"):
                    raise RuntimeError("代码包含不安全路径，已中止")
            tf.extractall(dest)
        for root, _dirs, files in os.walk(dest):
            if os.path.isfile(os.path.join(root, "admin", "admin.py")) \
                    and os.path.isfile(os.path.join(root, "VERSION")):
                return root
        raise RuntimeError("代码包结构异常（缺 admin/admin.py 或 VERSION）")

    def program_files(self):
        """[(源相对路径, 目标绝对路径)]，源相对代码包根。"""
        pairs = [
            ("admin/admin.py", os.path.join(WAKE_DIR, "admin.py")),
            ("bin/wake-server-linux-" + _arch(),
             os.path.join(WAKE_DIR, "wake-server")),
            ("VERSION", VERSION_FILE),
        ]
        for name in _CLOUD_PROGRAM_FILES:
            pairs.append(("wechat-cloud/" + name,
                          os.path.join(CLOUD_DIR, name)))
        return pairs

    def backup(self):
        ts = time.strftime("%Y%m%d%H%M%S")
        self.backup_dir = os.path.join(WAKE_DIR, "backup-" + ts)
        for _rel, target in self.program_files():
            if os.path.isfile(target):
                dst = os.path.join(self.backup_dir,
                                   os.path.relpath(target, "/"))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(target, dst)
        if os.environ.get("UPDATE_SKIP_DOCKER") != "1":
            tag = "wechat-cloud:backup-" + ts
            rc, _out = run_cmd([DOCKER_BIN, "tag", "wechat-cloud:latest",
                                tag], timeout=30)
            if rc == 0:
                self.image_backup = tag

    def rollback(self):
        self.log("回滚", "恢复备份程序文件")
        try:
            for _rel, target in self.program_files():
                src = os.path.join(self.backup_dir,
                                   os.path.relpath(target, "/"))
                if os.path.isfile(src):
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.copy2(src, target)
            if self.image_backup:
                run_cmd([DOCKER_BIN, "tag", self.image_backup,
                         "wechat-cloud:latest"], timeout=30)
            if os.environ.get("UPDATE_SKIP_DOCKER") != "1":
                compose = compose_cmd()
                if compose:
                    run_cmd(compose + ["up", "-d"], timeout=600,
                            cwd=CLOUD_DIR)
            self.restart_services()
        except Exception as e:
            self.log("回滚异常", str(e)[:160])

    def restart_services(self, admin=True):
        if os.environ.get("UPDATE_SKIP_SYSTEMCTL") == "1":
            return
        run_cmd(["systemctl", "restart", "wechat-wake"], timeout=60)
        if admin:
            run_cmd(["systemctl", "restart", "wechat-wake-admin"],
                    timeout=60)

    def run(self):
        lock_fd = None
        try:
            os.makedirs(WAKE_DIR, exist_ok=True)
            lock_fd = os.open(UPDATE_LOCK_FILE,
                              os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.fail("已有更新正在进行")
                return 1
            write_update_state(self.state)
            with tempfile.TemporaryDirectory(prefix="ww-update-") as tmp:
                tarball = os.path.join(tmp, "repo.tar.gz")
                self.download(tarball)
                self.log("解压校验代码包")
                src_root = self.extract(tarball, os.path.join(tmp, "src"))
                with open(os.path.join(src_root, "VERSION"),
                          encoding="utf-8") as f:
                    new_version = f.read().strip().lstrip("v")
                if not parse_version(new_version):
                    raise RuntimeError("代码包 VERSION 格式异常")
                pairs = self.program_files()
                for rel, _target in pairs:
                    if not os.path.isfile(os.path.join(src_root, rel)):
                        raise RuntimeError("代码包缺文件：" + rel)
                # 新 admin.py 先做语法校验，坏包不覆盖
                rc, out = run_cmd(
                    [sys.executable, "-m", "py_compile",
                     os.path.join(src_root, "admin", "admin.py")],
                    timeout=30)
                if rc != 0:
                    raise RuntimeError("新版后台语法校验失败：" +
                                       out.strip()[-200:])
                self.log("备份当前程序文件")
                self.backup()
                try:
                    self.log("覆盖程序文件", "目标版本 " + new_version)
                    for rel, target in pairs:
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        tmp_target = target + ".update-tmp"
                        shutil.copy2(os.path.join(src_root, rel), tmp_target)
                        if target.endswith(("wake-server", "entrypoint.sh",
                                            "admin.py")):
                            os.chmod(tmp_target, 0o755)
                        os.replace(tmp_target, target)
                    self.admin_changed = True
                    if os.environ.get("UPDATE_SKIP_DOCKER") != "1":
                        self.log("重建微信容器镜像并重启账号容器",
                                 "期间唤醒暂停；设备标识已固定，"
                                 "一般无需重新扫码")
                        # 用新版 admin 重新生成 compose（固定
                        # hostname/MAC 等），再重建容器；旧版 updater
                        # 跑的是旧代码，这一步从下一次更新起生效，
                        # 本次靠后台重启时 ensure_accounts 同步。
                        try:
                            sync_compose(load_accounts())
                        except Exception as e:
                            self.log("同步 compose 失败（沿用旧文件）",
                                     str(e)[:120])
                        compose = compose_cmd()
                        if not compose:
                            raise RuntimeError("未找到 Docker Compose")
                        rc, out = run_cmd(
                            compose + ["up", "-d", "--build"],
                            timeout=1200, cwd=CLOUD_DIR)
                        if rc != 0:
                            raise RuntimeError("容器重建失败：" +
                                               redact(out.strip()[-400:]))
                    self.log("重启信号服务与后台")
                    self.restart_services(admin=False)
                    if os.environ.get("UPDATE_SKIP_SYSTEMCTL") != "1":
                        health = wait_wake_health()
                        if not health:
                            raise RuntimeError(
                                "信号服务重启后 30 秒仍无响应")
                except Exception:
                    self.rollback()
                    raise
                self.done(new_version)
                # 后台最后重启（本进程独立于后台，不受影响）
                self.restart_services(admin=True)
                return 0
        except Exception as e:
            self.fail(redact(str(e))[:500])
            return 1
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass


def start_update():
    """以独立进程启动热更新（systemd-run 优先，nohup 兜底）。"""
    if update_running():
        return False, "已有更新正在进行，请等它完成"
    admin_path = os.path.abspath(__file__)
    cmd = [sys.executable, admin_path, "--run-update"]
    if shutil.which("systemd-run") and \
            os.environ.get("UPDATE_SKIP_SYSTEMCTL") != "1":
        unit = "wechat-wake-update-" + time.strftime("%H%M%S")
        rc, out = run_cmd(
            ["systemd-run", "--unit=" + unit, "--collect",
             "--property=EnvironmentFile=" + ADMIN_ENV_FILE] + cmd,
            timeout=15)
        if rc == 0:
            return True, ""
        sys.stderr.write("systemd-run 启动更新失败，改用 nohup: %s\n" % out)
    try:
        log_path = os.path.join(WAKE_DIR, "update.log")
        with open(log_path, "ab") as logf:
            subprocess.Popen(cmd, stdout=logf, stderr=logf,
                             stdin=subprocess.DEVNULL,
                             start_new_session=True,
                             env=dict(os.environ))
        return True, ""
    except Exception as e:
        return False, "更新进程启动失败：" + str(e)[:160]


# ---------------- 页面 ----------------

PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信唤醒后台</title>
<style>
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
margin:0;background:#f4f6f8;color:#1c2733}
.wrap{max-width:960px;margin:0 auto;padding:20px}
.card{background:#fff;border-radius:12px;padding:18px;margin:14px 0;
box-shadow:0 1px 4px rgba(0,0,0,.08)}
h1{font-size:20px} h2{font-size:16px;margin:0 0 10px}
button{background:#07c160;color:#fff;border:0;border-radius:8px;
padding:8px 14px;font-size:14px;cursor:pointer}
button.ghost{background:#eef1f4;color:#1c2733}
button.danger{background:#fdecea;color:#c0392b}
button:disabled{opacity:.5}
input[type=password],input[type=text]{padding:10px;border:1px solid #ccd4dc;
border-radius:8px;width:100%;box-sizing:border-box;font-size:15px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.stat{background:#f7f9fb;border-radius:10px;padding:12px}
.stat b{font-size:20px;display:block}
.muted{color:#6b7a89;font-size:13px}
pre{background:#0f1720;color:#cfe3d4;padding:12px;border-radius:10px;
overflow:auto;max-height:380px;font-size:12px;white-space:pre-wrap}
iframe{width:100%;height:620px;border:1px solid #dde3e9;border-radius:10px;background:#000}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.err{color:#c0392b}
.acct{border:1px solid #e3e9ef;border-radius:10px;padding:12px;margin:10px 0}
.acct.cur{border-color:#07c160}
.acct .row{justify-content:space-between}
.tag{background:#eef7f1;color:#07a050;border-radius:6px;padding:2px 8px;font-size:12px}
.tag.off{background:#f2f2f2;color:#888}
</style></head><body><div class="wrap">
<div id="login" style="display:none;max-width:380px;margin:12vh auto">
 <div class="card"><h1>微信唤醒后台</h1>
 <p class="muted">请输入管理员密码（安装脚本结束时打印的那个）</p>
 <input id="pw" type="password" placeholder="管理员密码" autocomplete="current-password">
 <p class="err" id="loginErr"></p>
 <button id="loginBtn" style="width:100%">登录</button></div>
</div>
<div id="app" style="display:none">
 <div class="row" style="justify-content:space-between">
  <h1>微信唤醒后台</h1>
  <div class="row"><button class="ghost" onclick="refresh()">刷新状态</button>
  <button class="ghost" onclick="logout()">退出登录</button></div>
 </div>
 <div class="card"><h2>状态汇总</h2><div class="grid" id="stats"></div>
  <p class="muted" id="events"></p></div>
 <div class="card"><h2>微信账号（多账号）</h2>
  <p class="muted">一个账号一个容器，任一账号来消息都唤醒同一台手机。
  每账号约占 0.4–0.6GB 内存。添加账号后在下方扫码页切换到该账号扫码。</p>
  <div id="acctList"></div>
  <div class="row" style="margin-top:10px">
   <button onclick="addAccount()">＋ 添加账号</button>
  </div></div>
 <div class="card"><h2>微信扫码登录</h2>
  <div class="row" id="acctRow"></div>
  <p class="muted">当前账号：<b id="curName">-</b>。下面是该账号的网页桌面，
  自动连接。用对应微信号扫二维码登录；已登录则显示会话列表。
  画面没出来就点「重新加载画面」。</p>
  <iframe id="vnc" title="微信网页桌面"></iframe>
  <div class="row" style="margin-top:10px">
   <button class="ghost" onclick="loadVnc()">重新加载画面</button>
  </div></div>
 <div class="card"><h2>手机模块</h2>
  <p class="muted">预填好本服务器地址和令牌的 Magisk 模块，下载到手机刷入后重启。
  多账号不用换模块。</p>
  <a href="/download/module"><button>下载 wechat-wake-magisk.zip</button></a></div>
 <div class="card"><h2>通用模块填写信息</h2>
  <p class="muted">刷通用版模块后，在 KernelSU 模块设置页（Magisk 打开
  http://127.0.0.1:18790）填下面两项，保存自动重连：</p>
  <p>服务器地址：<code id="setupUrl">加载中…</code></p>
  <p>令牌：<code id="setupToken">加载中…</code></p></div>
 <div class="card" id="updateCard"><h2>版本与更新</h2>
  <p id="updateBanner" style="display:none;background:#fff7e6;border:1px solid #f0c36d;
   border-radius:10px;padding:12px"></p>
  <p class="muted">当前版本：<b id="curVersion">加载中…</b> ·
   最新版本：<b id="latestVersion">-</b>
   <span id="updateChecked"></span></p>
  <p class="muted">热更新会下载最新代码、备份后覆盖程序文件、重建微信容器
   并重启服务，微信数据/令牌/密码保留；容器设备标识已固定，<b>一般不用重新扫码</b>（首次升级到带此修复的版本可能需重扫一次）。
   手机模块/平板 App 不热更新，有新版到 Releases 下载覆盖安装。</p>
  <div class="row">
   <button class="ghost" onclick="checkUpdate(true)">检查更新</button>
   <button id="updateBtn" onclick="startUpdate()">立即更新</button>
   <a id="releasesLink" href="#" target="_blank" rel="noopener">
    <button class="ghost" type="button">更新说明 / Releases</button></a>
  </div>
  <pre id="updateLog" style="display:none;margin-top:12px"></pre></div>
 <div class="card"><h2>修改后台密码</h2>
  <p class="muted">改完所有设备都要用新密码重新登录。忘记当前密码时，
  在服务器上重跑一键命令并带 RESET_ADMIN_PASSWORD=1 重置。</p>
  <div style="display:grid;gap:10px;max-width:420px">
   <input id="curPw" type="password" placeholder="当前密码"
    autocomplete="current-password">
   <input id="newPw" type="password" placeholder="新密码（至少 10 位）"
    autocomplete="new-password">
   <input id="newPw2" type="password" placeholder="再输入一次新密码"
    autocomplete="new-password">
   <p class="err" id="pwErr"></p>
   <button onclick="changePassword()">修改密码</button>
  </div></div>
 <div class="card"><h2>日志（当前账号）</h2>
  <div class="row">
   <button class="ghost" onclick="loadLogs('watcher')">watcher</button>
   <button class="ghost" onclick="loadLogs('wake')">信号服务</button>
   <button class="ghost" onclick="loadLogs('container')">微信容器</button>
  </div><pre id="logs">点上面按钮查看（令牌与消息正文已脱敏）</pre></div>
</div></div>
<script>
let accounts=[], curAcct=null;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,
 c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path,opts){const r=await fetch(path,opts);
 if(r.status===401){showLogin();throw new Error('unauthorized')} return r}
function showLogin(){document.getElementById('login').style.display='block';
 document.getElementById('app').style.display='none'}
function showApp(){document.getElementById('login').style.display='none';
 document.getElementById('app').style.display='block'}
async function login(){const pw=document.getElementById('pw').value;
 const r=await fetch('/api/login',{method:'POST',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw})});
 if(r.ok){showApp();init()}else{const d=await r.json().catch(()=>({}));
  document.getElementById('loginErr').textContent=d.error||'登录失败'}}
document.getElementById('loginBtn').onclick=login;
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
async function logout(){await fetch('/api/logout',{method:'POST'});showLogin()}
async function changePassword(){
 const err=document.getElementById('pwErr');err.textContent='';
 const cur=document.getElementById('curPw').value;
 const nw=document.getElementById('newPw').value;
 const nw2=document.getElementById('newPw2').value;
 if(nw.length<10){err.textContent='新密码至少 10 位';return}
 if(nw!==nw2){err.textContent='两次输入的新密码不一致';return}
 const r=await fetch('/api/change-password',{method:'POST',
  headers:{'Content-Type':'application/json'},
  body:JSON.stringify({current_password:cur,new_password:nw})});
 const d=await r.json().catch(()=>({}));
 if(r.ok){alert('密码已修改，请用新密码重新登录');showLogin()}
 else err.textContent=d.error||'修改失败'}
async function refresh(){try{const r=await api('/api/status');const d=await r.json();
 accounts=d.accounts||[];
 if(!accounts.find(x=>x.id===curAcct))curAcct=accounts.length?accounts[0].id:null;
 const mem=d.memory||{}, sum=d.summary||{};
 const stats=[
  ['手机连接数', d.wake? d.wake.clients : '信号服务无响应'],
  ['微信账号', (sum.accounts_running||0)+' 运行 / '+(sum.accounts_total||0)+' 总数'],
  ['容器总内存', sum.containers_mem_mb!=null? sum.containers_mem_mb+' MB':'-'],
  ['可用内存', mem.available_mb!=null? mem.available_mb+' MB / '+mem.total_mb+' MB':'-']];
 document.getElementById('stats').innerHTML=stats.map(s=>
  `<div class="stat"><span class="muted">${esc(s[0])}</span><b>${esc(s[1])}</b></div>`).join('');
 const ev=d.recent_events||[];
 document.getElementById('events').textContent=ev.length?
  '最近唤醒：'+ev.slice(-5).map(e=>
   '['+(e.account_name||e.account_id||'未知账号')+'] '+(e.time||'')).join('；')
  :'最近唤醒：暂无';
 document.getElementById('acctList').innerHTML=accounts.map(a=>{
  const running=a.container_status.status==='running';
  return `<div class="acct ${a.id===curAcct?'cur':''}">
   <div class="row"><b>${esc(a.name)}</b>
    <span class="tag ${running?'':'off'}">${esc(a.container_status.status)}</span></div>
   <p class="muted">登录态：${esc(a.login_state||'未知')} ·
    内存：${a.mem_mb!=null?a.mem_mb+' MB':'-'} / 限额 ${a.mem_limit_mb} MB ·
    容器：${esc(a.container)} · 桌面端口：${a.vnc_port} ·
    重启次数：${a.container_status.restarts!=null?a.container_status.restarts:'-'}</p>
   <div class="row">
    <button class="ghost" onclick="switchAcct('${a.id}')">扫码/查看</button>
    ${running
      ?`<button class="ghost" onclick="acctAction('${a.id}','stop')">停止</button>`
      :`<button class="ghost" onclick="acctAction('${a.id}','start')">启动</button>`}
    <button class="ghost" onclick="acctAction('${a.id}','restart')">重启</button>
    <button class="ghost" onclick="renameAcct('${a.id}')">改名</button>
    <button class="danger" onclick="deleteAcct('${a.id}')">删除</button>
   </div></div>`}).join('')||'<p class="muted">暂无账号</p>';
 const cur=accounts.find(x=>x.id===curAcct);
 document.getElementById('curName').textContent=cur?cur.name:'-';
 document.getElementById('acctRow').innerHTML=accounts.map(x=>
  `<button class="${x.id===curAcct?'':'ghost'}" onclick="switchAcct('${x.id}')">${esc(x.name)}</button>`).join('');
 }catch(e){}}
function switchAcct(id){curAcct=id;refresh();loadVnc()}
function loadVnc(){if(!curAcct)return;
 document.getElementById('vnc').src=
  `/vnc/${curAcct}/vnc.html?autoconnect=true&resize=scale&path=vnc/${curAcct}/websockify`}
async function acctAction(id,action){
 const a=accounts.find(x=>x.id===id);
 const label={start:'启动',stop:'停止',restart:'重启'}[action];
 if(action!=='start'&&!confirm(label+'账号「'+(a?a.name:id)+'」的微信容器？期间该账号收不到唤醒。'))return;
 const r=await api(`/api/accounts/${id}/${action}`,{method:'POST',
  headers:{'Content-Type':'application/json'},body:'{}'});
 const d=await r.json().catch(()=>({}));
 alert(d.ok?label+'完成，等约 30 秒再看状态':label+'失败：'+(d.error||r.status));
 setTimeout(refresh,3000)}
async function addAccount(){
 const name=prompt('新账号名称（留空自动命名，如：小号）','');
 if(name===null)return;
 const r=await api('/api/accounts',{method:'POST',
  headers:{'Content-Type':'application/json'},
  body:JSON.stringify({name:name.trim()})});
 const d=await r.json().catch(()=>({}));
 if(d.ok){curAcct=d.account.id;await refresh();loadVnc();
  alert('账号「'+d.account.name+'」已创建并启动，首次要下载微信，等 1-2 分钟后在下方扫码页用该微信号扫码。')}
 else alert('添加失败：'+(d.error||r.status))}
async function renameAcct(id){
 const a=accounts.find(x=>x.id===id);
 const name=prompt('账号新名称',a?a.name:'');
 if(!name||!name.trim())return;
 const r=await api(`/api/accounts/${id}/rename`,{method:'POST',
  headers:{'Content-Type':'application/json'},
  body:JSON.stringify({name:name.trim()})});
 const d=await r.json().catch(()=>({}));
 if(!d.ok)alert('改名失败：'+(d.error||r.status));
 refresh()}
async function deleteAcct(id){
 const a=accounts.find(x=>x.id===id); if(!a)return;
 const delData=confirm('删除账号「'+a.name+'」的容器。\\n\\n点「确定」= 同时删除该账号微信数据（聊天记录/登录态，不可恢复）；\\n点「取消」= 只删容器、保留数据。');
 const confirmName=prompt('二次确认：输入账号名称「'+a.name+'」确认删除');
 if(confirmName!==a.name){alert('名称不一致，已取消');return}
 const r=await api(`/api/accounts/${id}/delete`,{method:'POST',
  headers:{'Content-Type':'application/json'},
  body:JSON.stringify({delete_data:delData,confirm:confirmName})});
 const d=await r.json().catch(()=>({}));
 alert(d.ok?'已删除账号「'+a.name+'」':'删除失败：'+(d.error||r.status));
 if(curAcct===id)curAcct=null;
 refresh()}
async function loadLogs(src){const r=await api(`/api/logs?source=${src}&account=${curAcct}&lines=150`);
 document.getElementById('logs').textContent=await r.text()}
async function loadSetup(){try{const r=await api('/api/setup-info');const d=await r.json();
 document.getElementById('setupUrl').textContent=d.server_url||'（未知）';
 document.getElementById('setupToken').textContent=d.token||'（读取失败，服务器上 cat /opt/wechat-wake/wake.env）';
 }catch(e){}}
let updatePoll=null;
async function checkUpdate(force){
 try{const r=await api('/api/update/check'+(force?'?force=1':''),{});
  const d=await r.json();
  document.getElementById('curVersion').textContent=d.current||'-';
  document.getElementById('latestVersion').textContent=
   d.latest||(d.error?'检查失败':'-');
  document.getElementById('updateChecked').textContent=d.checked_at?
   '（上次检查 '+new Date(d.checked_at*1000).toLocaleString()+'）':'';
  document.getElementById('releasesLink').href=d.releases_url||'#';
  const banner=document.getElementById('updateBanner');
  if(d.has_update){banner.style.display='block';
   banner.innerHTML='🔔 有新版本 <b>'+esc(d.latest)+'</b>（当前 '+
    esc(d.current)+'），点「立即更新」热更新，或先看更新说明。';
   document.getElementById('updateBtn').textContent='立即更新到 '+d.latest;
  }else{banner.style.display='none';
   document.getElementById('updateBtn').textContent='立即更新（重新部署最新版）'}
 }catch(e){}}
async function pollUpdate(){
 try{const r=await api('/api/update/status',{});const d=await r.json();
  const log=document.getElementById('updateLog');
  const lines=(d.log||[]).join('\\n');
  if(lines||d.status==='running'){log.style.display='block';
   log.textContent=lines+(d.error?'\\n错误：'+d.error:'')}
  document.getElementById('updateBtn').disabled=(d.status==='running');
  if(d.status==='running'){
   if(!updatePoll)updatePoll=setInterval(pollUpdate,3000);
  }else{
   if(updatePoll){clearInterval(updatePoll);updatePoll=null}
   if(d.status==='done'){checkUpdate(true);refresh();
    alert('更新完成（版本 '+(d.version||'')+'）。如微信掉登录，请在上方扫码页重新扫码。')}
   if(d.status==='failed')alert('更新失败，已自动回滚：'+(d.error||'未知错误'));
  }
 }catch(e){/* 后台重启中，继续轮询等它回来 */
  if(!updatePoll)updatePoll=setInterval(pollUpdate,3000)}}
async function startUpdate(){
 if(!confirm('开始热更新？\\n\\n会重建微信容器并重启服务，期间唤醒暂停；'+
  '容器设备标识已固定，一般不用重新扫码（首次升级到带此修复的版本可能需重扫一次）。失败会自动回滚。'))return;
 const r=await api('/api/update/start',{method:'POST',
  headers:{'Content-Type':'application/json'},body:'{}'});
 const d=await r.json().catch(()=>({}));
 if(!d.ok){alert('无法开始更新：'+(d.error||r.status));return}
 document.getElementById('updateLog').style.display='block';
 document.getElementById('updateLog').textContent='更新已启动，正在执行…';
 pollUpdate()}
async function init(){await refresh();loadVnc();loadSetup();checkUpdate(false);pollUpdate()}
(async()=>{const r=await fetch('/api/status');
 if(r.ok){showApp();init()}else showLogin()})();
</script></body></html>"""


# ---------------- HTTP 处理 ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "wechat-wake-admin"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_address[0], fmt % args))

    def send_json(self, code, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, code, html):
        body = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def session_token(self):
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith(COOKIE_NAME + "="):
                return part[len(COOKIE_NAME) + 1:]
        return ""

    def authed(self):
        return valid_session(self.session_token())

    def require_auth(self):
        if self.authed():
            return True
        self.send_json(401, {"error": "未登录"})
        return False

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode())
        except Exception:
            return {}

    def account_by_id(self, acct_id, accounts=None):
        for a in (accounts if accounts is not None else load_accounts()):
            if a.get("id") == acct_id:
                return a
        return None

    # ---- 路由 ----
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self.send_html(200, PAGE)
        elif path == "/api/status":
            if self.require_auth():
                self.handle_status()
        elif path == "/api/accounts":
            if self.require_auth():
                self.handle_status(accounts_only=True)
        elif path == "/api/logs":
            if self.require_auth():
                self.handle_logs(parse_qs(parsed.query))
        elif path == "/api/setup-info":
            if self.require_auth():
                self.handle_setup_info()
        elif path == "/api/update/check":
            if self.require_auth():
                force = (parse_qs(parsed.query).get("force") or ["0"])[0] == "1"
                self.send_json(200, check_update(force=force))
        elif path == "/api/update/status":
            if self.require_auth():
                state = read_update_state()
                state["current"] = current_version() or "未知/旧版"
                self.send_json(200, state)
        elif path == "/download/module":
            if self.require_auth():
                self.handle_download()
        elif path.startswith("/vnc/"):
            if self.require_auth():
                self.handle_vnc_proxy(parsed)
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/login":
            self.handle_login()
        elif path == "/api/logout":
            drop_session(self.session_token())
            self.send_json(200, {"ok": True}, {
                "Set-Cookie": "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                              % COOKIE_NAME})
        elif path == "/api/change-password":
            if self.require_auth():
                self.handle_change_password()
        elif path == "/api/update/start":
            if self.require_auth():
                self.read_json()  # 不接受任何用户参数，防注入
                ok, err = start_update()
                self.send_json(200 if ok else 409,
                               {"ok": ok, "error": err})
        elif path == "/api/accounts":
            if self.require_auth():
                self.handle_add_account()
        elif path == "/api/restart":  # 旧版兼容
            if self.require_auth():
                data = self.read_json()
                self.handle_account_action(str(data.get("account", "")),
                                           "restart")
        elif path.startswith("/api/accounts/"):
            if self.require_auth():
                rest = path[len("/api/accounts/"):]
                acct_id, _, action = rest.partition("/")
                acct_id = unquote(acct_id)
                if action == "rename":
                    self.handle_rename(acct_id)
                elif action in ("start", "stop", "restart"):
                    self.read_json()
                    self.handle_account_action(acct_id, action)
                elif action == "delete":
                    self.handle_delete(acct_id)
                else:
                    self.send_json(404, {"error": "not found"})
        elif path.startswith("/vnc/"):
            if self.require_auth():
                self.handle_vnc_proxy(parsed)
        else:
            self.send_json(404, {"error": "not found"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/accounts/"):
            if self.require_auth():
                acct_id = unquote(parsed.path[len("/api/accounts/"):])
                self.handle_delete(acct_id)
        else:
            self.send_json(404, {"error": "not found"})

    # ---- 接口实现 ----
    def handle_login(self):
        ip = self.client_address[0]
        if login_locked(ip):
            self.send_json(429, {"error": "失败次数过多，请 5 分钟后再试"})
            return
        data = self.read_json()
        password = str(data.get("password", ""))
        if password and verify_password(password, PASSWORD_HASH):
            login_succeeded(ip)
            token = create_session()
            self.send_json(200, {"ok": True}, {
                "Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                              % (COOKIE_NAME, token, SESSION_TTL)})
        else:
            login_failed(ip)
            time.sleep(0.5)
            self.send_json(401, {"error": "密码错误"})

    def handle_change_password(self):
        global PASSWORD_HASH
        ip = self.client_address[0]
        if login_locked(ip):
            self.send_json(429, {"error": "失败次数过多，请 5 分钟后再试"})
            return
        data = self.read_json()
        current = str(data.get("current_password", ""))
        new = str(data.get("new_password", ""))
        if not current or not verify_password(current, PASSWORD_HASH):
            login_failed(ip)
            time.sleep(0.5)
            self.send_json(401, {"error": "当前密码错误"})
            return
        if len(new) < 10 or len(new) > 128:
            self.send_json(400, {"error": "新密码需为 10–128 位"})
            return
        if new == current:
            self.send_json(400, {"error": "新密码不能与当前密码相同"})
            return
        new_hash = hash_password(new)
        with _password_lock:
            try:
                persist_password_hash(new_hash)
            except OSError:
                self.send_json(500, {
                    "error": "密码未能保存到服务器（admin.env 不可写），"
                             "密码未修改"})
                return
            PASSWORD_HASH = new_hash
        login_succeeded(ip)
        drop_all_sessions()
        self.send_json(200, {"ok": True}, {
            "Set-Cookie": "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                          % COOKIE_NAME})

    def account_view(self, a, mem_map):
        status = container_status(a["container"])
        if status["status"] == "running":
            login_state, events = watcher_state(a["container"])
        else:
            login_state, events = "未知(容器未运行)", []
        return {
            "id": a["id"], "name": a["name"], "container": a["container"],
            "data_dir": a["data_dir"], "vnc_port": a["vnc_port"],
            "mem_limit_mb": a["mem_limit_mb"],
            "mem_mb": mem_map.get(a["container"]),
            "login_state": login_state,
            "container_status": status,
            "recent_events": events,
        }

    def handle_status(self, accounts_only=False):
        accounts = load_accounts()
        mem_map = containers_memory()
        views = [self.account_view(a, mem_map) for a in accounts]
        if accounts_only:
            self.send_json(200, {"accounts": views})
            return
        running = sum(1 for v in views
                      if v["container_status"]["status"] == "running")
        total_mem = sum(v["mem_mb"] or 0 for v in views)
        # 最近事件：优先信号服务记录（带账号名），兜底各账号 watcher 事件
        recent = wake_recent()
        if not recent:
            for v in views:
                for ev in v["recent_events"][-2:]:
                    recent.append({"account_id": v["id"],
                                   "account_name": v["name"],
                                   "time": "", "text": ev})
        self.send_json(200, {
            "wake": wake_health(),
            "memory": memory_info(),
            "summary": {
                "accounts_total": len(views),
                "accounts_running": running,
                "containers_mem_mb": total_mem,
            },
            "recent_events": recent[-10:],
            "accounts": views,
        })

    def handle_add_account(self):
        data = self.read_json()
        name = str(data.get("name") or "").strip()
        if name and not valid_name(name):
            self.send_json(400, {"error": "账号名称不合法（1-24 字，中英文/数字/空格/-/_）"})
            return
        with _accounts_lock:
            store = load_accounts_data()
            accounts = store["accounts"]
            if len(accounts) >= MAX_ACCOUNTS:
                self.send_json(400, {"error": "账号数已达上限 %d" % MAX_ACCOUNTS})
                return
            acct_id = str(store["next_id"])
            store["next_id"] += 1
            account = _normalize_account({
                "id": acct_id,
                "name": name or "账号%s" % acct_id,
                "vnc_port": allocate_port(accounts),
            }, acct_id)
            accounts.append(account)
            write_account_files(account)
            save_accounts_data(store)
            sync_compose(accounts)
        ok, err = docker_action(account, "create")
        if not ok:
            # 保留账号记录，用户可在后台点「启动」重试
            self.send_json(500, {
                "ok": False, "account": account,
                "error": "账号已创建但容器启动失败：%s" % err})
            return
        self.send_json(200, {"ok": True, "account": account})

    def handle_rename(self, acct_id):
        data = self.read_json()
        name = str(data.get("name") or "").strip()
        if not valid_name(name):
            self.send_json(400, {"error": "账号名称不合法（1-24 字，中英文/数字/空格/-/_）"})
            return
        with _accounts_lock:
            store = load_accounts_data()
            account = self.account_by_id(acct_id, store["accounts"])
            if account is None:
                self.send_json(404, {"error": "账号不存在"})
                return
            account["name"] = name
            save_accounts_data(store)
            write_account_files(account)  # watcher 重读 relay.env 即时生效
        self.send_json(200, {"ok": True, "account": account})

    def handle_account_action(self, acct_id, action):
        account = self.account_by_id(acct_id)
        if account is None:
            # 旧版兼容：无 id 时操作第一个账号
            accounts = load_accounts()
            account = accounts[0] if accounts else None
            if account is None:
                self.send_json(404, {"error": "账号不存在"})
                return
        # 启停前同步 compose/relay，保证配置与 accounts.json 一致
        with _accounts_lock:
            store = load_accounts_data()
            sync_compose(store["accounts"])
            write_account_files(account)
        ok, err = docker_action(account, action)
        if ok:
            self.send_json(200, {"ok": True, "account": account})
        else:
            self.send_json(500, {"ok": False, "error": err})

    def handle_delete(self, acct_id):
        data = self.read_json()
        with _accounts_lock:
            store = load_accounts_data()
            accounts = store["accounts"]
            account = self.account_by_id(acct_id, accounts)
            if account is None:
                self.send_json(404, {"error": "账号不存在"})
                return
            if len(accounts) <= 1:
                self.send_json(400, {"error": "不能删除最后一个账号（如需卸载见 README）"})
                return
            confirm = str(data.get("confirm") or "")
            if confirm not in (account["name"], account["id"]):
                self.send_json(400, {"error": "二次确认不一致，已取消删除"})
                return
            delete_data = bool(data.get("delete_data"))
            store["accounts"] = [a for a in accounts
                                 if a["id"] != account["id"]]
            save_accounts_data(store)
            sync_compose(store["accounts"])
        ok, err = docker_action(account, "remove")
        data_deleted = False
        if delete_data:
            target = os.path.realpath(
                os.path.join(CLOUD_DIR, account["data_dir"]))
            cloud_real = os.path.realpath(CLOUD_DIR)
            # 防穿越：只删 CLOUD_DIR 内部的账号数据目录
            if target != cloud_real and \
                    target.startswith(cloud_real + os.sep):
                shutil.rmtree(target, ignore_errors=True)
                data_deleted = not os.path.exists(target)
            # 账号专属 relay.env 一并清理（账号1的 relay.env 保留兼容）
            relay = os.path.join(CLOUD_DIR, account["relay_env"])
            if account["relay_env"] != "relay.env" and os.path.isfile(relay):
                try:
                    os.remove(relay)
                except OSError:
                    pass
        if not ok:
            self.send_json(500, {
                "ok": False, "data_deleted": data_deleted,
                "error": "账号记录已删除，但容器删除失败：%s" % err})
            return
        self.send_json(200, {"ok": True, "data_deleted": data_deleted})

    def handle_logs(self, query):
        source = (query.get("source") or ["watcher"])[0]
        acct = self.account_by_id((query.get("account") or [""])[0])
        if acct is None:
            accounts = load_accounts()
            acct = accounts[0] if accounts else default_account()
        try:
            lines = int((query.get("lines") or ["150"])[0])
        except ValueError:
            lines = 150
        text = fetch_logs(source, acct, lines)
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_setup_info(self):
        host = self.headers.get("Host", "").split(":")[0]
        self.send_json(200, {
            "server_url": "http://%s:%d" % (host, WAKE_PORT) if host else "",
            "token": read_wake_token(),
        })

    def handle_download(self):
        if not os.path.isfile(MODULE_ZIP):
            self.send_json(404, {"error": "模块 zip 不存在，请重跑 install.sh 生成"})
            return
        size = os.path.getsize(MODULE_ZIP)
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         'attachment; filename="wechat-wake-magisk.zip"')
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(MODULE_ZIP, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    # ---- noVNC 反向代理（按账号 HTTP + WebSocket） ----
    def handle_vnc_proxy(self, parsed):
        rest = parsed.path[len("/vnc/"):]
        acct_id, _, sub = rest.partition("/")
        acct = self.account_by_id(unquote(acct_id))
        if acct is None:
            self.send_json(404, {"error": "账号不存在"})
            return
        target_path = "/" + sub
        if parsed.query:
            target_path += "?" + parsed.query
        host = acct.get("vnc_host", "127.0.0.1")
        port = int(acct.get("vnc_port", BASE_VNC_PORT))
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.proxy_websocket(host, port, target_path)
        else:
            self.proxy_http(host, port, target_path)

    def proxy_http(self, host, port, target_path):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        headers = {}
        for k, v in self.headers.items():
            if k.lower() in ("host", "cookie", "connection",
                             "content-length", "authorization"):
                continue
            headers[k] = v
        try:
            conn = http.client.HTTPConnection(host, port, timeout=15)
            conn.request(self.command, target_path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception:
            self.send_html(502, "<meta charset=utf-8><body style='font-family:"
                                "sans-serif;padding:20px'>该账号微信网页桌面未就绪："
                                "容器可能未启动或还在下载微信。"
                                "在账号列表点「启动」，等 1-2 分钟刷新。</body>")
            return
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("connection", "transfer-encoding",
                             "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def proxy_websocket(self, host, port, target_path):
        try:
            backend = socket.create_connection((host, port), timeout=10)
        except Exception:
            self.send_json(502, {"error": "该账号微信网页桌面未就绪（WebSocket 连接失败）"})
            return
        lines = ["%s %s HTTP/1.1" % (self.command, target_path),
                 "Host: %s:%d" % (host, port)]
        for k, v in self.headers.items():
            if k.lower() in ("host", "cookie", "authorization"):
                continue
            lines.append("%s: %s" % (k, v))
        backend.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.close_connection = True
        client = self.connection
        client.settimeout(None)
        backend.settimeout(None)
        sockets = [client, backend]
        try:
            while True:
                readable, _, _ = select.select(sockets, [], [], 120)
                if not readable:
                    break
                for s in readable:
                    data = s.recv(65536)
                    if not data:
                        return
                    (backend if s is client else client).sendall(data)
        except Exception:
            pass
        finally:
            try:
                backend.close()
            except Exception:
                pass


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--hash-password":
        print(hash_password(sys.argv[2]))
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--run-update":
        # 热更新执行器：由后台以独立进程启动，后台重启不影响它
        sys.exit(Updater().run())
    if len(sys.argv) >= 3 and sys.argv[1] == "--init-accounts":
        # install.sh 用：确保 N 个账号记录+目录+relay.env+compose
        try:
            count = int(sys.argv[2])
        except ValueError:
            sys.exit("--init-accounts 需要整数账号数")
        accounts = ensure_accounts(count)
        for a in accounts:
            print("account id=%s name=%s container=%s vnc_port=%d data_dir=%s"
                  % (a["id"], a["name"], a["container"], a["vnc_port"],
                     a["data_dir"]))
        return
    if not PASSWORD_HASH:
        sys.exit("ADMIN_PASSWORD_HASH 未设置，拒绝启动（后台不能裸奔）。"
                 "用 install.sh 部署，或先运行 --hash-password 生成哈希。")
    # 启动时同步一次 compose/relay（兼容旧部署自动生成 accounts.json）
    try:
        ensure_accounts(1)
    except Exception as e:
        sys.stderr.write("账号初始化同步失败（不影响后台启动）: %s\n" % e)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print("wechat-wake-admin listening http://%s:%d" % (BIND, PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
