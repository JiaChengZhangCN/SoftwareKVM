# -*- coding: utf-8 -*-
"""屏幕标定（纵向对齐）：纯映射 + server 接线（切屏落点与漫游同一套映射）。"""
import unittest

from skvm.calibrate import ScreenAlign, parse_align_mode
from skvm.server import Server
from skvm.win32input import WinInput


class _Conn:
    alive = True

    def __init__(self):
        self.sent = []

    def send(self, o):
        self.sent.append(o)
        return True


def sign(v: int) -> int:
    return (v > 0) - (v < 0)


class TestStretch(unittest.TestCase):
    def test_top_bottom_align_exactly(self):
        # 主机 1440，副机（笔记本 16:10）1600：顶→顶、底→底
        a = ScreenAlign(1440, 1600, "stretch")
        self.assertEqual(a.to_peer(0), 0)
        self.assertEqual(a.to_peer(1439), 1599)
        self.assertEqual(a.to_local(0), 0)
        self.assertEqual(a.to_local(1599), 1439)

    def test_middle_keeps_relative_position(self):
        a = ScreenAlign(1440, 1600, "stretch")
        self.assertEqual(a.to_peer(720), 800)       # 720/1439 ≈ 800/1599
        self.assertAlmostEqual(a.to_peer(720) / 1599, 720 / 1439, places=3)

    def test_shorter_peer_still_reaches_bottom(self):
        a = ScreenAlign(2160, 1440, "stretch")
        self.assertEqual(a.to_peer(0), 0)
        self.assertEqual(a.to_peer(2159), 1439)
        self.assertEqual(a.to_peer(1080), 720)

    def test_same_height_is_identity(self):
        a = ScreenAlign(1440, 1440, "stretch")
        for y in (0, 1, 500, 1438, 1439):
            self.assertEqual(a.to_peer(y), y)
            self.assertEqual(a.to_local(y), y)
        self.assertEqual(a.gain, 1.0)

    def test_monotonic_and_in_range(self):
        for h, ph in ((1440, 1600), (2160, 1440), (1080, 1080), (768, 2160)):
            a = ScreenAlign(h, ph, "stretch")
            ys = [a.to_peer(y) for y in range(h)]
            self.assertEqual(ys[0], 0)
            self.assertEqual(ys[-1], ph - 1)
            self.assertTrue(all(0 <= y < ph for y in ys))
            self.assertTrue(all(b >= a for a, b in zip(ys, ys[1:])), "映射必须单调")

    def test_roundtrip_within_one_pixel(self):
        a = ScreenAlign(1440, 1600, "stretch")
        for y in range(0, 1440, 7):
            back = a.to_local(a.to_peer(y))
            self.assertLessEqual(abs(back - y), 1)

    def test_gain_reports_vertical_ratio(self):
        a = ScreenAlign(1440, 1600, "stretch")
        self.assertAlmostEqual(a.gain, 1599 / 1439, places=6)

    def test_describe_mentions_alignment(self):
        d = ScreenAlign(1440, 1600, "stretch").describe()
        self.assertIn("顶→顶", d)
        self.assertIn("1440", d)
        self.assertIn("1600", d)
        self.assertIn("1.111", d)


class TestOtherModes(unittest.TestCase):
    def test_center_aligns_middle_bands(self):
        a = ScreenAlign(1440, 1600, "center")
        self.assertEqual(a.to_peer(0), 80)
        self.assertEqual(a.to_peer(1439), 1519)
        self.assertEqual(a.to_local(80), 0)
        self.assertEqual(a.gain, 1.0)
        self.assertIn("居中", a.describe())

    def test_top_is_one_to_one(self):
        a = ScreenAlign(1080, 1440, "top")
        self.assertEqual(a.to_peer(0), 0)
        self.assertEqual(a.to_peer(1079), 1079)       # 不缩放
        self.assertEqual(a.to_peer(5000), 1439)        # 越界夹住
        self.assertEqual(a.to_local(1079), 1079)

    def test_bottom_aligns_lower_edges(self):
        a = ScreenAlign(1440, 1600, "bottom")
        self.assertEqual(a.to_peer(0), 160)
        self.assertEqual(a.to_peer(1439), 1599)
        self.assertEqual(a.to_local(1599), 1439)
        self.assertEqual(a.to_local(0), 0)

    def test_parse_aliases_and_invalid(self):
        self.assertEqual(parse_align_mode(None), "stretch")
        self.assertEqual(parse_align_mode(True), "stretch")
        self.assertEqual(parse_align_mode(False), "top")
        self.assertEqual(parse_align_mode("CENTER"), "center")
        self.assertEqual(parse_align_mode("bottom"), "bottom")
        self.assertEqual(parse_align_mode("1:1"), "top")
        self.assertEqual(parse_align_mode("瞎写"), "stretch")

    def test_degenerate_sizes_do_not_raise(self):
        for h, ph in ((0, 0), (1, 1), (1, 1600), (1600, 1)):
            a = ScreenAlign(h, ph, "stretch")
            self.assertEqual(a.to_peer(0), 0)
            self.assertEqual(a.to_peer(10), 0)
            self.assertIsInstance(a.describe(), str)


