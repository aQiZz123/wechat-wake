// wake-server: 服务器端唤醒信号服务。
// watcher POST /wake -> 广播给所有已连接的手机守护进程 (SSE 长连接)。
// 多账号: 多个微信容器的 watcher 可并发 POST, 事件可带 account_id/account_name,
// 用于日志与后台区分账号。payload 可带 type: wake (默认, 兼容旧 payload) /
// login_expired / login_restored (云端微信掉线/恢复提醒), SSE event 名与
// type 相同, data 为 JSON (含 account/title/text); 旧手机端只认 wake, 不受影响。
// 鉴权: Authorization: Bearer <TOKEN> 或 X-Relay-Token: <TOKEN>
package main

import (
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
	"unicode"
)

var (
	token   = os.Getenv("WAKE_TOKEN")
	mu      sync.Mutex
	clients = map[chan sseMsg]bool{}
	recent  []wakeEvent // 最近唤醒事件 (内存, 最多 50 条)
	// 跨来源去重: 容器 watcher 与平板监听可能同时报同一条消息,
	// 窗口内同类事件只广播第一次, 避免手机被重复唤醒。
	lastSent = map[string]time.Time{}
)

// dedupWindow 各事件类型的去重窗口秒数。默认 wake/call 不去重, 信号来就广播
// (DEDUP_SEC 可覆盖, 设 15 恢复旧行为); 掉线/恢复保留 60 秒防刷屏。
func dedupWindow(typ string) time.Duration {
	switch typ {
	case "login_expired", "login_restored":
		return 60 * time.Second
	default:
		if v := os.Getenv("DEDUP_SEC"); v != "" {
			var n int
			if _, err := fmt.Sscanf(v, "%d", &n); err == nil && n >= 0 {
				return time.Duration(n) * time.Second
			}
		}
		return 0
	}
}

// shouldSend 判断事件是否应广播; wake/call 不分账号去重 (手机已被唤醒,
// 会一次同步所有账号), 掉线/恢复按账号去重。
func shouldSend(pl wakePayload) bool {
	key := pl.Type
	if pl.Type == "login_expired" || pl.Type == "login_restored" {
		key += "|" + pl.AccountID + "|" + pl.AccountName
	}
	now := time.Now()
	mu.Lock()
	defer mu.Unlock()
	if last, ok := lastSent[key]; ok && now.Sub(last) < dedupWindow(pl.Type) {
		return false
	}
	lastSent[key] = now
	return true
}

type sseMsg struct {
	event string
	data  string
}

type wakeEvent struct {
	Time        string `json:"time"`
	Type        string `json:"type,omitempty"`
	AccountID   string `json:"account_id,omitempty"`
	AccountName string `json:"account_name,omitempty"`
	Clients     int    `json:"clients"`
}

func authed(r *http.Request) bool {
	if token == "" {
		return false
	}
	got := r.Header.Get("X-Relay-Token")
	if got == "" {
		got = r.Header.Get("Authorization")
		if len(got) > 7 && got[:7] == "Bearer " {
			got = got[7:]
		}
	}
	return subtle.ConstantTimeCompare([]byte(got), []byte(token)) == 1
}

func broadcast(msg sseMsg) int {
	mu.Lock()
	defer mu.Unlock()
	n := 0
	for ch := range clients {
		select {
		case ch <- msg:
			n++
		default: // 慢客户端丢弃，不阻塞
		}
	}
	return n
}

// sanitize 清理账号标识, 防日志注入: 去控制字符, 限长 32 字。
func sanitize(s string) string { return sanitizeN(s, 32) }

func sanitizeN(s string, max int) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return -1
		}
		return r
	}, strings.TrimSpace(s))
	if r := []rune(s); len(r) > max {
		s = string(r[:max])
	}
	return s
}

type wakePayload struct {
	Source      string
	Type        string
	AccountID   string
	AccountName string
	Title       string
	Text        string
}

