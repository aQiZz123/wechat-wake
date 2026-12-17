// wake-client: 手机端守护进程（Magisk 模块内，root 运行）。
// 与服务器 wake-server 保持 SSE 长连接，收到 wake 事件后唤醒微信；
// 收到 login_expired/login_restored (云端微信掉线/恢复) 时弹本地通知提醒
// 去后台重新扫码，不唤醒微信。
//
// 配置（热加载，改完自动重连，无需重启手机）：
//
//	优先 /data/adb/wechat-wake/config.env（模块目录外，更新模块不覆盖）
//	其次 模块目录 config.env（install.sh 预填版放这里）
//
// 设置方式：
//  1. 手机浏览器打开 http://127.0.0.1:18790 填服务器地址+令牌保存
//  2. 直接编辑 /data/adb/wechat-wake/config.env
//  3. Magisk App 里点本模块的「执行」按钮看当前配置与指引 (action.sh)
package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"html"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const defaultPrimaryConfig = "/data/adb/wechat-wake/config.env"

var (
	mu           sync.Mutex
	cfg          = map[string]string{}
	primaryPath  string // /data/adb/wechat-wake/config.env（可写、持久）
	fallbackPath string // 模块目录 config.env（预填版）
	activePath   string
	connected    bool
	lastEvent    string
	cancelConn   context.CancelFunc
)

func parseConfigFile(path string) (map[string]string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if ok {
			out[strings.TrimSpace(k)] = strings.Trim(strings.TrimSpace(v), `"`)
		}
	}
	return out, nil
}

// loadConfig 按优先级加载：primary 存在用 primary，否则 fallback。
// 返回是否配置可用（SERVER_URL/TOKEN 已填且非占位符）。
func loadConfig() bool {
	chosen := ""
	parsed := map[string]string{}
	if p, err := parseConfigFile(primaryPath); err == nil {
		parsed, chosen = p, primaryPath
	} else if fallbackPath != "" {
		if p, err := parseConfigFile(fallbackPath); err == nil {
			parsed, chosen = p, fallbackPath
		}
	}
	if v := parsed["SERVER_URL"]; v != "" {
		parsed["SERVER_URL"] = normalizeServerURL(v)
	}
	// 环境变量可覆盖（便于测试）
	for _, k := range []string{"SERVER_URL", "TOKEN", "WAKE_MODE", "WAKE_CMD", "NOTIFY_CMD", "COOLDOWN", "LOG_FILE", "WAKE_USERS", "ACCOUNT_USERS", "CALL_MODE"} {
		if v := os.Getenv(k); v != "" {
			parsed[k] = v
		}
	}
	mu.Lock()
	cfg = parsed
	activePath = chosen
	mu.Unlock()
	return configured()
}

// normalizeServerURL：端口固定 18787，用户只填 IP/域名即可。
// 接受 "1.2.3.4"、"example.com"、"http://1.2.3.4"（自动补 :18787）；
// 已带端口或 https（反代）保持原样。
func normalizeServerURL(u string) string {
	u = strings.TrimRight(strings.TrimSpace(u), "/")
	if u == "" || strings.Contains(u, "__") {
		return u
	}
	if !strings.Contains(u, "://") {
		u = "http://" + u
	}
	parsed, err := url.Parse(u)
	if err != nil || parsed.Host == "" {
		return u
	}
	if parsed.Scheme == "http" && parsed.Port() == "" {
		parsed.Host = parsed.Hostname() + ":18787"
		if strings.Contains(parsed.Hostname(), ":") { // IPv6
			parsed.Host = "[" + parsed.Hostname() + "]:18787"
		}
	}
	return strings.TrimRight(parsed.String(), "/")
}

func getCfg(k string) string {
	mu.Lock()
	defer mu.Unlock()
	return cfg[k]
}

func configured() bool {
	u, t := getCfg("SERVER_URL"), getCfg("TOKEN")
	if u == "" || t == "" {
		return false
	}
	if strings.Contains(u, "__") || strings.Contains(t, "__") {
		return false // 占位符 = 通用模块未配置
	}
	parsed, err := url.Parse(u)
	return err == nil && (parsed.Scheme == "http" || parsed.Scheme == "https") && parsed.Host != ""
}

func fileStamp(path string) string {
	st, err := os.Stat(path)
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%d-%d", st.ModTime().UnixNano(), st.Size())
}

