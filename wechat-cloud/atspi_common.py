"""Shared logic for the WeChat AT-SPI prototype.

Pure-Python tree model + extraction/diff/verdict logic, deliberately kept
free of any pyatspi import so it can be unit-tested with mock trees on any
machine. probe.py / watcher.py convert live AT-SPI accessibles into Node
objects and then use the functions here.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

# Roles that typically wrap one row of a session/contact list in Qt/GTK apps.
ENTRY_ROLES = {
    "list item", "list-item", "table cell", "table row", "row",
    "tree item", "tree-item",
}
# Roles whose accessible name / text content is user-visible text.
TEXT_ROLES = {
    "label", "static", "text", "entry", "heading", "paragraph",
    "push button", "button", "link", "check box", "radio button",
    "list item", "list-item", "table cell", "cell",
}

_TIME_RE = re.compile(
    r"^(\d{1,2}:\d{2}|昨天|前天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}|刚刚|\d+分钟前"
    r"|Yesterday( \d{1,2}:\d{2})?|Monday|Tuesday|Wednesday|Thursday"
    r"|Friday|Saturday|Sunday)$"
)
# Real Linux WeChat packs unread as "[2]" in the row's accessible name.
_UNREAD_RE = re.compile(r"^(\d{1,3}\+?|99\+|\[\d{1,3}\+?\])$")
# Pin/unpin operations replace the preview with a marker text; that is
# not a new message and must not fire (baseline still updates).
PINNED_MARKERS = {"已置顶", "已取消置顶", "取消置顶", "Pinned", "Unpinned"}
# Sender may carry an unread annotation, e.g. "张三（未读 1）".
_SENDER_UNREAD_RE = re.compile(r"^(.*?)[（(]未读\s*(\d+)\+?[）)]$")
# UI chrome that is not a message preview; filtered out of entry extraction.
_CHROME_TEXTS = {
    "微信", "通讯录", "发现", "我", "搜索", "发送", "文件传输助手",
    "WeChat", "wechat", "最小化", "最大化", "关闭", "设置",
    "Mute Notifications", "消息免打扰",
}


@dataclass
class Node:
    role: str = ""
    name: str = ""
    text: str = ""
    states: list = field(default_factory=list)
    extents: dict | None = None  # {x, y, width, height}
    children: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "name": self.name,
            "text": self.text,
            "states": list(self.states),
            "extents": self.extents,
            "children": [c.to_dict() for c in self.children],
        }

    @staticmethod
    def from_dict(d: dict) -> "Node":
        return Node(
            role=d.get("role", ""), name=d.get("name", ""),
            text=d.get("text", ""), states=list(d.get("states", [])),
            extents=d.get("extents"),
            children=[Node.from_dict(c) for c in d.get("children", [])],
        )


def walk(node: Node, depth: int = 0):
    yield node, depth
    for child in node.children:
        yield from walk(child, depth + 1)


def node_text(node: Node) -> str:
    """Best user-visible text of a single node (name wins over text iface)."""
    for value in (node.name, node.text):
        v = (value or "").strip()
        if v:
            return v
    return ""


def collect_texts(root: Node) -> list[str]:
    """All distinct-order visible texts in the tree."""
    out, seen = [], set()
    for node, _ in walk(root):
        t = node_text(node)
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def redact_text(s: str) -> str:
    """Mask content but keep length + a short hash so diffs stay visible."""
    if not s:
        return s
    digest = hashlib.sha256(s.encode("utf-8")).hexdigest()[:6]
    return f"<len={len(s)} #{digest}>"


def redact_node(node: Node) -> Node:
    return Node(
        role=node.role,
        name=redact_text(node.name) if node.name else "",
        text=redact_text(node.text) if node.text else "",
        states=list(node.states), extents=node.extents,
        children=[redact_node(c) for c in node.children],
    )


# --------------------------------------------------------------------------
# Session-entry extraction
# --------------------------------------------------------------------------

@dataclass
class Entry:
    sender: str
    preview: str
    unread: str = ""
    time: str = ""
    raw: tuple = ()
    # Previews already seen for this sender, tracked by
    # merge_entries. Single-line rows keyed by first token (e.g.
    # several 公众号 rows) collide on one sender with many preview
    # forms alternating each scroll scan; a previously-seen preview
    # returning without an unread increase is UI noise.
    seen_previews: tuple = ()

    def key(self) -> str:
        return self.sender


def _descendant_texts(node: Node, limit: int = 12) -> list[str]:
    texts = []
    for child, _ in walk(node):
        if child is node:
            continue
        t = node_text(child)
        if t and t not in texts:
            texts.append(t)
        if len(texts) >= limit:
            break
    return texts


def _entry_from_texts(texts: list[str]) -> Entry | None:
    """Interpret a row's texts as (sender, preview[, time][, unread])."""
    cleaned = [line.strip() for t in texts if t
               for line in str(t).splitlines() if line.strip()]
    if len(cleaned) < 2:
        return None
    sender = cleaned[0]
    if sender in _CHROME_TEXTS or _TIME_RE.match(sender) or _UNREAD_RE.match(sender):
        return None
    preview, unread, when = "", "", ""
    for t in cleaned[1:]:
        if t in _CHROME_TEXTS or t == sender:
            continue
        if _TIME_RE.match(t) and not when:
            when = t
        elif _UNREAD_RE.match(t) and not unread and len(t) <= 6:
            unread = t.strip("[]")
        elif not preview:
            preview = t
    if not preview and not unread:
        return None
    m = _SENDER_UNREAD_RE.match(sender)
    if m and m.group(1).strip():
        sender = m.group(1).strip()
        unread = unread or m.group(2)
    return Entry(sender=sender, preview=preview, unread=unread,
                 time=when, raw=tuple(cleaned))