func parsePayload(r *http.Request) wakePayload {
	out := wakePayload{Type: "wake"}
	body, err := io.ReadAll(io.LimitReader(r.Body, 64<<10))
	if err != nil || len(body) == 0 {
		return out
	}
	var payload struct {
		Source      string `json:"source"`
		Type        string `json:"type"`
		Title       string `json:"title"`
		Text        string `json:"text"`
		AccountID   string `json:"account_id"`
		AccountName string `json:"account_name"`
		Account     struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"account"`
	}
	if json.Unmarshal(body, &payload) != nil {
		return out
	}
	switch payload.Type { // 白名单, 防 event 名注入
	case "login_expired", "login_restored", "call":
		out.Type = payload.Type
	}
	out.AccountID, out.AccountName = payload.AccountID, payload.AccountName
	if out.AccountID == "" {
		out.AccountID = payload.Account.ID
	}
	if out.AccountName == "" {
		out.AccountName = payload.Account.Name
	}
	out.Source = sanitize(payload.Source)
	out.AccountID = sanitize(out.AccountID)
	out.AccountName = sanitize(out.AccountName)
	out.Title = sanitizeN(payload.Title, 90)
	out.Text = sanitizeN(payload.Text, 256)
	return out
}

var pendingTablet = map[string]*time.Timer{}

// sendEvent 广播并记录最近事件, 返回送达客户端数。
func sendEvent(pl wakePayload) int {
	data, _ := json.Marshal(map[string]string{
		"type": pl.Type, "account_id": pl.AccountID,
		"account_name": pl.AccountName,
		"title":        pl.Title, "text": pl.Text,
	})
	n := broadcast(sseMsg{event: pl.Type, data: string(data)})
	mu.Lock()
	recent = append(recent, wakeEvent{
		Time:        time.Now().Format(time.RFC3339),
		Type:        pl.Type,
		AccountID:   pl.AccountID,
		AccountName: pl.AccountName,
		Clients:     n,
	})
	if len(recent) > 50 {
		recent = recent[len(recent)-50:]
	}
	mu.Unlock()
	log.Printf("%s broadcast to %d client(s) account=%s name=%s source=%s",
		pl.Type, n, pl.AccountID, pl.AccountName, pl.Source)
	return n
}

// tabletHold 平板事件等待容器优先的秒数。默认 0 不等待, 谁先报谁唤醒;
// TABLET_HOLD_SEC=8 可恢复容器优先 (来电扣一半, 最少 1 秒)。
func tabletHold(typ string) time.Duration {
	if v := os.Getenv("TABLET_HOLD_SEC"); v != "" {
		var n int
		if _, err := fmt.Sscanf(v, "%d", &n); err == nil && n >= 0 {
			if typ == "call" && n > 0 {
				n = n / 2
				if n < 1 {
					n = 1
				}
			}
			return time.Duration(n) * time.Second
		}
	}
	return 0
}

func main() {
	port := os.Getenv("WAKE_PORT")
	if port == "" {
		port = "18787"
	}
	if token == "" {
		log.Fatal("WAKE_TOKEN 未设置，拒绝启动（不能裸奔）")
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		n := len(clients)
		mu.Unlock()
		fmt.Fprintf(w, `{"ok":true,"clients":%d}`, n)
	})
	mux.HandleFunc("/wake", func(w http.ResponseWriter, r *http.Request) {
		if !authed(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		pl := parsePayload(r)
		// 容器优先: 平板事件先扣住几秒, 容器同类事件到了就取消平板的;
		// 容器没报 (掉线/PC 登录中) 才由平板兜底广播。
		// 旧版平板 App (v1.1) 不带 source 字段, account_id 为空/0, 同样按平板处理;
		// 容器 watcher 恒带 source=wechat-atspi 与真实 account_id。
		isTablet := pl.Source == "tablet" ||
			(pl.Source == "" && (pl.AccountID == "" || pl.AccountID == "0"))
		if isTablet && (pl.Type == "wake" || pl.Type == "call") && tabletHold(pl.Type) > 0 {
			mu.Lock()
			if last, ok := lastSent[pl.Type]; ok && time.Since(last) < dedupWindow(pl.Type) {
				mu.Unlock()
				log.Printf("%s deduped tablet (container already sent)", pl.Type)
				fmt.Fprint(w, `{"ok":true,"deduped":true}`)
				return
			}
			if t, ok := pendingTablet[pl.Type]; ok {
				t.Stop()
			}
			pending := pl
			pendingTablet[pl.Type] = time.AfterFunc(tabletHold(pl.Type), func() {
				mu.Lock()
				delete(pendingTablet, pending.Type)
				mu.Unlock()
				if shouldSend(pending) {
					log.Printf("%s tablet fallback after hold", pending.Type)
					sendEvent(pending)
				}
			})
			mu.Unlock()
			log.Printf("%s tablet held %s waiting container priority", pl.Type, tabletHold(pl.Type))
			fmt.Fprint(w, `{"ok":true,"held":true}`)
			return
		}
		if pl.Type == "wake" || pl.Type == "call" {
			mu.Lock()
			if t, ok := pendingTablet[pl.Type]; ok {
				t.Stop()
				delete(pendingTablet, pl.Type)
				log.Printf("%s container priority, tablet pending cancelled", pl.Type)
			}
			mu.Unlock()
		}
		if !shouldSend(pl) {
			log.Printf("%s deduped (account=%s name=%s), skip broadcast",
				pl.Type, pl.AccountID, pl.AccountName)
			fmt.Fprint(w, `{"ok":true,"deduped":true}`)
			return
		}
		n := sendEvent(pl)
		fmt.Fprintf(w, `{"ok":true,"clients":%d}`, n)
	})
	// 最近事件 (需鉴权, 后台仪表盘用; 不公开账号名)
	mux.HandleFunc("/recent", func(w http.ResponseWriter, r *http.Request) {
		if !authed(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		mu.Lock()
		events := make([]wakeEvent, len(recent))
		copy(events, recent)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		json.NewEncoder(w).Encode(map[string]any{"events": events})
	})
	mux.HandleFunc("/events", func(w http.ResponseWriter, r *http.Request) {
		if !authed(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		fl, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "no flush", http.StatusInternalServerError)
			return
		}
		ch := make(chan sseMsg, 8)
		mu.Lock()
		clients[ch] = true
		mu.Unlock()
		defer func() {
			mu.Lock()
			delete(clients, ch)
			mu.Unlock()
			log.Printf("client disconnected")
		}()
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		fmt.Fprint(w, "event: hello\ndata: ok\n\n")
		fl.Flush()
		log.Printf("client connected")
		ping := time.NewTicker(25 * time.Second)
		defer ping.Stop()
		for {
			select {
			case <-r.Context().Done():
				return
			case <-ping.C:
				fmt.Fprint(w, "event: ping\ndata: {}\n\n")
				fl.Flush()
			case msg := <-ch:
				fmt.Fprintf(w, "event: %s\ndata: %s\n\n", msg.event, msg.data)
				fl.Flush()
			}
		}
	})

	addr := ":" + port
	cert, key := os.Getenv("TLS_CERT"), os.Getenv("TLS_KEY")
	if cert != "" && key != "" {
		log.Printf("wake-server listening https %s", addr)
		log.Fatal(http.ListenAndServeTLS(addr, cert, key, mux))
	}
	log.Printf("wake-server listening http %s (建议经 TLS 反代或 VPN 暴露)", addr)
	log.Fatal(http.ListenAndServe(addr, mux))
}