// watchConfig 轮询配置文件 mtime，变更后热加载并断开旧连接重连。
func watchConfig() {
	stamps := map[string]string{
		primaryPath:  fileStamp(primaryPath),
		fallbackPath: fileStamp(fallbackPath),
	}
	for {
		time.Sleep(2 * time.Second)
		changed := false
		for _, p := range []string{primaryPath, fallbackPath} {
			if p == "" {
				continue
			}
			if s := fileStamp(p); s != stamps[p] {
				stamps[p] = s
				changed = true
			}
		}
		if !changed {
			continue
		}
		oldURL, oldToken := getCfg("SERVER_URL"), getCfg("TOKEN")
		ok := loadConfig()
		logf("config reloaded from %s (configured=%v)", activePath, ok)
		if getCfg("SERVER_URL") != oldURL || getCfg("TOKEN") != oldToken {
			mu.Lock()
			cancel := cancelConn
			mu.Unlock()
			if cancel != nil {
				cancel() // 断开旧长连接，主循环立即用新配置重连
			}
		}
	}
}

func logf(format string, args ...interface{}) {
	line := fmt.Sprintf("[%s] %s\n", time.Now().Format("2006-01-02 15:04:05"),
		fmt.Sprintf(format, args...))
	fmt.Print(line)
	lf := getCfg("LOG_FILE")
	if lf == "" {
		lf = os.Getenv("LOG_FILE")
	}
	if lf != "" {
		if f, err := os.OpenFile(lf, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644); err == nil {
			if st, err := f.Stat(); err == nil && st.Size() > 262144 {
				f.Truncate(0)
				f.Seek(0, 0)
			}
			f.WriteString(line)
			f.Close()
		}
	}
}

func run(name string, args ...string) bool {
	cmd := exec.Command(name, args...)
	out, err := cmd.CombinedOutput()
	logf("exec %s %s -> err=%v out=%s", name, strings.Join(args, " "),
		err, strings.TrimSpace(string(out)))
	return err == nil
}

func wechatRunning() bool {
	return exec.Command("pidof", "com.tencent.mm").Run() == nil
}

// wakeUsers 返回装了微信的 Android 用户 id 列表。
// 小米应用分身是独立用户 (常见 999)，只唤醒主用户拉不起分身微信。
// WAKE_USERS 可手动指定，如 "0,999"；默认自动探测，探测失败只用 0。
func wakeUsers() []string {
	if v := getCfg("WAKE_USERS"); v != "" {
		var out []string
		for _, u := range strings.Split(v, ",") {
			if u = strings.TrimSpace(u); u != "" {
				out = append(out, u)
			}
		}
		if len(out) > 0 {
			sortUsers(out)
			return out
		}
	}
	out, err := exec.Command("pm", "list", "users").CombinedOutput()
	if err != nil {
		return []string{"0"}
	}
	var users []string
	for _, line := range strings.Split(string(out), "\n") {
		// UserInfo{0:机主:13} / UserInfo{999:应用分身:800010}
		i := strings.Index(line, "UserInfo{")
		if i < 0 {
			continue
		}
		rest := line[i+len("UserInfo{"):]
		id := strings.SplitN(rest, ":", 2)[0]
		pkgs, err := exec.Command("pm", "list", "packages", "--user", id, "com.tencent.mm").CombinedOutput()
		if err == nil && strings.Contains(string(pkgs), "com.tencent.mm") {
			users = append(users, id)
		}
	}
	if len(users) == 0 {
		return []string{"0"}
	}
	sortUsers(users)
	logf("wake users=%v", users)
	return users
}

func sortUsers(users []string) {
	sort.Slice(users, func(i, j int) bool {
		a, _ := strconv.Atoi(users[i])
		b, _ := strconv.Atoi(users[j])
		return a < b
	})
}