def extract_entries(root: Node) -> list[Entry]:
    """Find session-list-like rows in the tree.

    Primary signal: list-item / table-cell / row nodes containing >=2
    descendant texts. Fallback: any container whose own name looks like
    "sender preview" is left to the verdict heuristic instead of guessing.
    Duplicate senders keep the first (topmost = most recent) occurrence.
    """
    # Session-list rows live in the narrow left column (~240x65).
    # Chat-pane message bubbles are also list items (wide, x>=700)
    # and extract as pseudo-entries whose preview forms alternate
    # with the real session row, firing false events every scroll
    # scan. When session-like rows exist, only accept those.
    def _session_like(node: Node) -> bool:
        e = node.extents or {}
        return (e.get("x", 9999) < 700
                and 180 <= e.get("width", 0) <= 340
                and 45 <= e.get("height", 0) <= 90)

    has_session_rows = any(
        node.role.strip().lower() in ENTRY_ROLES and _session_like(node)
        for node, _ in walk(root))
    entries: list[tuple[Entry, bool]] = []  # (entry, single_line_fallback)
    seen: set[str] = set()
    for node, _ in walk(root):
        if node.role.strip().lower() not in ENTRY_ROLES:
            continue
        if has_session_rows and not _session_like(node):
            continue
        texts = _descendant_texts(node)
        if not texts and node_text(node):
            # Real Linux WeChat 4.1.13: session rows are list items
            # (~240x65) whose accessible name packs sender/preview/time
            # separated by newlines, with no child text nodes.
            own = node_text(node)
            parts = [p.strip() for p in own.splitlines() if p.strip()]
            entry = _entry_from_texts(parts) if len(parts) >= 2 else None
            single = entry is None
            # No single-line fallback: rows whose accessible name is
            # one line (folded/official-account rows etc.) collide on
            # their first token and alternate preview forms every
            # scroll scan, firing false wakes. A real conversation
            # with a message carries sender/preview/time lines.
            if entry and entry.sender not in seen:
                seen.add(entry.sender)
                entries.append((entry, single))
            continue
        entry = _entry_from_texts(texts)
        if entry and entry.sender not in seen:
            seen.add(entry.sender)
            entries.append((entry, False))
    # Single-line fallback rows collide on their first token (e.g.
    # many 公众号 rows) and alternate preview forms every scroll
    # scan, firing false wakes. Real session rows carry
    # sender/preview/time as separate lines; when those exist, drop
    # single-line rows. A conversation gaining a message gains a
    # preview line and becomes a normal row again.
    if any(not single for _, single in entries):
        entries = [(e, s) for e, s in entries if not s]
    return [e for e, _ in entries]


# --------------------------------------------------------------------------
# Verdict: does this tree look like it exposes the session list?
# --------------------------------------------------------------------------

