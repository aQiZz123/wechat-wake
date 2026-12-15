// wake-server: 服务器端唤醒信号服务。
// watcher POST /wake -> 广播给所有已连接的手机守护进程 (SSE 长连接)。
// 多账号: 多个微信容器的 watcher 可并发 POST, 事件可带 account_id/account_name,
// 仅用于日志与后台区分账号; 手机端协议不变 (仍只收到 wake 事件)。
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
	clients = map[chan string]bool{}
	recent  []wakeEvent // 最近唤醒事件 (内存, 最多 50 条)
)

type wakeEvent struct {
	Time        string `json:"time"`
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

func broadcast(msg string) int {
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
func sanitize(s string) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return -1
		}
		return r
	}, strings.TrimSpace(s))
	if r := []rune(s); len(r) > 32 {
		s = string(r[:32])
	}
	return s
}

func parseAccount(r *http.Request) (id, name string) {
	body, err := io.ReadAll(io.LimitReader(r.Body, 64<<10))
	if err != nil || len(body) == 0 {
		return "", ""
	}
	var payload struct {
		AccountID   string `json:"account_id"`
		AccountName string `json:"account_name"`
		Account     struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"account"`
	}
	if json.Unmarshal(body, &payload) != nil {
		return "", ""
	}
	id, name = payload.AccountID, payload.AccountName
	if id == "" {
		id = payload.Account.ID
	}
	if name == "" {
		name = payload.Account.Name
	}
	return sanitize(id), sanitize(name)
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
		acctID, acctName := parseAccount(r)
		n := broadcast("wake")
		mu.Lock()
		recent = append(recent, wakeEvent{
			Time:        time.Now().Format(time.RFC3339),
			AccountID:   acctID,
			AccountName: acctName,
			Clients:     n,
		})
		if len(recent) > 50 {
			recent = recent[len(recent)-50:]
		}
		mu.Unlock()
		if acctID != "" || acctName != "" {
			log.Printf("wake broadcast to %d client(s) account=%s name=%s",
				n, acctID, acctName)
		} else {
			log.Printf("wake broadcast to %d client(s)", n)
		}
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
		ch := make(chan string, 8)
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
				fmt.Fprintf(w, "event: %s\ndata: {}\n\n", msg)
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