// selectUsers 按事件账号选要唤醒的 Android 用户, 避免双微信轮流拉页面
// 最后停在错误微信。返回 (用户列表, 是否已确定账号)。
//   - ACCOUNT_USERS 映射优先, 如 "1:0,2:999" (账号1->主用户, 账号2->分身)
//   - 默认按顺序对应: 账号序号 n -> 探测到的第 n 小用户 (1->0, 2->999)
//   - account 未知/平板无 account/序号超范围: 返回全部用户, 确定=false,
//     调用方 activity 只拉第一个、其余广播静默, 不轮流弹页面。
func selectUsers(accountID string) ([]string, bool) {
	all := wakeUsers()
	accountID = strings.TrimSpace(accountID)
	if accountID != "" && accountID != "0" {
		for _, pair := range strings.Split(getCfg("ACCOUNT_USERS"), ",") {
			k, v, ok := strings.Cut(strings.TrimSpace(pair), ":")
			if ok && strings.TrimSpace(k) == accountID && strings.TrimSpace(v) != "" {
				return []string{strings.TrimSpace(v)}, true
			}
		}
		if n, err := strconv.Atoi(accountID); err == nil && n >= 1 && n <= len(all) {
			return []string{all[n-1]}, true
		}
	}
	return all, false
}

var lastWake time.Time

func wake(accountID string) { wakeMode("", accountID, false) }

// wakeCall 来电唤醒: 默认 CALL_MODE=silent, 与普通消息一样按账号广播静默
// 唤醒 (auto 逻辑), 不强行拉微信页面 (打游戏时不被切走), 微信起来后
// 原生来电界面/通知自己弹。CALL_MODE=activity 恢复旧的拉页面强唤醒。
func wakeCall(accountID string) {
	if getCfg("CALL_MODE") == "activity" {
		wakeMode("activity", accountID, true)
	} else {
		wakeMode("", accountID, true)
	}
}

// wakeMode: forceMode 非空时强制唤醒方式; bypassCooldown 时不吃冷却 (来电)。
func wakeMode(forceMode, accountID string, bypassCooldown bool) {
	cooldown := time.Duration(0) // 默认无冷却, 信号来就唤醒 (COOLDOWN 可覆盖)
	if v := getCfg("COOLDOWN"); v != "" {
		var n int
		if _, err := fmt.Sscanf(v, "%d", &n); err == nil {
			cooldown = time.Duration(n) * time.Second
		}
	}
	if !bypassCooldown && time.Since(lastWake) < cooldown {
		logf("cooldown, skip wake")
		return
	}
	lastWake = time.Now()
	mu.Lock()
	lastEvent = time.Now().Format("2006-01-02 15:04:05")
	mu.Unlock()
	logf("wake received account=%s", accountID)

	if cmd := getCfg("WAKE_CMD"); cmd != "" { // 测试/自定义
		run("sh", "-c", cmd)
		return
	}

	run("am", "set-standby-bucket", "com.tencent.mm", "active")
	run("dumpsys", "deviceidle", "whitelist", "+com.tencent.mm")

	mode := forceMode
	if mode == "" {
		mode = getCfg("WAKE_MODE")
	}
	if mode == "" {
		mode = "auto"
	}
	users, known := selectUsers(accountID)
	logf("wake account=%s known=%v users=%v", accountID, known, users)
	broadcastOne := func(u string) {
		run("am", "broadcast", "--user", u, "-n", "com.tencent.mm/.booter.NotifyReceiver")
		run("am", "startservice", "--user", u, "-n", "com.tencent.mm/.booter.CoreService")
	}
	broadcastWake := func() bool {
		for _, u := range users {
			broadcastOne(u)
		}
		time.Sleep(2 * time.Second)
		return wechatRunning()
	}
	activityWake := func() bool {
		if known {
			// 只拉对应账号页面 (来电停在正确微信)
			run("am", "start", "--user", users[0], "-n", "com.tencent.mm/.ui.LauncherUI")
		} else {
			// 账号未知: 其余用户广播静默, 只拉第一个页面且最后拉, 不轮流弹
			for _, u := range users[1:] {
				broadcastOne(u)
			}
			run("am", "start", "--user", users[0], "-n", "com.tencent.mm/.ui.LauncherUI")
		}
		time.Sleep(2 * time.Second)
		if getCfg("HOME_AFTER") == "1" { // 默认不回桌面, 避免微信弹出又退回像闪退
			run("input", "keyevent", "HOME")
		}
		return wechatRunning()
	}
	switch mode {
	case "broadcast":
		logf("wake broadcast result=%v", broadcastWake())
	case "activity":
		logf("wake activity result=%v", activityWake())
	default:
		if broadcastWake() {
			logf("wake ok (broadcast)")
		} else {
			logf("broadcast failed, fallback activity result=%v", activityWake())
		}
	}
}

