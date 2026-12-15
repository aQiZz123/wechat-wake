"""Live AT-SPI access via pyatspi. Imported lazily by probe/watcher so the
pure logic in atspi_common stays testable without pyatspi installed."""
from __future__ import annotations

import os
import re

from atspi_common import Node

INSTALL_HINT = (
    "找不到 pyatspi。请在微信容器里先运行 setup-in-container.sh，"
    "或手动安装：apt-get update && apt-get install -y "
    "at-spi2-core python3-pyatspi dbus-x11\n"
    "注意：probe/watcher 必须和微信在同一个容器、同一个用户、"
    "同一个 DBUS_SESSION_BUS_ADDRESS 和 DISPLAY 下运行。"
)


class AtspiUnavailable(RuntimeError):
    pass


def load_pyatspi():
    try:
        import pyatspi  # noqa: F401
    except ImportError as exc:
        raise AtspiUnavailable(INSTALL_HINT) from exc
    return pyatspi


def _state_names(pyatspi, acc) -> list[str]:
    try:
        states = acc.getState().getStates()
    except Exception:
        return []
    names = []
    for s in states:
        try:
            names.append(pyatspi.stateToString(s))
        except Exception:
            names.append(str(s))
    return names


def _acc_text(acc) -> str:
    try:
        text_iface = acc.queryText()
        count = text_iface.characterCount
        if count and count > 0:
            return (text_iface.getText(0, min(count, 2000)) or "").strip()
    except Exception:
        pass
    return ""


def _acc_extents(pyatspi, acc):
    try:
        comp = acc.queryComponent()
        ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
        return {"x": ext.x, "y": ext.y, "width": ext.width, "height": ext.height}
    except Exception:
        return None


def to_node(pyatspi, acc, max_depth: int = 40, max_nodes: int = 20000,
            _depth: int = 0, _counter: list | None = None) -> Node:
    if _counter is None:
        _counter = [0]
    _counter[0] += 1
    try:
        role = acc.getRoleName() or ""
    except Exception:
        role = ""
    try:
        name = (acc.name or "").strip()
    except Exception:
        name = ""
    node = Node(
        role=role, name=name, text=_acc_text(acc),
        states=_state_names(pyatspi, acc),
        extents=_acc_extents(pyatspi, acc),
    )
    if _depth >= max_depth or _counter[0] >= max_nodes:
        return node
    try:
        count = acc.childCount
    except Exception:
        count = 0
    for i in range(count or 0):
        try:
            child = acc.getChildAtIndex(i)
        except Exception:
            child = None
        if child is not None:
            node.children.append(
                to_node(pyatspi, child, max_depth, max_nodes, _depth + 1, _counter)
            )
    return node


def list_applications(pyatspi) -> list:
    """All applications registered on the AT-SPI desktop."""
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception as exc:
        raise AtspiUnavailable(
            "连不上 AT-SPI 注册表。确认 at-spi-bus-launcher 已启动、"
            "DBUS_SESSION_BUS_ADDRESS 与微信进程一致、"
            "且微信是以 QT_ACCESSIBILITY=1 启动的。原始错误：" + str(exc)
        ) from exc
    apps = []
    for i in range(desktop.childCount or 0):
        try:
            app = desktop.getChildAtIndex(i)
        except Exception:
            app = None
        if app is not None:
            apps.append(app)
    return apps


def app_label(app) -> str:
    try:
        return (app.name or "").strip()
    except Exception:
        return ""


def find_wechat(pyatspi, pattern: str = r"wechat|微信"):
    """Return (app_accessible, [all app names]) or (None, names)."""
    apps = list_applications(pyatspi)
    names = [app_label(a) for a in apps]
    rx = re.compile(pattern, re.IGNORECASE)
    for app, name in zip(apps, names):
        if rx.search(name):
            return app, names
    return None, names


def snapshot(pattern: str = r"wechat|微信") -> tuple[Node | None, list[str]]:
    """One full tree snapshot of the WeChat app, or (None, app names)."""
    pyatspi = load_pyatspi()
    app, names = find_wechat(pyatspi, pattern)
    if app is None:
        return None, names
    return to_node(pyatspi, app), names


def env_report() -> dict:
    return {
        "DISPLAY": os.environ.get("DISPLAY", ""),
        "DBUS_SESSION_BUS_ADDRESS": os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""),
        "QT_ACCESSIBILITY": os.environ.get("QT_ACCESSIBILITY", ""),
        "NO_AT_BRIDGE": os.environ.get("NO_AT_BRIDGE", ""),
        "USER": os.environ.get("USER", ""),
    }
