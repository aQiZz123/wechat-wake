# 微信唤醒（WeChat Wake）

手机微信不在后台、被系统杀掉、甚至关掉自启动时，也能收到**微信原生通知**——不保活微信（不耗电）、不走任何第三方推送服务。

## 原理

Linux 版微信在容器里不发桌面通知，常规"拦截通知转发"走不通。本项目换一条路：

```
┌──────────────────────── 云服务器 ────────────────────────┐
│  Linux 微信容器 (wechat-cloud)                            │
│    官方 Linux 微信 + AT-SPI 无障碍接口                     │
│    watcher 每 2 秒读会话列表，检测新消息 ──┐               │
│                                            ▼               │
│  wake-server 信号服务 (:18787) ◄── POST /wake             │
└──────────────────────┬────────────────────────────────────┘
                       │ SSE 长连接（令牌鉴权）
┌──────────────────────▼────────────────────────────────────┐
│  手机：Magisk root 守护进程 (wake-client)                  │
│    收到信号 → 静默拉起微信 → 微信同步消息 → 弹原生通知      │
└────────────────────────────────────────────────────────────┘
```

- **不保活微信**：平时微信该杀杀、该冻结冻结，有消息才唤醒，几乎不额外耗电（守护进程只有一条长连接+心跳）。
- **原生通知**：头像、发送者、正文、点开直达聊天，和正常微信通知一模一样。
- **不影响手机/平板**：云上是 Linux 微信登录，与手机、平板登录互不挤占。

> ⚠️ **重要限制（与 PC 微信互踢）**：云上 Linux 微信属于微信的「电脑端」设备类，
> 与 Windows/Mac PC 微信**同一账号只能一个在线**。你登录 PC 微信时，云上该账号
> 会被踢掉线、唤醒失效（手机会收到掉线提醒）；PC 退出登录后需到 Web 后台
> 重新扫码恢复。手机和平板是其他设备类，不受影响。常开 PC 微信的用户请慎用，
> 或改用平板通知监听方案。
- **不经第三方**：信号直连自己的服务器，没有 WxPusher/ntfy 等中间服务。
- **掉线提醒**：云端微信掉登录（被挤下线/需重新扫码）时，手机会弹一条本地通知提醒去后台重新扫码，恢复登录也会通知，不会静默失效。
- **置顶再多也不漏**：虚拟屏幕默认 1280x1600（会话列表可见约 22 行）；watcher 监测左侧导航聊天图标的未读角标（角标数字在无障碍树里读不到，改数角标区域红色像素）：角标出现或数字变化（红色像素只要变化（≥2，避开±1渲染噪声））立即抓取差分，不等轮询；发送人被置顶挤出可见区时双击导航图标定位到未读会话再读（角标像素变小但仍在也双击：数字形状不同，新消息时红色像素也可能变小；角标消失（像素变 0）说明已在手机读过，不双击不推送，且消失后 10 秒内已读同步带来的会话差分只更新基线不推送（`BADGE_READ_SUPPRESS_SEC` 可调，0 关闭；角标重新出现立即解除））（`BADGE_WATCH=0` 关闭监测，`BADGE_DOUBLE_CLICK=0` 只监测不双击；注意双击可能打开该会话并同步已读）。默认不定时滚动会话列表；想恢复旧的逐屏滚动兜底设 `SCROLL_INTERVAL_SEC=30`。免打扰会话不计入角标时，靠可见区差分检出；来电响铃时角标/会话列表不变，靠监测微信弹出的来电小窗（约 313x110）即时发来电信号静默唤醒对应微信（不强行拉页面，`CALL_MODE=activity` 可改拉页面）（`CALL_WINDOW_WATCH=0` 关闭）；置顶/取消置顶的预览标记不会误报。
- **不碰协议**：不解密数据库、不 Hook、不改微信客户端，只读无障碍界面文字。

已实测：小米手机（已 root）关掉微信自启动、划掉后台后，真实消息可在数秒内唤醒微信弹原生通知；1.7GB 内存的上海云服务器上稳定运行（微信容器约 0.4–0.5GB）。

## 快速开始（一键安装）

准备：

- 一台 Linux 云服务器：Debian/Ubuntu 或 CentOS/OpenCloudOS/RHEL 系，x86_64 或 arm64，建议 ≥2GB 内存、2 核（1.7GB+swap 也可）
- 手机已解锁 BL、root 并安装 KernelSU（推荐，有模块设置页）或 Magisk
- 云服务器安全组能放行信号端口（默认 18787）；Web 后台端口（默认 18789）按需放行