def verdict(root: Node) -> dict:
    nodes = list(walk(root))
    texts = collect_texts(root)
    entries = extract_entries(root)
    time_like = [t for t in texts if _TIME_RE.match(t)]
    unread_like = [t for t in texts if _UNREAD_RE.match(t) and len(t) <= 4]
    long_texts = [t for t in texts if len(t) >= 6]

    score = 0
    reasons = []
    if len(nodes) >= 50:
        score += 1
        reasons.append(f"节点数 {len(nodes)}，树不浅")
    if len(texts) >= 20:
        score += 1
        reasons.append(f"可见文本 {len(texts)} 条")
    if entries:
        score += 2
        reasons.append(f"识别出 {len(entries)} 条疑似会话行（发送者+预览）")
    if time_like:
        score += 1
        reasons.append(f"含 {len(time_like)} 个时间样式文本（如会话时间）")
    if unread_like:
        score += 1
        reasons.append(f"含 {len(unread_like)} 个未读数样式文本")
    if long_texts:
        score += 1
        reasons.append(f"含 {len(long_texts)} 条较长文本（可能是消息预览）")

    if not texts:
        level = "empty"
        summary = "无障碍树里没有任何文本：微信没有暴露界面内容，此路不通，需走 OCR 兜底。"
    elif score >= 4 and entries:
        level = "promising"
        summary = "很有希望：树里有疑似会话行，可用 watcher 做差分推送。"
    elif score >= 3:
        level = "partial"
        summary = "部分暴露：有文本但会话行结构不明确，需人工看 dump 调整提取规则。"
    else:
        level = "shallow"
        summary = "树很浅/文本很少：大概率只暴露了窗口框架，接近不可用，建议准备 OCR 兜底。"

    return {
        "level": level, "score": score, "summary": summary,
        "node_count": len(nodes), "text_count": len(texts),
        "entry_count": len(entries),
        "time_like_count": len(time_like),
        "unread_like_count": len(unread_like),
        "reasons": reasons,
        "sample_entries": [
            {"sender": e.sender, "preview": e.preview,
             "unread": e.unread, "time": e.time} for e in entries[:10]
        ],
    }


# --------------------------------------------------------------------------
# Diffing snapshots -> new-message events
# --------------------------------------------------------------------------

@dataclass
class Event:
    sender: str
    preview: str
    unread: str = ""
    kind: str = "changed"  # "new" | "changed"

    def describe(self) -> str:
        badge = f"（未读 {self.unread}）" if self.unread else ""
        return f"{self.sender}{badge}：{self.preview}"


def diff_entries(old: list[Entry], new: list[Entry]) -> list[Event]:
    """Events for senders that are new or whose preview/unread changed.

    Order changes alone (session bumped to top with same preview) do not
    fire, which suppresses most UI noise. A pure time-text change also
    does not fire.
    """
    old_map = {e.sender: e for e in old}
    events = []
    for e in new:
        if e.preview.strip() in PINNED_MARKERS:
            continue
        prev = old_map.get(e.sender)
        if prev is None:
            events.append(Event(e.sender, e.preview, e.unread, "new"))
        elif prev.preview != e.preview or (
            e.unread and prev.unread != e.unread
        ):
            events.append(Event(e.sender, e.preview, e.unread, "changed"))
    return events


