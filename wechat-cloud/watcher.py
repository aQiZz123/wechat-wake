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
    SCROLL_INTERVAL_SEC 定期滚动会话列表逐屏读取的间隔 (默认 0 = 关闭,
                       不定时滚动)。默认靠未读角标触发+双击导航图标
                       定位可见区外的新消息; 设正数 (如 30) 恢复滚动兜底
    BADGE_WATCH        左侧导航未读角标监测 (默认 1; 0 = 关闭)。角标在
                       AT-SPI 里只是无文本 filler, 改用 X11 数角标区域
                       红色像素; 角标出现/变大立即抓会话差分, 不等轮询
    BADGE_DOUBLE_CLICK 角标变化但可见区差分无事件时, 双击导航聊天图标
                       定位到未读会话再抓差分 (默认 1; 0 = 关闭)。
                       注意: 双击可能打开该会话并同步已读
    BADGE_READ_SUPPRESS_SEC 角标消失 (已在手机读过) 后抑制已读同步
                       差分推送的窗口秒数 (默认 10; 0 = 关闭)。窗口内
                       差分只更新基线不推送; 角标重新出现立即解除
    CALL_WINDOW_WATCH  来电小窗监测 (默认 1; 0 = 关闭)。响铃时角标/
                       会话列表不变, 但微信弹出约 313x110 来电小窗;
                       0.5 秒查一次可见窗口, 新小窗出现立即发 call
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
from datetime import datetime

from atspi_common import (BadgeMonitor, CallWindowMonitor, Debouncer,
                          Event, ReadSyncSuppressor, collect_texts,
                          count_red_pixels, diff_texts, extract_entries,
                          find_chat_nav, merge_entries, parse_wmctrl,
                          walk)
from atspi_live import AtspiUnavailable, snapshot

WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"
RELAY_ENV_FILE = "/run/secrets/relay.env"