在服务器上执行一条命令：

```bash
curl -fsSL https://raw.githubusercontent.com/aQiZz123/wechat-wake/main/install.sh | sudo bash
```

国内服务器拉不到 raw.githubusercontent.com 时，用镜像（内容相同）：

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/aQiZz123/wechat-wake@main/install.sh | sudo bash
```

脚本会自动：检测/安装 Docker → 生成随机令牌 → 部署信号服务（systemd）→ 部署微信容器（限内存 1100MB）→ 部署 **Web 后台**（systemd，默认 18789，随机管理员密码）→ 放行信号端口本机防火墙 → 探测公网 IP 并生成预填地址+令牌的手机模块 zip（`/root/wechat-wake-magisk.zip`）→ 打印后台地址、管理员密码和后续步骤。

也可以克隆仓库手动跑：

```bash
git clone https://github.com/aQiZz123/wechat-wake.git
cd wechat-wake
sudo bash install.sh
```

可选环境变量：`WECHAT_ACCOUNTS=2`（微信账号数，多账号见下）、`SERVER_IP=1.2.3.4`（手动指定公网 IP）、`WAKE_PORT=18787`（信号端口）、`ADMIN_PORT=18789`（Web 后台端口）、`RESET_ADMIN_PASSWORD=1`（重置后台密码）、`REPO_URL=https://github.com/aQiZz123/wechat-wake`（自举下载地址）、`BUILD_FROM_SOURCE=1`（用本机 Go 编译信号服务而非预编译二进制）。

脚本幂等：重跑不会覆盖已有令牌、后台密码和微信数据。

## 安装后两步（Web 后台，不用 SSH 隧道）

### 1. 打开 Web 后台扫码登录

安装结束时会打印后台地址和管理员密码（只显示一次，请记好；忘记了用
`RESET_ADMIN_PASSWORD=1 sudo bash install.sh` 重置）。先在云控制台
**安全组放行 TCP 18789**，然后浏览器打开：

```
http://1.2.3.4:18789     # 换成你的服务器 IP
```

<!-- 截图占位：后台首页/扫码页截图放这里 docs/admin.png -->

登录后后台里可以：

- **扫码登录云上微信**：页面内嵌微信网页桌面，自动连接缩放，手机微信扫码即可（首次启动容器要下载微信，等 1-2 分钟；画面没出来点「重新加载画面」）；
- **多账号管理**：添加/改名/启动/停止/重启/删除微信账号，扫码页按账号切换；
- **看状态**：手机连接数、账号运行数、容器总内存、服务器内存、最近唤醒事件（标注账号名，不显示消息正文）；
- **下载预填模块**、看「通用模块填写信息」（服务器地址+令牌）；
- **看日志**（watcher/信号服务/容器，令牌与正文已脱敏）。

> ⚠️ 后台安全：后台有随机密码登录（失败限速），所有接口和扫码画面都需登录态；
> 但它是**明文 HTTP** 且能看到微信画面。强烈建议配合反向代理 HTTPS 访问，
> 或只在内网/VPN 里打开；不用时在安全组关闭 18789。脚本不会自动放行后台端口。
> 不想暴露后台端口也可以用旧方式：SSH 隧道
> `ssh -L 18788:127.0.0.1:18788 root@1.2.3.4` 后打开
> `http://127.0.0.1:18788/vnc.html?autoconnect=true&resize=scale` 扫码。

### 2. 手机刷模块并设置服务器地址

模块有两种，任选其一：

**A. 通用版（推荐，一次刷入长期用）**：下载 Release 里的
`wechat-wake-magisk-generic.zip`（或自己跑
`bash scripts/build-generic-module.sh` 生成），在 KernelSU/Magisk 里刷入、重启手机，然后填服务器地址：

- **KernelSU**：打开管理器 → 本模块 → 设置页，填服务器地址（如
  `http://1.2.3.4:18787`）和令牌（在服务器 Web 后台「通用模块填写信息」里看），
  点保存——守护进程自动热加载重连，**不用重启手机**。设置页还能看连接状态、测试唤醒。