// notifyLogin 弹本地通知提示云端微信掉线/恢复 (不唤醒微信)。
// NOTIFY_CMD 可注入自定义命令 (测试用), 占位符 {title} {text} 会被替换。
func notifyLogin(event, data string) {
	var pl struct {
		AccountName string `json:"account_name"`
		Title       string `json:"title"`
		Text        string `json:"text"`
	}
	json.Unmarshal([]byte(data), &pl)
	title := "微信唤醒"
	text := pl.Text
	if text == "" {
		label := pl.AccountName
		if label == "" {
			label = "主账号"
		}
		if event == "login_expired" {
			text = "云端微信账号「" + label + "」已掉线，请打开 Web 后台重新扫码登录"
		} else {
			text = "云端微信账号「" + label + "」已重新登录，唤醒恢复正常"
		}
	}
	logf("%s received: %s", event, text)
	if cmd := getCfg("NOTIFY_CMD"); cmd != "" {
		cmd = strings.ReplaceAll(cmd, "{title}", title)
		cmd = strings.ReplaceAll(cmd, "{text}", text)
		run("sh", "-c", cmd)
		return
	}
	// 优先经模块内嵌的通知助手 APK 发高优先级通知 (cmd notification 的
	// shell_cmd 通道在小米等系统上被压制, 不横幅也不进通知栏)。
	// 参数走 exec 数组, 中文/空格不经 shell 拼接。
	// -f 268435488 = FLAG_INCLUDE_STOPPED_PACKAGES(0x20, 新装助手未启动过
	// 处于 stopped 状态, 不加收不到广播) | FLAG_RECEIVER_FOREGROUND(0x10000000)
	if run("am", "broadcast", "-f", "268435488",
		"-a", "com.aqizzz.wechatwake.NOTIFY",
		"--es", "title", title, "--es", "text", text,
		"-n", "com.aqizzz.wechatwake.helper/.NotifyReceiver") {
		return
	}
	// 助手未装/广播失败时回退系统通知命令; 失败只记日志, 不崩溃。
	if run("cmd", "notification", "post", "-t", title, "wechat-wake", text) {
		return
	}
	run("cmd", "notification", "post", "wechat-wake", text)
}

func connectOnce(ctx context.Context) error {
	url := strings.TrimRight(getCfg("SERVER_URL"), "/") + "/events"
	req, err := http.NewRequestWithContext(ctx, "GET", url, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+getCfg("TOKEN"))
	client := &http.Client{} // 长连接，无总超时；靠 ping 保活
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("server status %d (令牌不对或服务器未部署?)", resp.StatusCode)
	}
	mu.Lock()
	connected = true
	mu.Unlock()
	defer func() {
		mu.Lock()
		connected = false
		mu.Unlock()
	}()
	logf("connected to %s", url)
	sc := bufio.NewScanner(resp.Body)
	sc.Buffer(make([]byte, 64*1024), 64*1024)
	event, data := "", ""
	for sc.Scan() {
		line := sc.Text()
		if strings.HasPrefix(line, "event:") {
			event = strings.TrimSpace(line[6:])
		} else if strings.HasPrefix(line, "data:") {
			data = strings.TrimSpace(line[5:])
		} else if line == "" {
			var pl struct {
				AccountID string `json:"account_id"`
			}
			json.Unmarshal([]byte(data), &pl)
			switch event {
			case "wake":
				go wake(pl.AccountID)
			case "call":
				go wakeCall(pl.AccountID)
			case "login_expired", "login_restored":
				go notifyLogin(event, data)
			}
			event, data = "", ""
		}
	}
	return sc.Err()
}

// ---------------- 本机配置页（只绑 127.0.0.1） ----------------

var pageNonce string

