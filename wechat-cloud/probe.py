#!/usr/bin/env python3
"""Probe: dump Linux WeChat's AT-SPI accessibility tree and judge whether
the session list (sender + preview + unread) is exposed.

Usage (inside the WeChat container, same user/session as WeChat):
    python3 probe.py                 # writes probe-tree.json / probe-tree.txt
    python3 probe.py --redact        # mask all message text before sharing
    python3 probe.py --list-apps     # just show apps on the AT-SPI bus
"""
from __future__ import annotations

import argparse
import json
import sys

from atspi_common import Node, redact_node, verdict, walk
from atspi_live import AtspiUnavailable, env_report, load_pyatspi, snapshot


def render_txt(root: Node) -> str:
    lines = []
    for node, depth in walk(root):
        parts = [node.role or "?"]
        if node.name:
            parts.append(f"name={node.name!r}")
        if node.text and node.text != node.name:
            parts.append(f"text={node.text!r}")
        if node.extents:
            e = node.extents
            parts.append(f"[{e['x']},{e['y']} {e['width']}x{e['height']}]")
        if node.states:
            parts.append("{" + ",".join(node.states) + "}")
        lines.append("  " * depth + " ".join(parts))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="微信 AT-SPI 无障碍树探针")
    ap.add_argument("--app", default=r"wechat|微信",
                    help="匹配应用名的正则（默认 wechat|微信）")
    ap.add_argument("--redact", action="store_true",
                    help="把所有文本替换为长度+哈希，方便安全地发给别人看")
    ap.add_argument("--list-apps", action="store_true",
                    help="只列出 AT-SPI 总线上的应用")
    ap.add_argument("--out-prefix", default="probe-tree",
                    help="输出文件前缀（默认 probe-tree）")
    args = ap.parse_args()

    print("环境:", json.dumps(env_report(), ensure_ascii=False))
    try:
        load_pyatspi()
        root, app_names = snapshot(args.app)
    except AtspiUnavailable as exc:
        print("错误:", exc, file=sys.stderr)
        return 2

    print("AT-SPI 总线上的应用:", app_names or "（空）")
    if args.list_apps:
        return 0
    if root is None:
        print(
            "没找到微信应用。常见原因：\n"
            "1) 微信不是以 QT_ACCESSIBILITY=1 启动的（无障碍必须在应用启动时开启，"
            "请按 README 重启微信）；\n"
            "2) probe 和微信不在同一个 DBUS_SESSION_BUS_ADDRESS / DISPLAY / 用户下；\n"
            "3) at-spi-bus-launcher 没启动（先跑 setup-in-container.sh）。",
            file=sys.stderr,
        )
        return 3

    result = verdict(root)
    out_root = redact_node(root) if args.redact else root
    if args.redact:
        result = dict(result)
        result["sample_entries"] = [
            {k: (v if k in ("unread", "time") else f"<len={len(str(v))}>")
             for k, v in e.items()}
            for e in result["sample_entries"]
        ]

    json_path = f"{args.out_prefix}.json"
    txt_path = f"{args.out_prefix}.txt"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"verdict": result, "tree": out_root.to_dict()},
                  f, ensure_ascii=False, indent=1)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(render_txt(out_root))

    print(f"\n=== 判定：{result['level']}（score={result['score']}）===")
    print(result["summary"])
    for reason in result["reasons"]:
        print(" -", reason)
    if result["sample_entries"]:
        print("疑似会话行示例:")
        for e in result["sample_entries"]:
            print(f"  {e['sender']} | {e['preview']} | 未读={e['unread']} 时间={e['time']}")
    print(f"\n已写出 {json_path} 和 {txt_path}"
          + ("（已脱敏）" if args.redact else "（未脱敏，含聊天文本，勿外发；分享请加 --redact 重跑）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