- **Magisk**：手机浏览器打开 `http://127.0.0.1:18790`（守护进程本机配置页，
  只绑本机），填同样的地址和令牌保存；或点模块的「执行」按钮看当前配置。

配置保存在 `/data/adb/wechat-wake/config.env`，更新模块不会被覆盖；
以后换服务器只改设置页，不用重新打包刷模块。未配置时守护进程会等待配置、不崩溃。

**B. 预填版（便利）**：服务器 Web 后台一键下载 `wechat-wake-magisk.zip`
（或 `scp root@1.2.3.4:/root/wechat-wake-magisk.zip .`），刷入重启即可，
地址令牌已预填，无需设置。换服务器需重新下载预填版，或改用通用版在设置页改。

### 验证

后台首页「手机连接数」应为 1（或服务器上
`curl http://127.0.0.1:18787/health`）。划掉手机微信后台，
用另一个微信号发消息，几秒内应弹出微信原生通知。

**别忘了**：云服务器控制台「安全组」放行 TCP 18787，否则手机连不上。

## 多微信账号

一个人多个微信号、同一台手机收通知时用：一账号一个容器，几个账号的
watcher 都向同一信号服务发唤醒，**手机模块不用改、不用多刷**，任一账号
来消息都唤醒手机微信弹原生通知。后台最近事件会标注是哪个账号。

两种加账号方式：

```bash
# 方式一：安装时一次装 N 个
curl -fsSL https://raw.githubusercontent.com/aQiZz123/wechat-wake/main/install.sh | WECHAT_ACCOUNTS=2 sudo -E bash
# 已装单账号升级多账号：重跑 install.sh 并带 WECHAT_ACCOUNTS=2 即可，
# 账号1 保留原容器 wechat-cloud 与 config/ 数据，不丢登录；只增不减。
```

方式二：装完后在 Web 后台「微信账号」点**添加账号**，自动分配容器
（`wechat-cloud-<id>`）、数据目录（`accounts/<id>/config/`）和网页桌面
本机端口（18788 起递增，跳过信号/后台端口），创建并启动后切换到该账号
扫码页，用对应微信号扫码。后台还能改名、启动/停止/重启、删除账号
（二次确认；可选同时删除该账号数据，删数据不可恢复；最后一个账号不能删）。

注意：

- **内存**：每账号约 0.4–0.6GB（容器限额 1100MB/账号）。2 个账号建议
  服务器 ≥2.5GB 或加 swap，3 个以上按每账号 +0.6GB 估。账号共享已下载的
  微信缓存（`cache/`），不重复占磁盘。
- **每账号分别扫码**：每个账号用对应微信号在后台切换扫码登录一次。
- **别挤掉登录**：同一微信号在其他电脑端（PC 微信等）登录**必然**挤掉云上
  该账号会话（同属电脑端，只能一个在线）；手机/平板登录不影响。掉登录后在
  后台切到该账号重新扫码，掉登录期间消息不会补唤醒。
- 账号列表在 `/opt/wechat-cloud/accounts.json`，`docker-compose.yml` 由
  后台/install.sh 按它生成，勿手改；增删账号请走后台。
- 这是「一个人多号」模型；多人共用一台服务器、每人独立令牌隔离不在
  本项目范围（信号会广播给所有已连接手机）。

## 平板版（与 PC 共存）

> 容器版与平板版可同时开，默认**不等待、不去重、不冷却**：谁先报谁
> 唤醒，信号来就广播（微信已活着时重复唤醒只是检查进程，几乎不耗电）。
> 想要旧行为可用环境变量恢复：信号服务 `TABLET_HOLD_SEC=8`（平板扣住
> 等容器优先，来电扣一半）、`DEDUP_SEC=15`（同类信号去重窗口），
> 手机模块配置 `COOLDOWN=20`（唤醒冷却秒数）。掉线/恢复提醒仍按账号
> 60 秒去重防刷屏。

常开 PC 微信的用户，云容器会被 PC 踢掉线。替代方案：**平板监听版**
（`tablet/`）——一台常插电的安卓平板登录微信 **Pad 版**（独立设备类，
与 PC、手机互不互踢），装上本项目平板 App 监听微信通知，
有新消息/来电就给同一个 wake-server 发唤醒信号。
手机 KSU/Magisk 模块完全通用、不用改；服务器甚至可以只跑信号服务、
停掉微信容器省内存。一台平板监听一个账号，小号需第二台平板或继续用容器。