func makeNonce() string {
	b := make([]byte, 16)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func maskToken(t string) string {
	if len(t) <= 4 {
		return "****"
	}
	return t[:2] + "****" + t[len(t)-2:]
}

func configPage(w http.ResponseWriter, r *http.Request) {
	mu.Lock()
	isConn, last, active := connected, lastEvent, activePath
	mu.Unlock()
	serverURL := getCfg("SERVER_URL")
	if strings.Contains(serverURL, "__") {
		serverURL = ""
	}
	mode := getCfg("WAKE_MODE")
	if mode == "" {
		mode = "auto"
	}
	callMode := getCfg("CALL_MODE")
	if callMode != "activity" {
		callMode = "silent"
	}
	status := "未连接"
	if isConn {
		status = "已连接服务器 ✅"
	} else if !configured() {
		status = "未配置：填好下面两项保存即可自动连接"
	}
	msg := r.URL.Query().Get("msg")
	sel := func(v string) string {
		if mode == v {
			return " selected"
		}
		return ""
	}
	csel := func(v string) string {
		if callMode == v {
			return " selected"
		}
		return ""
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	fmt.Fprintf(w, `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信唤醒配置</title><style>
body{font-family:system-ui,sans-serif;margin:0;background:#f4f6f8;color:#1c2733}
.wrap{max-width:520px;margin:0 auto;padding:20px}
.card{background:#fff;border-radius:12px;padding:18px;box-shadow:0 1px 4px rgba(0,0,0,.08)}
label{display:block;margin:14px 0 6px;font-size:14px}
input,select{width:100%%;box-sizing:border-box;padding:11px;border:1px solid #ccd4dc;
border-radius:8px;font-size:15px}
button{width:100%%;margin-top:18px;background:#07c160;color:#fff;border:0;
border-radius:8px;padding:12px;font-size:16px}
.muted{color:#6b7a89;font-size:13px}.ok{color:#07c160}
</style></head><body><div class="wrap"><div class="card">
<h2>微信唤醒配置</h2>
<p>状态：<b>%s</b></p>
<p class="muted">当前配置文件：%s<br>最近唤醒：%s</p>
%s
<form method="POST" action="/save">
<input type="hidden" name="nonce" value="%s">
<label>服务器地址 SERVER_URL</label>
<input name="server_url" value="%s" placeholder="1.2.3.4（端口不用填）" required>
<label>令牌 TOKEN（留空表示不修改当前令牌）</label>
<input name="token" value="" placeholder="当前：%s" autocomplete="off">
<label>唤醒方式 WAKE_MODE</label>
<select name="wake_mode">
<option value="auto"%s>auto（推荐）</option>
<option value="broadcast"%s>broadcast（静默）</option>
<option value="activity"%s>activity（拉界面）</option>
</select>
<label>来电唤醒 CALL_MODE</label>
<select name="call_mode">
<option value="silent"%s>silent（静默，不拉页面，推荐）</option>
<option value="activity"%s>activity（拉起微信页面）</option>
</select>
<button type="submit">保存并自动重连</button>
</form>
<p class="muted">保存后写入 %s，守护进程自动热加载，无需重启手机。
服务器地址和令牌在服务器部署完成时打印，也可在 Web 后台查看模块信息。</p>
</div></div></body></html>`,
		html.EscapeString(status), html.EscapeString(active),
		html.EscapeString(last),
		map[bool]string{true: `<p class="ok">` + html.EscapeString(msg) + `</p>`, false: ""}[msg != ""],
		pageNonce, html.EscapeString(serverURL),
		html.EscapeString(maskToken(getCfg("TOKEN"))),
		sel("auto"), sel("broadcast"), sel("activity"),
		csel("silent"), csel("activity"),
		html.EscapeString(primaryPath))
}

func saveConfig(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", 405)
		return
	}
	if err := r.ParseForm(); err != nil || r.FormValue("nonce") != pageNonce {
		http.Error(w, "校验失败，请从配置页重新提交", 403)
		return
	}
	serverURL := normalizeServerURL(r.FormValue("server_url"))
	token := strings.TrimSpace(r.FormValue("token"))
	if token == "" {
		token = getCfg("TOKEN") // 留空保留旧令牌
	}
	mode := r.FormValue("wake_mode")
	if mode != "auto" && mode != "broadcast" && mode != "activity" {
		mode = "auto"
	}
	callMode := r.FormValue("call_mode")
	if callMode != "activity" {
		callMode = "silent"
	}
	parsed, err := url.Parse(serverURL)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		http.Redirect(w, r, "/?msg="+url.QueryEscape("服务器地址格式不对，填 IP 或域名即可，如 1.2.3.4"), 303)
		return
	}
	if len(token) < 8 || strings.Contains(token, "__") {
		http.Redirect(w, r, "/?msg="+url.QueryEscape("令牌太短或未填写"), 303)
		return
	}
	// 保留现有其他配置项
	mu.Lock()
	merged := map[string]string{}
	for k, v := range cfg {
		merged[k] = v
	}
	mu.Unlock()
	merged["SERVER_URL"] = serverURL
	merged["TOKEN"] = token
	merged["WAKE_MODE"] = mode
	merged["CALL_MODE"] = callMode
	if merged["HOME_AFTER"] == "" {
		merged["HOME_AFTER"] = "0"
	}
	if merged["COOLDOWN"] == "" {
		merged["COOLDOWN"] = "0"
	}
	if merged["LOG_FILE"] == "" {
		merged["LOG_FILE"] = "/data/local/tmp/wechat-wake.log"
	}
	var b strings.Builder
	b.WriteString("# 微信唤醒守护进程配置（配置页自动生成，改后自动热加载）\n")
	for _, k := range []string{"SERVER_URL", "TOKEN", "WAKE_MODE", "HOME_AFTER", "COOLDOWN", "LOG_FILE", "WAKE_USERS", "ACCOUNT_USERS", "CALL_MODE"} {
		if merged[k] != "" {
			fmt.Fprintf(&b, "%s=%s\n", k, merged[k])
		}
	}
	if err := os.MkdirAll(filepath.Dir(primaryPath), 0700); err != nil {
		http.Error(w, "创建配置目录失败: "+err.Error(), 500)
		return
	}
	tmp := primaryPath + ".tmp"
	if err := os.WriteFile(tmp, []byte(b.String()), 0600); err != nil {
		http.Error(w, "写入配置失败: "+err.Error(), 500)
		return
	}
	if err := os.Rename(tmp, primaryPath); err != nil {
		http.Error(w, "保存配置失败: "+err.Error(), 500)
		return
	}
	logf("config saved via local page -> %s", primaryPath)
	http.Redirect(w, r, "/?msg="+url.QueryEscape("已保存，正在自动重连…刷新看状态"), 303)
}