class TestServerWiring(unittest.TestCase):
    """切屏 abs 与在副机里移动的 mov 必须走同一个映射；回主机保留纵向位置。"""

    def _srv(self, mode="stretch"):
        srv = Server({"peer_side": "right", "hide_local_cursor": False,
                      "sensitivity": 1.0, "match_system_accel": False,
                      "vertical_align": mode})
        srv._set_peer_size(1600, 900)
        srv.conn = _Conn()
        srv.peer_proto = 2
        srv.suppress_raw_until = 0.0
        return srv

    def test_switch_abs_top_and_bottom(self):
        srv = self._srv()
        srv.active = "local"
        srv.vy = 0
        srv.switch_to_peer()
        self.assertEqual(srv.conn.sent[0], {"t": "abs", "x": 0, "y": 0})
        srv.active = "local"
        srv.vy = srv.h - 1
        srv.switch_to_peer()
        abs_msgs = [m for m in srv.conn.sent if m["t"] == "abs"]
        self.assertEqual(abs_msgs[-1]["y"], 899)

    def test_mov_uses_same_mapping_as_switch(self):
        srv = self._srv()
        srv.active = "local"
        srv.vx, srv.vy = srv.w - 1, 300
        srv.switch_to_peer()
        abs_y = [m for m in srv.conn.sent if m["t"] == "abs"][-1]["y"]
        srv.conn.sent.clear()
        srv.on_raw(2, 0)                    # 刚过屏横移 2px，纵向不动
        mov = [m for m in srv.conn.sent if m["t"] == "mov"][-1]
        self.assertEqual(mov["y"], abs_y, "切屏落点与后续 mov 的 y 不一致（会跳一截）")
        self.assertEqual(mov["y"], srv.align.to_peer(300))

    def test_peer_vertical_motion_reaches_edges(self):
        srv = self._srv("stretch")
        srv.active = "peer"
        srv.vx, srv.vy = srv.w + 10, srv.h - 1
        srv.on_raw(1, 0)
        mov = [m for m in srv.conn.sent if m["t"] == "mov"][-1]
        self.assertEqual(mov["y"], 899)      # 主机最底 -> 副机最底
        srv.vy = 0
        srv.conn.sent.clear()
        srv.on_raw(1, 0)
        mov = [m for m in srv.conn.sent if m["t"] == "mov"][-1]
        self.assertEqual(mov["y"], 0)

    def test_return_to_local_keeps_virtual_y(self):
        srv = self._srv()
        srv.active = "peer"
        srv.vx, srv.vy = srv.w + 1, 720
        warped = []
        real = WinInput.warp_cursor
        WinInput.warp_cursor = staticmethod(lambda x, y, magic=False: warped.append((x, y)))
        try:
            srv.on_raw(-5, 0)                # 推回主机
        finally:
            WinInput.warp_cursor = real
        self.assertEqual(srv.active, "local")
        self.assertEqual(warped[-1][1], 720)
        self.assertEqual(srv.vy, 720)

    def test_hello_rebuilds_alignment_for_peer_size(self):
        srv = Server({"peer_side": "right", "secret": "s",
                      "hide_local_cursor": False})
        srv.conn = _Conn()
        self.assertNotEqual(srv.align.ph, 900)
        srv._on_msg({"t": "hello", "secret": "s", "w": 1600, "h": 900, "proto": 2})
        self.assertEqual((srv.pw, srv.ph), (1600, 900))
        self.assertEqual(srv.align.ph, 900)
        self.assertEqual(srv.align.to_peer(srv.h - 1), 899)
        self.assertTrue(any(m.get("t") == "hello_ack" for m in srv.conn.sent))


if __name__ == "__main__":
    unittest.main()