安装与保活设置见 [tablet/README.md](tablet/README.md)。

## 更新到新版本

**后台热更新（推荐）**：Web 后台「版本与更新」卡片会显示当前版本，
自动检查 GitHub 最新版（6 小时缓存，也可手动检查），有新版会醒目提示。
点「立即更新」后后台自动下载最新代码、备份程序文件、覆盖、重建微信
容器并重启服务，页面实时显示进度；失败自动回滚。微信数据、令牌、
后台密码、账号列表都保留；容器 hostname/MAC/machine-id 已固定，重建容器不换设备标识，一般不用重新扫码（首次升级到带此修复的版本时设备标识会切换一次，可能需要重扫一次，之后热更新不再掉登录）。
手机模块/平板 App 不热更新，有新版到 Releases 下载覆盖安装。

也可以服务器端重跑一键命令（幂等：令牌、管理员密码、微信登录数据和
已添加账号都保留，只更新程序；更新期间微信容器短暂重启）：

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/aQiZz123/wechat-wake@main/install.sh | sudo bash
```

手机模块下载新版 zip 覆盖刷入、重启手机，服务器地址/令牌配置保留
不用重填。掉线提醒需要服务器与手机模块都更新到 v2.2.0 以上；
只更新一端时普通消息唤醒不受影响，只是没有掉线通知。

掉线判定：曾登录的账号会话列表持续为空达 180 秒判定掉线并提醒
一次（容器重启等短暂闪断不会误报；首次部署未扫码不会误报），
恢复登录后提醒一次。阈值可在微信容器环境变量
`LOGIN_ALERT_AFTER_SEC` 调整（0 = 关闭）。

掉线通知由模块内嵌的「微信唤醒通知助手」小应用弹出（v2.2.5 起：
系统 `cmd notification` 的 shell 通道在小米等系统上被压制不显示）。
助手随模块自动安装（无桌面图标、不联网、无后台常驻），通知权限由
模块自动授予，无需手动给 KSU 或助手开权限；卸载模块时助手一并卸载。

## 手动部署（不用 install.sh）

1. **信号服务**：把 `bin/wake-server-linux-amd64`（或 arm64）放到服务器，设置环境变量 `WAKE_TOKEN=<随机令牌>`、`WAKE_PORT=18787` 后运行；建议用 systemd 托管（`install.sh` 里有现成 unit 写法）。
2. **微信容器**：进入 `wechat-cloud/`，写 `relay.env`（`RELAY_TOKEN=<同上令牌>`、`RELAY_URL=http://host.docker.internal:18787/wake`），执行 `docker compose up -d --build`。
3. **Web 后台**（可选）：`admin/admin.py` 零依赖 Python 标准库。先
   `python3 admin/admin.py --hash-password '你的密码'` 生成哈希，设置环境变量
   `ADMIN_PASSWORD_HASH=<哈希>`、`ADMIN_PORT=18789` 后运行，建议 systemd 托管。
4. **手机模块**：通用版跑 `bash scripts/build-generic-module.sh` 生成 zip，
   刷入后在 KernelSU 模块设置页（或 Magisk 打开 `http://127.0.0.1:18790`）填地址令牌；
   预填版把 `magisk/` 打包成 zip，其中 `config.env` 由 `config.env.template`
   改名并填 `SERVER_URL=http://<服务器IP>:18787`、`TOKEN=<同上令牌>`。

## 预编译二进制与自行编译

`bin/` 下是预编译二进制，方便一键安装免装 Go：

| 文件 | 用途 |
|---|---|
| `wake-server-linux-amd64` / `-arm64` | 服务器信号服务 |
| `wake-client-android-arm64` | 手机守护进程（Magisk 模块内） |

它们由 `server/`、`phone/` 源码编译（Go，零第三方依赖）。不信任预编译二进制可自行编译替换：

```bash
# 信号服务
cd server && CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o wake-server .
# 手机守护进程（Android arm64）
cd phone && CGO_ENABLED=0 GOOS=android GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o wake-client .
```

## 项目结构

```
install.sh          一键安装脚本（支持 curl 自举下载）
admin/              Web 后台（Python 标准库零依赖，扫码/状态/下载模块）
server/             wake-server 信号服务源码（Go）
phone/              手机守护进程源码（Go，配置热加载+本机配置页）
magisk/             手机模块模板（KernelSU/Magisk 通用，含 webroot 设置页）
scripts/            打包通用模块等脚本
wechat-cloud/       Linux 微信容器（Dockerfile/entrypoint/AT-SPI watcher）
tablet/             平板监听 App（原生 Java，与 PC 共存，见 tablet/README.md）
bin/                预编译二进制
```