func startConfigServer() {
	port := os.Getenv("CONFIG_PORT")
	if port == "" {
		port = "18790"
	}
	bind := os.Getenv("CONFIG_BIND")
	if bind == "" {
		bind = "127.0.0.1" // 只绑本机，外部访问不到
	}
	pageNonce = makeNonce()
	mux := http.NewServeMux()
	mux.HandleFunc("/", configPage)
	mux.HandleFunc("/save", saveConfig)
	mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		isConn, last, active := connected, lastEvent, activePath
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"configured":%v,"connected":%v,"server_url":%q,"config_path":%q,"last_wake":%q}`,
			configured(), isConn, getCfg("SERVER_URL"), active, last)
	})
	logf("config page: http://%s:%s (仅本机)", bind, port)
	if err := http.ListenAndServe(bind+":"+port, mux); err != nil {
		logf("config page failed: %v", err)
	}
}

func main() {
	primaryPath = os.Getenv("CONFIG_PATH")
	if primaryPath == "" {
		primaryPath = defaultPrimaryConfig
	}
	if len(os.Args) > 1 {
		fallbackPath = os.Args[1]
	}
	ok := loadConfig()
	if ok {
		logf("config loaded from %s, server=%s", activePath, getCfg("SERVER_URL"))
	} else {
		logf("尚未配置服务器地址/令牌。手机浏览器打开 http://127.0.0.1:18790 填写，"+
			"或编辑 %s 后保存即可自动连接（无需重启）。", primaryPath)
	}
	go watchConfig()
	go startConfigServer()

	backoff := 2 * time.Second
	hintAt := time.Time{}
	for {
		if !configured() {
			if time.Since(hintAt) > 60*time.Second {
				logf("等待配置中… 打开 http://127.0.0.1:18790 设置服务器地址和令牌")
				hintAt = time.Now()
			}
			time.Sleep(2 * time.Second)
			continue
		}
		ctx, cancel := context.WithCancel(context.Background())
		mu.Lock()
		cancelConn = cancel
		mu.Unlock()
		err := connectOnce(ctx)
		cancel()
		if ctx.Err() != nil && configured() {
			logf("config changed, reconnecting to %s", getCfg("SERVER_URL"))
			backoff = 2 * time.Second
			continue
		}
		logf("connection lost: %v, reconnect in %v", err, backoff)
		time.Sleep(backoff)
		if backoff < 60*time.Second {
			backoff *= 2
		}
	}
}