def merge_entries(baseline: dict, entries: list[Entry],
                  initial: bool = False) -> list[Event]:
    """Merge one screen of entries into the sender-keyed baseline.

    The session list is virtualized: only visible rows exist in the
    AT-SPI tree, and pinned chats can push new messages below the fold.
    The watcher therefore scrolls and feeds each screen through here.
    Rows merely appearing/disappearing due to scrolling never fire:
    an event needs a preview/unread change vs the baseline, or a
    never-seen sender carrying unread. ``initial`` (first full scan)
    only builds the baseline.
    """
    def _unread_num(v: str) -> int:
        try:
            return int(str(v).strip("[]+"))
        except ValueError:
            return 0

    events = []
    for e in entries:
        prev = baseline.get(e.sender)
        unread_up = bool(prev) and _unread_num(e.unread) > _unread_num(prev.unread)
        # Flip-flop: same sender alternates between preview forms
        # (colliding single-line rows, session row vs another UI
        # area, truncation variants) on every scroll scan. A
        # previously-seen preview returning without an unread
        # increase is UI noise, not a message; keep the baseline
        # stable instead of flipping it back.
        if prev is not None and not initial and not unread_up \
                and e.preview and e.preview in prev.seen_previews \
                and e.preview != prev.preview:
            continue
        seen = list(prev.seen_previews) if prev is not None else []
        if e.preview and e.preview not in seen:
            seen.append(e.preview)
        e.seen_previews = tuple(seen[-64:])
        baseline[e.sender] = e
        if initial or e.preview.strip() in PINNED_MARKERS:
            continue
        if prev is None:
            if e.unread:
                events.append(Event(e.sender, e.preview, e.unread, "new"))
        elif prev.preview.strip() in PINNED_MARKERS:
            # Preview was a pin marker; a real preview now means a
            # message arrived after pinning.
            if e.preview or e.unread:
                events.append(Event(e.sender, e.preview, e.unread, "changed"))
        elif prev.preview != e.preview or unread_up:
            events.append(Event(e.sender, e.preview, e.unread, "changed"))
    return events


def diff_texts(old: list[str], new: list[str]) -> list[str]:
    """Fallback when no entries extract: newly appeared texts.

    Filters clock/unread-only noise. Used only as a weak signal.
    """
    old_set = set(old)
    out = []
    for t in new:
        if t in old_set or t in _CHROME_TEXTS:
            continue
        if _TIME_RE.match(t) or _UNREAD_RE.match(t):
            continue
        out.append(t)
    return out


# --------------------------------------------------------------------------
# Left-nav unread badge (pixel based: AT-SPI exposes the badge only as an
# empty 17x17 filler with no digit text, so the watcher counts red
# pixels in the badge region via X11 instead)
# --------------------------------------------------------------------------