服务器部署位置：`/opt/wechat-wake/`（信号服务+后台+令牌/密码哈希）、`/opt/wechat-cloud/`（微信容器，`accounts.json` 账号列表，`config/` 为账号1数据、`accounts/<id>/config/` 为其他账号数据，勿删）。手机配置：`/data/adb/wechat-wake/config.env`。

## 常见问题

- **手机连不上（clients=0）**：安全组没放行 18787；或服务器在国内、用了未备案域名访问非标准端口被拦截——模块里用**服务器 IP 直连**，别用域名。
- **后台扫码画面一直加载**：首次构建/下载微信未完成，等 1-2 分钟点「重新加载画面」；看后台容器日志确认微信已启动。SSH 隧道方式下浏览器代理插件可能拦截 127.0.0.1，关掉或换浏览器，隧道窗口保持开着。
- **改后台密码**：登录后台后在「修改后台密码」卡片里改（需当前密码，新密码至少 10 位，改完重新登录）。
- **后台打不开/忘记密码**：安全组是否放行 18789；`systemctl status wechat-wake-admin`；忘记密码用 `RESET_ADMIN_PASSWORD=1 sudo bash install.sh` 重置。
- **换服务器/换令牌后手机连不上**：KernelSU 设置页（或 `http://127.0.0.1:18790`）改新地址令牌保存即可，自动重连不用重启。
- **收到消息但不唤醒**：先看 `curl http://127.0.0.1:18787/health` 的 clients；再看 watcher 日志 `docker exec wechat-cloud tail -f /home/wechat/watcher.log` 是否检测到变化；手机端日志 `/data/local/tmp/wechat-wake.log`。
- **微信被冰箱深度冻结**：唤醒可能无效，普通划后台/关自启动没问题。
- **内存不够**：加 swap（`fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile`），容器已限内存保护宿主机。
- **云上微信掉登录**：打开 Web 后台切到该账号重新扫码；掉登录期间的消息不会补唤醒。多账号时确认扫的是对应微信号。
- **多账号内存不够/容器被杀**：每账号约 0.4–0.6GB，加 swap 或在后台停止不用的账号；看后台容器总内存与可用内存。
- **换令牌**：改 `/opt/wechat-wake/wake.env` 后重跑 install.sh（自动同步各账号 relay.env）并重启容器，手机端在设置页改新令牌保存。

## 风险与免责声明

- **微信为腾讯专有软件**，本项目不分发、不修改微信客户端；容器首次启动时从腾讯官方 CDN 下载官方 Linux 版微信，由使用者自行使用。
- 本项目**仅供个人自用**学习研究，请勿用于批量账号、营销、骚扰等用途；使用后果自负。
- 微信登录在云服务器 IP 上可能触发**异地登录验证或账号限制**，机房 IP、境外 IP 风险更高；国内云相对稳，但**不保证账号安全**，重要账号请谨慎。
- 聊天记录会同步到云服务器的微信容器中，服务器安全由使用者负责；微信网页桌面只绑本机端口，Web 后台反代它供扫码——后台务必用强随机密码（脚本自动生成），建议反代 HTTPS 或仅内网/VPN 访问，不用时关闭安全组 18789。
- 信号服务默认 **明文 HTTP**，令牌在网络上可见（信号不含消息内容）。建议自行加 TLS 反向代理或 VPN/隧道，并修改模块 `SERVER_URL`。
- 微信版本更新可能改变无障碍树结构导致监听失效；本项目不承诺长期兼容。
- 本软件按 MIT 协议以"现状"提供，不附带任何担保。

## 卸载

```bash
systemctl disable --now wechat-wake wechat-wake-admin
cd /opt/wechat-cloud && docker compose down
rm -rf /opt/wechat-wake /opt/wechat-cloud /etc/systemd/system/wechat-wake.service /etc/systemd/system/wechat-wake-admin.service
```

手机端在 KernelSU/Magisk 里移除模块并重启；配置目录 `/data/adb/wechat-wake/` 默认保留，彻底清除请手动删除。

## License

[MIT](LICENSE)
