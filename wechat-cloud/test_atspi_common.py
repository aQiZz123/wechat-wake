#!/usr/bin/env python3
"""Unit tests for session extraction / merge (scroll false-positive fix)."""
import unittest

from atspi_common import (BadgeMonitor, CallWindowMonitor, Debouncer,
                          Entry, Event, Node, ReadSyncSuppressor,
                          count_red_pixels, extract_entries, find_chat_nav,
                          is_call_window, merge_entries, parse_wmctrl)


def row(name, x=235, y=145, w=240, h=65):
    return Node(role="list item", name=name,
                extents={"x": x, "y": y, "width": w, "height": h})


class ExtractTest(unittest.TestCase):
    def test_chat_bubbles_excluded_when_session_rows_exist(self):
        root = Node(role="frame", children=[
            row("张三\n你好\n16:02"),
            # Chat-pane bubble: wide, right side, same sender other form
            row("张三\n另一形态预览123456789", x=475, y=240, w=578, h=57),
            row("李四\n在吗\n15:00", y=210),
        ])
        ents = extract_entries(root)
        self.assertEqual([e.sender for e in ents], ["张三", "李四"])
        self.assertEqual(ents[0].preview, "你好")

    def test_single_line_rows_dropped_when_normal_rows_exist(self):
        root = Node(role="frame", children=[
            row("张三\n你好\n16:02"),
            row("公众号 标题A123456789", y=210),
            row("公众号 标题B987654321", y=275),
        ])
        ents = extract_entries(root)
        self.assertEqual([e.sender for e in ents], ["张三"])

    def test_single_line_only_rows_ignored(self):
        root = Node(role="frame", children=[
            row("公众号 标题A123456789"),
            row("公众号 标题B987654321", y=210),
        ])
        self.assertEqual(extract_entries(root), [])


class MergeTest(unittest.TestCase):
    def test_ab_flip_flop_suppressed(self):
        base = {}
        merge_entries(base, [Entry("张三", "形态A123456789")], initial=True)
        # First change to B fires once (could be real), then A/B/A/B
        # alternation every scroll scan must not keep firing.
        ev = merge_entries(base, [Entry("张三", "形态B987654321")])
        self.assertEqual(len(ev), 1)
        for form in ("形态A123456789", "形态B987654321",
                     "形态A123456789", "形态B987654321"):
            self.assertEqual(merge_entries(base, [Entry("张三", form)]), [])

    def test_multi_form_collision_suppressed(self):
        # Several single-line rows collide on one sender token
        # (e.g. 公众号 rows) with many preview forms.
        base = {}
        merge_entries(base, [Entry("公众号", "标题A")], initial=True)
        for form in ("标题B", "标题C", "标题D"):
            merge_entries(base, [Entry("公众号", form)])
        for form in ("标题A", "标题B", "标题C", "标题D", "标题A"):
            self.assertEqual(
                merge_entries(base, [Entry("公众号", form)]), [])
        # A genuinely new form still fires.
        self.assertEqual(
            len(merge_entries(base, [Entry("公众号", "标题E")])), 1)

    def test_flip_flop_with_unread_increase_fires(self):
        base = {}
        merge_entries(base, [Entry("张三", "A", unread="1")], initial=True)
        merge_entries(base, [Entry("张三", "B", unread="1")])
        ev = merge_entries(base, [Entry("张三", "A", unread="2")])
        self.assertEqual(len(ev), 1)

    def test_unread_decrease_no_fire(self):
        base = {}
        merge_entries(base, [Entry("张三", "你好", unread="3")], initial=True)
        self.assertEqual(
            merge_entries(base, [Entry("张三", "你好", unread="1")]), [])
        self.assertEqual(
            merge_entries(base, [Entry("张三", "你好", unread="")]), [])

    def test_real_new_preview_fires(self):
        base = {}
        merge_entries(base, [Entry("张三", "旧消息")], initial=True)
        ev = merge_entries(base, [Entry("张三", "新消息")])
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0].preview, "新消息")