def find_chat_nav(root: Node) -> dict | None:
    """Locate the left-nav chat button (微信) and its badge region.

    Real layout (1280x1600): push button x=1 y=97 w=60 h=36, badge
    filler x=34 y=99 w=17 h=17 (top-right of the icon). Returns
    {center:(x,y), badge:(x,y,w,h)} or None.
    """
    for node, _ in walk(root):
        if node.role.strip().lower() != "push button":
            continue
        if node_text(node) != "微信":
            continue
        e = node.extents or {}
        x, y = e.get("x", 9999), e.get("y", 9999)
        w, h = e.get("width", 0), e.get("height", 0)
        if x < 100 and 30 <= w <= 90 and 24 <= h <= 60:
            return {
                "center": (x + w // 2, y + h // 2),
                # Badge sits top-right of the icon; sample a bit
                # wider than 17px to catch two-digit badges.
                "badge": (x + w - 28, max(0, y - 2), 28, 24),
            }
    return None


def count_red_pixels(data: bytes, bytes_per_line: int,
                     width: int, height: int) -> int:
    """Count badge-red pixels in a 32bpp BGRA X11 image buffer."""
    red = 0
    for row in range(height):
        base = row * bytes_per_line
        for col in range(width):
            o = base + col * 4
            if o + 2 >= len(data):
                return red
            b, g, r = data[o], data[o + 1], data[o + 2]
            if r > 180 and g < 110 and b < 110:
                red += 1
    return red


class BadgeMonitor:
    """Unread-badge red-pixel state machine.

    Returns a trigger reason or None:
    - "appear": badge absent -> present
    - "grow":   red px grew >= CHANGE_MIN while present (digit shape
                changes like 2 -> 3 alter red area by only a few px,
                so the threshold is deliberately small)
    - "shrink": red px shrank >= CHANGE_MIN but badge still present
                (a new message whose digit shape has less red area,
                e.g. 9 -> 10). Caller diff-checks immediately and,
                if no events, double-click locates like grow.
    - "disappear": badge present -> absent (red px below PRESENT_MIN,
                typically 0): already read on the phone. Caller only
                logs it; no diff, no double-click, no push.
    First sample is baseline, never fires. A short cooldown after
    firing coalesces badge animation frames into one trigger.
    """

    PRESENT_MIN = 20   # red px for a one-digit badge (~17x17 disc)
    CHANGE_MIN = 2     # any real change fires; only +-1 render noise ignored
    COOLDOWN_SEC = 2.0

    def __init__(self):
        self.prev: int | None = None
        self._last_fire: float | None = None

    def update(self, red: int, now: float | None = None) -> str | None:
        prev, self.prev = self.prev, red
        if prev is None:
            return None
        if prev < self.PRESENT_MIN <= red:
            reason = "appear"
        elif prev >= self.PRESENT_MIN > red:
            # Badge gone (read on phone): report but never push, and
            # don't consume the trigger cooldown.
            return "disappear"
        elif red >= self.PRESENT_MIN and red - prev >= self.CHANGE_MIN:
            reason = "grow"
        elif red >= self.PRESENT_MIN and prev - red >= self.CHANGE_MIN:
            reason = "shrink"
        else:
            return None
        if now is not None and self._last_fire is not None \
                and now - self._last_fire < self.COOLDOWN_SEC:
            return None
        self._last_fire = now
        return reason


class ReadSyncSuppressor:
    """Suppress diff events right after the unread badge disappears.

    Badge -> 0 means the user already read on the phone; the read
    state then syncs into the container session list seconds later,
    and the regular poll diff sees unread/preview changes and would
    push anyway, bypassing the disappear no-push rule. For a short
    window after disappear, diff events only update the baseline
    (merge already ran) and are not relayed. A badge reappearing
    (genuine new message) clears the window immediately. Muted
    chats never raise the badge, so they never enter this path.
    window<=0 disables suppression.
    """

    def __init__(self, window: float = 10.0):
        self.window = window
        self._until: float | None = None

    def start(self, now: float) -> None:
        if self.window > 0:
            self._until = now + self.window

    def clear(self) -> None:
        self._until = None

    def active(self, now: float) -> bool:
        if self._until is None:
            return False
        if now >= self._until:
            self._until = None
            return False
        return True


def parse_wmctrl(output: str) -> list[dict]:
    """Parse `wmctrl -lG` lines: id desktop x y w h host title..."""
    windows = []
    for line in output.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        try:
            windows.append({
                "id": parts[0], "x": int(parts[2]), "y": int(parts[3]),
                "width": int(parts[4]), "height": int(parts[5]),
                "title": parts[7] if len(parts) > 7 else "",
            })
        except ValueError:
            continue
    return windows


def is_call_window(width: int, height: int) -> bool:
    """Incoming-call popup size (measured 313x110). The main window
    is full-screen, the login window ~280x380, settings/image
    previews are larger; a short wide strip is the call banner."""
    return 200 <= width <= 500 and 80 <= height <= 300


class CallWindowMonitor:
    """Fire once when a new call-sized window appears.

    Badge/session list don't change while ringing, but WeChat shows
    a small incoming-call window. First sample is baseline (a popup
    already open at watcher start doesn't fire); a window that
    disappears is forgotten, so the next call fires again.
    """

    def __init__(self):
        self._seen: set[str] | None = None

    def update(self, windows: list[dict]) -> dict | None:
        ids = {w["id"] for w in windows}
        if self._seen is None:
            self._seen = ids
            return None
        new = [w for w in windows if w["id"] not in self._seen]
        self._seen = ids
        for w in new:
            if is_call_window(w["width"], w["height"]):
                return w
        return None


class Debouncer:
    """Coalesce bursts: emit pending events after `quiet` seconds of calm,
    at most `max_wait` after the first pending event. Pure logic, clock
    injected for tests."""

    def __init__(self, quiet: float = 1.0, max_wait: float = 2.0):
        self.quiet = quiet
        self.max_wait = max_wait
        self._pending: dict[str, Event] = {}
        self._first_at: float | None = None
        self._last_at: float | None = None

    def add(self, events: list[Event], now: float) -> None:
        if not events:
            return
        if self._first_at is None:
            self._first_at = now
        self._last_at = now
        for e in events:  # latest per sender wins
            self._pending[e.sender] = e

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def ready(self, now: float) -> bool:
        if not self._pending:
            return False
        last = self._last_at if self._last_at is not None else now
        first = self._first_at if self._first_at is not None else now
        return now - last >= self.quiet or now - first >= self.max_wait

    def flush(self) -> list[Event]:
        out = list(self._pending.values())
        self._pending.clear()
        self._first_at = self._last_at = None
        return out
