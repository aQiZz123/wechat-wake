#!/usr/bin/env python3
"""Watcher: poll WeChat's AT-SPI tree, diff session entries, push new
messages to a relay URL and/or WxPusher.

Secrets come from environment variables only:
    RELAY_URL          e.g. http://127.0.0.1:8787/api/relay/wechat
    RELAY_TOKEN        optional, sent as X-Relay-Token header
    ACCOUNT_ID         multi-account: this container's account id
    ACCOUNT_NAME       multi-account: display name, prefixed to the event
                       title (set ACCOUNT_PREFIX_TITLE=0 to disable);
                       re-read from /run/secrets/relay.env on each push
                       so renames in the web admin take effect live
    WXPUSHER_SPT       WxPusher simple-push token (SPT_...)
    WXPUSHER_CLICK_URL default weixin://  (tap notification -> open WeChat)
    LOGIN_ALERT_AFTER_SEC 曾登录后会话行持续为 0 达此秒数判定掉线并
                       提醒手机 (默认 180; 0 = 关闭掉线提醒)
    SCROLL_INTERVAL_SEC 定期滚动会话列表逐屏读取的间隔 (默认 30; 0 = 关闭)。
                       置顶会话占满可见区时, 非置顶新消息在列表下方,
                       不滚动读不到
With neither RELAY_URL nor WXPUSHER_SPT set it runs in dry-run print mode.

Optional trigger: --db-glob '/home/wechat/**/message_*.db' stats those files
(read-only stat, never opens/decrypts them); an mtime/size change forces an
immediate snapshot instead of waiting for the next poll.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

from atspi_common import Debouncer, Event, collect_texts, diff_texts, extract_entries, merge_entries, walk
from atspi_live import AtspiUnavailable, snapshot

WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"
RELAY_ENV_FILE = "/run/secrets/relay.env"


def account_info() -> tuple[str, str]:
    """(account_id, account_name); name re-read from relay.env so a
    rename in the web admin applies without restarting the container."""
    acct_id = os.environ.get("ACCOUNT_ID", "").strip()
    name = os.environ.get("ACCOUNT_NAME", "").strip()
    try:
        with open(RELAY_ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("ACCOUNT_NAME="):
                    v = line.split("=", 1)[1].strip().strip("'\"")
                    if v:
                        name = v
                elif line.startswith("ACCOUNT_ID=") and not acct_id:
                    acct_id = line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return acct_id, name


def post_json(url: str, payload: dict, headers: dict | None = None,
              timeout: float = 10.0) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")[:500]


def push_events(events: list[Event], dry_run: bool = False) -> None:
    title = "微信新消息" if len(events) == 1 else f"微信 {len(events)} 条新消息"
    body = "\n".join(e.describe() for e in events)
    relay_url = os.environ.get("RELAY_URL", "").strip()
    spt = os.environ.get("WXPUSHER_SPT", "").strip()

    if dry_run or (not relay_url and not spt):
        print(f"[dry-run] {title}\n{body}", flush=True)
        return
    if relay_url:
        headers = {}
        token = os.environ.get("RELAY_TOKEN", "").strip()
        if token:
            headers["X-Relay-Token"] = token
        # Existing wechat-relay expects {title, text} (text truncated to
        # 128 chars server-side); keep content/events for richer relays.
        # WxPusher极简推送的通知栏只显示 summary（中转拼成
        # "微信 · {title}"），正文要进 App 才看得到。所以把发送者
        # 和预览直接放进 title，锁屏通知一眼能看清。
        if len(events) == 1:
            e = events[0]
            relay_title = f"{e.sender}：{e.preview}" if e.preview else e.sender
        else:
            relay_title = "；".join(
                f"{e.sender}：{e.preview}" if e.preview else e.sender
                for e in events)
        acct_id, acct_name = account_info()
        if acct_name and os.environ.get("ACCOUNT_PREFIX_TITLE", "1") != "0":
            relay_title = f"[{acct_name}] {relay_title}"
        payload = {
            "type": "call" if any(is_call_event(e) for e in events) else "wake",
            "source": "wechat-atspi",
            "account": {"id": acct_id, "name": acct_name},
            "account_id": acct_id,
            "account_name": acct_name,
            "title": relay_title[:90],
            "text": body[:128],
            "content": body,
            "events": [
                {"sender": e.sender, "preview": e.preview,
                 "unread": e.unread, "kind": e.kind} for e in events
            ],
        }
        try:
            status, resp = post_json(relay_url, payload, headers)
            print(f"[relay] HTTP {status} {resp}", flush=True)
        except Exception as exc:  # keep watching; next event retries naturally
            print(f"[relay] 推送失败: {exc}", file=sys.stderr, flush=True)
    if spt:
        payload = {
            "content": body,
            "summary": f"{title}：{events[0].sender}",
            "contentType": 1,
            "spt": spt,
            "url": os.environ.get("WXPUSHER_CLICK_URL", "weixin://"),
        }
        try:
            status, resp = post_json(WXPUSHER_URL, payload)
            print(f"[wxpusher] HTTP {status} {resp}", flush=True)
        except Exception as exc:
            print(f"[wxpusher] 推送失败: {exc}", file=sys.stderr, flush=True)


CALL_KEYWORDS = ("语音通话", "视频通话", "邀请你进行", "正在呼叫", "Voice Call", "Video Call")


def is_call_event(e) -> bool:
    return any(k in (e.preview or "") for k in CALL_KEYWORDS)


class LoginMonitor:
    """登录状态机: 以会话行数判定登录态。

    - 从未见过会话行 (首次部署待扫码) 不报掉线;
    - 曾登录 (会话行>0) 后持续为 0 达 threshold 秒 -> 报一次
      login_expired (容器/微信重启的短暂闪断被阈值过滤);
    - 掉线提醒后会话行恢复 >0 -> 报一次 login_restored。
    threshold<=0 时禁用。
    """

    def __init__(self, threshold: float = 180.0):
        self.threshold = threshold
        self.ever_logged_in = False
        self.zero_since: float | None = None
        self.alerted = False

    def update(self, now: float, session_count: int) -> str | None:
        if self.threshold <= 0:
            return None
        if session_count > 0:
            self.ever_logged_in = True
            self.zero_since = None
            if self.alerted:
                self.alerted = False
                return "login_restored"
            return None
        if not self.ever_logged_in or self.alerted:
            return None
        if self.zero_since is None:
            self.zero_since = now
            return None
        if now - self.zero_since >= self.threshold:
            self.alerted = True
            return "login_expired"
        return None


def push_login_event(event_type: str, dry_run: bool = False) -> None:
    """掉线/恢复提醒: 只走 RELAY_URL (wake-server), 不走 WxPusher。"""
    acct_id, acct_name = account_info()
    label = acct_name or acct_id or "主账号"
    if event_type == "login_expired":
        title = f"[{label}] 云端微信已掉线"
        text = f"账号「{label}」已掉线，请打开 Web 后台重新扫码登录。掉线期间新消息不会唤醒手机。"
    else:
        title = f"[{label}] 云端微信已恢复"
        text = f"账号「{label}」已重新登录，新消息唤醒恢复正常。"
    relay_url = os.environ.get("RELAY_URL", "").strip()
    if dry_run or not relay_url:
        print(f"[dry-run] {event_type} {title} {text}", flush=True)
        return
    headers = {}
    token = os.environ.get("RELAY_TOKEN", "").strip()
    if token:
        headers["X-Relay-Token"] = token
    payload = {
        "source": "wechat-atspi",
        "type": event_type,
        "account": {"id": acct_id, "name": acct_name},
        "account_id": acct_id,
        "account_name": acct_name,
        "title": title[:90],
        "text": text[:256],
    }
    try:
        status, resp = post_json(relay_url, payload, headers)
        print(f"[relay] {event_type} HTTP {status} {resp}", flush=True)
    except Exception as exc:
        print(f"[relay] {event_type} 推送失败: {exc}",
              file=sys.stderr, flush=True)


def db_signature(patterns: list[str]) -> tuple:
    sig = []
    for pattern in patterns:
        for path in sorted(glob.glob(pattern, recursive=True)):
            try:
                st = os.stat(path)  # stat only; never read/decrypt the DB
                sig.append((path, st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    return tuple(sig)


def _xdotool(*args: str) -> None:
    try:
        subprocess.run(["xdotool", *args], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def maximize_wechat() -> None:
    """Stretch the WeChat window to the full virtual screen so the
    session list shows as many rows as possible (~22 at 1280x1600)."""
    if not shutil.which("xdotool"):
        return
    res = os.environ.get("RESOLUTION", "1280x1600")
    try:
        w, h = res.lower().split("x")
    except ValueError:
        w, h = "1280", "1600"
    _xdotool("search", "--onlyvisible", "--name", "微信",
             "windowmove", "0", "0", "windowsize", w, h)


def session_list_center(root) -> tuple[int, int] | None:
    """Center of the session-list column, from visible row extents."""
    rows = []
    for node, _ in walk(root):
        if node.role.strip().lower() not in ("list item", "list-item"):
            continue
        e = node.extents or {}
        if 180 <= e.get("width", 0) <= 340 and 45 <= e.get("height", 0) <= 90 \
                and e.get("x", 9999) < 700:
            rows.append(e)
    if not rows:
        return None
    x = int(sum(r["x"] + r["width"] / 2 for r in rows) / len(rows))
    y = int((min(r["y"] for r in rows) + max(r["y"] + r["height"] for r in rows)) / 2)
    return x, y


def scroll_scan(app_pattern: str, baseline: dict, initial: bool = False) -> list[Event]:
    """Scroll the session list screen by screen, merging each screen
    into the baseline, then scroll back to the top. Catches messages
    pushed below the fold by pinned chats."""
    if not shutil.which("xdotool"):
        return []
    maximize_wechat()
    time.sleep(0.4)
    root, _ = snapshot(app_pattern)
    if root is None:
        return []
    center = session_list_center(root)
    if center is None:
        return []
    x, y = center
    _xdotool("mousemove", str(x), str(y))
    events: list[Event] = []
    # First screen is already visible; then wheel down screen by screen.
    events += merge_entries(baseline, extract_entries(root), initial=initial)
    for _ in range(6):
        _xdotool("click", "--repeat", "12", "--delay", "30", "5")
        time.sleep(0.7)
        root, _ = snapshot(app_pattern)
        if root is None:
            break
        # Always scroll all screens: colliding sender tokens mean
        # baseline size can stay flat while new preview forms (and
        # real messages) still hide further down.
        events += merge_entries(baseline, extract_entries(root), initial=initial)
    _xdotool("click", "--repeat", "90", "--delay", "10", "4")
    time.sleep(0.4)
    return events



def main() -> int:
    ap = argparse.ArgumentParser(description="微信 AT-SPI 会话监听")
    ap.add_argument("--app", default=r"wechat|微信")
    ap.add_argument("--interval", type=float, default=2.0,
                    help="轮询间隔秒（默认 2）")
    ap.add_argument("--quiet", type=float, default=1.0,
                    help="防抖静默秒（默认 1）")
    ap.add_argument("--db-glob", action="append", default=[],
                    help="消息库文件 glob，mtime 变化时立即抓取；可重复")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印不推送")
    ap.add_argument("--once", action="store_true",
                    help="只抓一次快照并打印识别到的会话行后退出")
    args = ap.parse_args()

    try:
        root, app_names = snapshot(args.app)
    except AtspiUnavailable as exc:
        print("错误:", exc, file=sys.stderr)
        return 2
    if root is None:
        print(f"没找到微信应用（总线上只有 {app_names}）。"
              "请先跑 probe.py 按提示排查。", file=sys.stderr)
        return 3

    prev_entries = extract_entries(root)
    prev_texts = collect_texts(root)
    baseline: dict = {}
    merge_entries(baseline, prev_entries, initial=True)
    try:
        scroll_interval = float(os.environ.get("SCROLL_INTERVAL_SEC", "30"))
    except ValueError:
        scroll_interval = 30.0
    if scroll_interval > 0 and prev_entries:
        try:
            scroll_scan(args.app, baseline, initial=True)
            print(f"滚动全量基线：合并后 {len(baseline)} 个会话。", flush=True)
        except Exception as exc:
            print(f"滚动基线失败（不影响正常监听）: {exc}", file=sys.stderr, flush=True)
    # 登录后首次见到会话行立即滚动扫描+最大化窗口, 不等满一个间隔
    last_scroll = time.monotonic() if prev_entries else 0.0
    _aid, _aname = account_info()
    print(f"基线[{_aname or _aid or 'default'}]：识别到 "
          f"{len(prev_entries)} 条会话行，{len(prev_texts)} 条文本。",
          flush=True)
    for e in prev_entries[:20]:
        print(f"  {e.sender} | {e.preview} | 未读={e.unread} 时间={e.time}",
              flush=True)
    if args.once:
        return 0
    if not prev_entries:
        print("警告：没识别出会话行，将退化为“新文本出现”弱信号模式。"
              "建议先看 probe.py 的判定。", flush=True)

    try:
        alert_after = float(os.environ.get("LOGIN_ALERT_AFTER_SEC", "180"))
    except ValueError:
        alert_after = 180.0
    login_monitor = LoginMonitor(threshold=alert_after)
    login_monitor.update(time.monotonic(), len(prev_entries))
    debouncer = Debouncer(quiet=args.quiet)
    last_db_sig = db_signature(args.db_glob)
    last_poll = time.monotonic()
    print("监听中…（Ctrl-C 退出）", flush=True)
    while True:
        time.sleep(0.5)
        now = time.monotonic()
        if debouncer.ready(now):
            push_events(debouncer.flush(), dry_run=args.dry_run)

        db_changed = False
        if args.db_glob:
            sig = db_signature(args.db_glob)
            db_changed = sig != last_db_sig
            last_db_sig = sig
        # Poll on interval, or immediately when the message DB changed.
        if not db_changed and now - last_poll < args.interval:
            continue
        last_poll = now
        try:
            root, _ = snapshot(args.app)
        except AtspiUnavailable as exc:
            print(f"抓取失败: {exc}", file=sys.stderr, flush=True)
            continue
        if root is None:
            print("微信应用从无障碍总线消失（可能重启中），等待…", flush=True)
            ev = login_monitor.update(now, 0)
            if ev:
                push_login_event(ev, dry_run=args.dry_run)
            continue
        entries = extract_entries(root)
        ev = login_monitor.update(now, len(entries))
        if ev:
            push_login_event(ev, dry_run=args.dry_run)
        if entries or baseline:
            events = merge_entries(baseline, entries)
            if scroll_interval > 0 and entries and \
                    now - last_scroll >= scroll_interval:
                last_scroll = now
                try:
                    events += scroll_scan(args.app, baseline)
                except Exception as exc:
                    print(f"滚动扫描失败: {exc}", file=sys.stderr, flush=True)
        else:
            texts = collect_texts(root)
            new_texts = diff_texts(prev_texts, texts)
            prev_texts = texts
            events = [Event(sender="微信", preview=t, kind="new")
                      for t in new_texts[:3]]
        if events:
            _aid, _aname = account_info()
            print(f"检测到变化[{_aname or _aid or 'default'}]:",
                  [e.describe() for e in events], flush=True)
            if any(is_call_event(e) for e in events):
                # 来电等不起防抖，立即推送，手机端走 activity 强唤醒
                push_events(events, dry_run=args.dry_run)
            else:
                debouncer.add(events, time.monotonic())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已退出。")