class BadgeTest(unittest.TestCase):
    def test_find_chat_nav(self):
        root = Node(role="frame", children=[
            Node(role="push button", name="微信",
                 extents={"x": 1, "y": 97, "width": 60, "height": 36}),
            Node(role="push button", name="通讯录",
                 extents={"x": 1, "y": 145, "width": 60, "height": 36}),
        ])
        nav = find_chat_nav(root)
        self.assertEqual(nav["center"], (31, 115))
        x, y, w, h = nav["badge"]
        self.assertTrue(30 <= x <= 40 and 90 <= y <= 100)

    def test_find_chat_nav_missing(self):
        self.assertIsNone(find_chat_nav(Node(role="frame")))

    def test_count_red_pixels(self):
        # 2x2 BGRA: red, green, white, dark red
        data = bytes([0, 0, 255, 0, 0, 200, 0, 0,
                      255, 255, 255, 0, 0, 50, 200, 0])
        self.assertEqual(count_red_pixels(data, 8, 2, 2), 2)

    def test_badge_monitor(self):
        m = BadgeMonitor()
        self.assertIsNone(m.update(0, 0.0))        # baseline
        self.assertIsNone(m.update(0, 0.5))
        self.assertEqual(m.update(120, 1.0), "appear")
        self.assertIsNone(m.update(121, 4.0))      # +-1 render noise
        self.assertEqual(m.update(123, 5.0), "grow")   # any change >= 2
        self.assertEqual(m.update(121, 8.0), "shrink") # shrink >= 2 too
        self.assertEqual(m.update(120, 9.5), None)     # -1 noise after cooldown base
        self.assertEqual(m.update(0, 11.0), "disappear")  # read: no push
        self.assertEqual(m.update(141, 14.0), "appear")
        self.assertEqual(m.update(130, 17.0), "shrink")   # still present
        self.assertEqual(m.update(19, 20.0), "disappear") # below PRESENT_MIN
        self.assertIsNone(m.update(0, 23.0))

    def test_read_sync_suppressor(self):
        s = ReadSyncSuppressor(window=10.0)
        self.assertFalse(s.active(0.0))
        s.start(100.0)                 # badge disappeared at t=100
        self.assertTrue(s.active(100.0))
        self.assertTrue(s.active(109.9))   # read-sync diff suppressed
        self.assertFalse(s.active(110.0))  # window expired
        self.assertFalse(s.active(120.0))
        s.start(200.0)
        s.clear()                      # badge reappeared: real message
        self.assertFalse(s.active(201.0))
        off = ReadSyncSuppressor(window=0)
        off.start(0.0)
        self.assertFalse(off.active(0.0))  # disabled

    def test_badge_monitor_cooldown(self):
        m = BadgeMonitor()
        m.update(100, 0.0)
        self.assertEqual(m.update(110, 1.0), "grow")
        self.assertIsNone(m.update(120, 1.5))  # animation frame, coalesced
        self.assertEqual(m.update(130, 4.0), "grow")


class DebouncerTest(unittest.TestCase):
    def test_max_wait_caps_latency(self):
        d = Debouncer(quiet=1.0, max_wait=2.0)
        d.add([Event(sender="张三", preview="a")], 0.0)
        self.assertTrue(d.has_pending)
        self.assertFalse(d.ready(0.5))
        d.add([Event(sender="李四", preview="b")], 1.5)  # resets quiet
        self.assertFalse(d.ready(2.4 - 0.5))
        self.assertTrue(d.ready(2.0))  # max_wait from first event wins
        self.assertEqual(len(d.flush()), 2)
        self.assertFalse(d.has_pending)


class CallWindowTest(unittest.TestCase):
    def test_parse_and_size(self):
        wins = parse_wmctrl(
            "0x01000031  0 0 0 1280 1600 host 微信\n"
            "0x01000099  0 957 1489 313 110 host 微信\n")
        self.assertEqual(len(wins), 2)
        self.assertFalse(is_call_window(1280, 1600))   # main
        self.assertFalse(is_call_window(280, 380))     # login
        self.assertTrue(is_call_window(313, 110))      # call popup

    def test_fires_once_per_window(self):
        main = [{"id": "1", "x": 0, "y": 0, "width": 1280,
                 "height": 1600, "title": "微信"}]
        call = {"id": "2", "x": 957, "y": 1489, "width": 313,
                "height": 110, "title": "微信"}
        m = CallWindowMonitor()
        self.assertIsNone(m.update(main))          # baseline
        self.assertEqual(m.update(main + [call])["id"], "2")
        self.assertIsNone(m.update(main + [call]))  # same window once
        self.assertIsNone(m.update(main))           # hangup, reset
        self.assertEqual(m.update(main + [call])["id"], "2")  # next call


if __name__ == "__main__":
    unittest.main()