def log(*args, file=None, flush=True):
    """Timestamped log line: [HH:MM:SS.mmm] <original text>.

    Prefix only, so existing substring-based redaction in the web
    admin (e.g. looking for 检测到变化) keeps working."""
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"[{ts}]", *args, file=file, flush=flush)


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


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
        log(f"[dry-run] {title}\n{body}", flush=True)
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
            _t0 = time.monotonic()
            status, resp = post_json(relay_url, payload, headers)
            log(f"[relay] HTTP {status} {resp}（耗时 {_ms(_t0)}ms）", flush=True)
        except Exception as exc:  # keep watching; next event retries naturally
            log(f"[relay] 推送失败: {exc}", file=sys.stderr, flush=True)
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
            log(f"[wxpusher] HTTP {status} {resp}", flush=True)
        except Exception as exc:
            log(f"[wxpusher] 推送失败: {exc}", file=sys.stderr, flush=True)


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
        log(f"[dry-run] {event_type} {title} {text}", flush=True)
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
        _t0 = time.monotonic()
        status, resp = post_json(relay_url, payload, headers)
        log(f"[relay] {event_type} HTTP {status} {resp}（耗时 {_ms(_t0)}ms）", flush=True)
    except Exception as exc:
        log(f"[relay] {event_type} 推送失败: {exc}",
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


class BadgeCapture:
    """Count red pixels in the nav badge region via libX11 (ctypes).

    No extra deps: XGetImage on the root window, 28x24 region, cheap
    enough to poll every 0.5s. Any failure disables badge watching
    silently (regular polling/scroll scan still cover detection).
    """

    def __init__(self):
        self.ok = False
        try:
            import ctypes
            self._ctypes = ctypes
            x11 = ctypes.CDLL("libX11.so.6")

            class XImage(ctypes.Structure):
                _fields_ = [
                    ("width", ctypes.c_int), ("height", ctypes.c_int),
                    ("xoffset", ctypes.c_int), ("format", ctypes.c_int),
                    ("data", ctypes.POINTER(ctypes.c_char)),
                    ("byte_order", ctypes.c_int),
                    ("bitmap_unit", ctypes.c_int),
                    ("bitmap_bit_order", ctypes.c_int),
                    ("bitmap_pad", ctypes.c_int),
                    ("depth", ctypes.c_int),
                    ("bytes_per_line", ctypes.c_int),
                    ("bits_per_pixel", ctypes.c_int),
                    ("red_mask", ctypes.c_ulong),
                    ("green_mask", ctypes.c_ulong),
                    ("blue_mask", ctypes.c_ulong),
                ]

            self._XImage = XImage
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XGetImage.restype = ctypes.POINTER(XImage)
            display = os.environ.get("DISPLAY", ":99").encode()
            self._x11 = x11
            self._display = x11.XOpenDisplay(display)
            if not self._display:
                return
            self._root = x11.XDefaultRootWindow(
                ctypes.c_void_p(self._display))
            self.ok = True
        except Exception as exc:
            log(f"角标监测不可用（不影响正常监听）: {exc}",
                  file=sys.stderr, flush=True)

    def red_pixels(self, region) -> int | None:
        if not self.ok:
            return None
        x, y, w, h = region
        ctypes = self._ctypes
        try:
            img = self._x11.XGetImage(
                ctypes.c_void_p(self._display), self._root,
                x, y, w, h, 0xFFFFFFFF, 2)  # ZPixmap
            if not img:
                return None
            im = img.contents
            data = ctypes.string_at(im.data, im.bytes_per_line * im.height)
            red = count_red_pixels(data, im.bytes_per_line, w, h)
            self._x11.XDestroyImage(img)
            return red
        except Exception:
            return None


def visible_windows() -> list[dict]:
    if not shutil.which("wmctrl"):
        return []
    try:
        out = subprocess.run(["wmctrl", "-lG"], timeout=2,
                             capture_output=True, text=True)
        return parse_wmctrl(out.stdout)
    except Exception:
        return []


def double_click_nav(center) -> None:
    """Double-click the left-nav chat icon: WeChat jumps the session
    list to the unread conversation. May open it (marks read)."""
    if not shutil.which("xdotool"):
        return
    x, y = center
    _xdotool("mousemove", str(x), str(y),
             "click", "--repeat", "2", "--delay", "150", "1")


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
        log("错误:", exc, file=sys.stderr)
        return 2
    if root is None:
        log(f"没找到微信应用（总线上只有 {app_names}）。"
              "请先跑 probe.py 按提示排查。", file=sys.stderr)
        return 3

    prev_entries = extract_entries(root)
    prev_texts = collect_texts(root)
    baseline: dict = {}
    merge_entries(baseline, prev_entries, initial=True)
    try:
        scroll_interval = float(os.environ.get("SCROLL_INTERVAL_SEC", "0"))
    except ValueError:
        scroll_interval = 0.0
    if scroll_interval > 0 and prev_entries:
        try:
            scroll_scan(args.app, baseline, initial=True)
            log(f"滚动全量基线：合并后 {len(baseline)} 个会话。", flush=True)
        except Exception as exc:
            log(f"滚动基线失败（不影响正常监听）: {exc}", file=sys.stderr, flush=True)
    # 滚动兜底开启时: 登录后首次见到会话行立即滚动扫描, 不等满一个间隔
    last_scroll = time.monotonic() if prev_entries else 0.0
    _aid, _aname = account_info()
    log(f"基线[{_aname or _aid or 'default'}]：识别到 "
          f"{len(prev_entries)} 条会话行，{len(prev_texts)} 条文本。",
          flush=True)
    for e in prev_entries[:20]:
        log(f"  {e.sender} | {e.preview} | 未读={e.unread} 时间={e.time}",
              flush=True)
    if args.once:
        return 0
    if not prev_entries:
        log("警告：没识别出会话行，将退化为“新文本出现”弱信号模式。"
              "建议先看 probe.py 的判定。", flush=True)

    try:
        alert_after = float(os.environ.get("LOGIN_ALERT_AFTER_SEC", "180"))
    except ValueError:
        alert_after = 180.0
    login_monitor = LoginMonitor(threshold=alert_after)
    login_monitor.update(time.monotonic(), len(prev_entries))
    badge_watch = os.environ.get("BADGE_WATCH", "1") != "0"
    badge_dblclick = os.environ.get("BADGE_DOUBLE_CLICK", "1") != "0"
    badge_capture = BadgeCapture() if badge_watch else None
    badge_monitor = BadgeMonitor()
    try:
        suppress_sec = float(
            os.environ.get("BADGE_READ_SUPPRESS_SEC", "10"))
    except ValueError:
        suppress_sec = 10.0
    read_suppressor = ReadSyncSuppressor(window=suppress_sec)
    nav = find_chat_nav(root) if badge_watch else None
    badge_triggered = False
    badge_reason = None
    if badge_capture is not None and badge_capture.ok and nav:
        red = badge_capture.red_pixels(nav["badge"])
        if red is not None:
            badge_monitor.update(red)
            log(f"角标监测基线：红色像素 {red}，导航中心 {nav['center']}。",
                  flush=True)
    call_watch = os.environ.get("CALL_WINDOW_WATCH", "1") != "0"
    call_monitor = CallWindowMonitor()
    if call_watch:
        call_monitor.update(visible_windows())  # baseline, never fires
    debouncer = Debouncer(quiet=args.quiet, max_wait=2.0)
    debounce_since: float | None = None

    def flush_pending(now: float, force: bool = False) -> None:
        """Send debounced events; force=True before a blocking diff
        (snapshot+double-click takes seconds) so an already-detected
        event is never held hostage by the next diff."""
        nonlocal debounce_since
        if not debouncer.has_pending:
            return
        if not force and not debouncer.ready(now):
            return
        pending = debouncer.flush()
        if debounce_since is not None:
            log(f"[耗时] 防抖等待 {int((now - debounce_since) * 1000)}ms"
                f"（{len(pending)} 条）。", flush=True)
            debounce_since = None
        if read_suppressor.active(now):
            log("角标消失后抑制已读同步变化"
                f"（丢弃 {len(pending)} 条待推送）。", flush=True)
        else:
            push_events(pending, dry_run=args.dry_run)
    badge_trigger_at: float | None = None
    last_db_sig = db_signature(args.db_glob)
    last_poll = time.monotonic()
    log("监听中…（Ctrl-C 退出）", flush=True)
    while True:
        time.sleep(0.5)
        now = time.monotonic()
        flush_pending(now)

        # Incoming call: badge/session list don't change while
        # ringing, but a small call window appears. Check every
        # loop (0.5s) and relay call immediately, once per window.
        if call_watch:
            win = call_monitor.update(visible_windows())
            if win:
                log(f"来电小窗出现 {win['width']}x{win['height']} "
                    f"@({win['x']},{win['y']})，立即发 call 信号。",
                    flush=True)
                push_events([Event(sender="微信", preview="语音通话",
                                   kind="call")], dry_run=args.dry_run)
        db_changed = False
        if args.db_glob:
            sig = db_signature(args.db_glob)
            db_changed = sig != last_db_sig
            last_db_sig = sig
        # Unread badge: cheap pixel check every loop (0.5s). Badge
        # appearing/growing forces an immediate snapshot instead of
        # waiting for the poll interval.
        if badge_capture is not None and badge_capture.ok and nav:
            red = badge_capture.red_pixels(nav["badge"])
            if red is not None:
                prev_red = badge_monitor.prev
                reason = badge_monitor.update(red, now)
                if prev_red is not None and abs(red - prev_red) >= 2:
                    log(f"角标像素 {prev_red} -> {red}"
                          f"（{red - prev_red:+d}）。", flush=True)
                if reason == "disappear":
                    # Badge gone = already read on the phone: no diff
                    # / double-click / push, and suppress the read-
                    # state sync diff the poll would otherwise relay
                    # seconds later.
                    read_suppressor.start(now)
                    log(f"角标消失（已读），不推送"
                          f"（红色像素 {prev_red} -> {red}）。",
                          flush=True)
                elif reason:
                    if reason == "appear":
                        # Genuine new message: lift read suppression.
                        read_suppressor.clear()
                    badge_triggered = True
                    badge_reason = reason
                    badge_trigger_at = now
                    log(f"角标变化触发差分（原因 {reason}，"
                          f"红色像素 {prev_red} -> {red}）。", flush=True)
        # Poll on interval, or immediately when the message DB changed.
        if not db_changed and not badge_triggered \
                and now - last_poll < args.interval:
            continue
        last_poll = now
        # Never let a detected event wait behind this diff (snapshot
        # ~1.4s, badge double-click +2.5s): send pending first.
        flush_pending(time.monotonic(), force=True)
        _diff_t0 = time.monotonic()
        _was_badge = badge_triggered
        try:
            root, _ = snapshot(args.app)
        except AtspiUnavailable as exc:
            log(f"抓取失败: {exc}", file=sys.stderr, flush=True)
            continue
        if root is None:
            log("微信应用从无障碍总线消失（可能重启中），等待…", flush=True)
            ev = login_monitor.update(now, 0)
            if ev:
                push_login_event(ev, dry_run=args.dry_run)
            continue
        entries = extract_entries(root)
        if badge_watch:
            nav = find_chat_nav(root) or nav
        ev = login_monitor.update(now, len(entries))
        if ev:
            push_login_event(ev, dry_run=args.dry_run)
        if entries or baseline:
            events = merge_entries(baseline, entries)
            if badge_triggered \
                    and not events \
                    and badge_dblclick and nav:
                # Badge changed (appear/grow/shrink: digit shape
                # changes can shrink red area even for new messages)
                # but sender is below the fold (pinned chats):
                # double-click nav icon to jump to the unread
                # conversation, then diff again. Shrink may also be
                # a read elsewhere; diff with no events broadcasts
                # nothing. This may open the conversation and sync
                # read state.
                log("角标变化但可见区无差分，双击导航图标定位未读会话。",
                      flush=True)
                _dbl_t0 = time.monotonic()
                double_click_nav(nav["center"])
                time.sleep(0.5)
                try:
                    root2, _ = snapshot(args.app)
                except AtspiUnavailable:
                    root2 = None
                if root2 is not None:
                    events += merge_entries(
                        baseline, extract_entries(root2))
                log(f"[耗时] 双击定位+再差分 {_ms(_dbl_t0)}ms。", flush=True)
                if not events and badge_reason in ("appear", "grow"):
                    log("双击定位后仍无差分事件，角标出现/增长"
                        "直接唤醒。", flush=True)
                    events = [Event(sender="微信", preview="新消息",
                                    kind="new")]
                elif not events:
                    log("双击定位后仍无差分事件（不做全量滚动）。",
                          flush=True)
                # Restore list to top for the regular poll/scroll.
                center = session_list_center(root)
                if center:
                    _xdotool("mousemove", str(center[0]), str(center[1]),
                             "click", "--repeat", "90",
                             "--delay", "10", "4")
            if scroll_interval > 0 and entries and \
                    now - last_scroll >= scroll_interval:
                last_scroll = now
                try:
                    events += scroll_scan(args.app, baseline)
                except Exception as exc:
                    log(f"滚动扫描失败: {exc}", file=sys.stderr, flush=True)
        else:
            # Weak mode: no session rows extract (e.g. list full of
            # single-line folded rows). Badge double-click must still
            # run here -- requiring entries for it meant badge changes
            # on such accounts never located/relayed the sender.
            texts = collect_texts(root)
            new_texts = diff_texts(prev_texts, texts)
            prev_texts = texts
            events = [Event(sender="微信", preview=t, kind="new")
                      for t in new_texts[:3]]
            if badge_triggered and not events \
                    and badge_dblclick and nav:
                log("角标变化但可见区无差分（弱模式），"
                    "双击导航图标定位未读会话。", flush=True)
                _dbl_t0 = time.monotonic()
                double_click_nav(nav["center"])
                time.sleep(0.5)
                try:
                    root2, _ = snapshot(args.app)
                except AtspiUnavailable:
                    root2 = None
                if root2 is not None:
                    texts2 = collect_texts(root2)
                    new2 = diff_texts(prev_texts, texts2)
                    prev_texts = texts2
                    events = [Event(sender="微信", preview=t,
                                    kind="new") for t in new2[:3]]
                    entries2 = extract_entries(root2)
                    if entries2:
                        events += merge_entries(baseline, entries2)
                log(f"[耗时] 双击定位+再差分 {_ms(_dbl_t0)}ms。",
                    flush=True)
                if not events and badge_reason in ("appear", "grow"):
                    # Badge appeared/grew is a reliable new-message
                    # signal even if the sender can't be read: wake
                    # generically rather than miss it. Shrink alone
                    # may be a read elsewhere, so no generic wake.
                    log("双击定位后仍无差分事件，角标出现/增长"
                        "直接唤醒。", flush=True)
                    events = [Event(sender="微信", preview="新消息",
                                    kind="new")]
                elif not events:
                    log("双击定位后仍无差分事件（不做全量滚动）。",
                        flush=True)
                center = session_list_center(root)
                if center:
                    _xdotool("mousemove", str(center[0]),
                             str(center[1]), "click", "--repeat",
                             "90", "--delay", "10", "4")
        _diff_ms = _ms(_diff_t0)
        if _was_badge or _diff_ms > 1000:
            _src = "角标差分" if _was_badge else "轮询差分"
            _extra = ""
            if _was_badge and badge_trigger_at is not None:
                _extra = (f"，角标触发到差分完成 "
                          f"{int((time.monotonic() - badge_trigger_at) * 1000)}ms")
            log(f"[耗时] {_src} {_diff_ms}ms{_extra}。", flush=True)
        badge_triggered = False
        badge_reason = None
        badge_trigger_at = None
        if events and read_suppressor.active(time.monotonic()):
            # Baseline already updated by merge above, so dropping
            # here won't re-report after the window expires.
            log("角标消失后抑制已读同步变化"
                  f"（{len(events)} 条差分只更新基线，不推送）。",
                  flush=True)
            events = []
        if events:
            _aid, _aname = account_info()
            log(f"检测到变化[{_aname or _aid or 'default'}]:",
                  [e.describe() for e in events], flush=True)
            if any(is_call_event(e) for e in events) or _was_badge:
                # 来电/角标触发等不起防抖（角标差分本身已耗时数秒），
                # 立即推送；待发事件合并一起发，避免重复唤醒
                merged = {e.sender: e for e in debouncer.flush()}
                debounce_since = None
                for e in events:
                    merged[e.sender] = e
                push_events(list(merged.values()), dry_run=args.dry_run)
            else:
                if debounce_since is None:
                    debounce_since = time.monotonic()
                debouncer.add(events, time.monotonic())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("\n已退出。")
