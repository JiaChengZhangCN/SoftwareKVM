# -*- coding: utf-8 -*-
"""EdgeGate：角落死区 / 切换延迟 / 退回撤销，以及 server.on_raw 的接线。"""
import unittest
from unittest import mock

from skvm.edgegate import EdgeGate
from skvm.win32input import WinInput


class TestCorner(unittest.TestCase):
    def test_auto_corners_follow_exit_side(self):
        g = EdgeGate(side="right")
        self.assertEqual(g.corners, frozenset({"top-right", "bottom-right"}))
        g = EdgeGate(side="left")
        self.assertEqual(g.corners, frozenset({"top-left", "bottom-left"}))

    def test_corner_blocks_switch(self):
        g = EdgeGate(side="right", margin=48)
        h = 1080
        self.assertFalse(g.step(1.0, 10, h))       # 顶部死区
        self.assertFalse(g.step(1.0, 1070, h))     # 底部死区
        self.assertTrue(g.step(1.0, 540, h))       # 中间正常走

    def test_margin_boundary(self):
        g = EdgeGate(side="right", margin=48)
        self.assertFalse(g.step(1.0, 47, 1080))
        self.assertTrue(g.step(1.0, 48, 1080))     # 边界外一格就放行
        self.assertTrue(g.step(1.0, 1031, 1080))
        self.assertFalse(g.step(1.0, 1032, 1080))

    def test_margin_zero_disables_dead_zone(self):
        g = EdgeGate(side="right", margin=0)
        self.assertEqual(g.corner_at(0, 1080), None)
        self.assertTrue(g.step(1.0, 0, 1080))

    def test_explicit_corner_list(self):
        g = EdgeGate(side="right", margin=48, corners="top-left")
        # 只锁了左上角，出口边（右侧）的角就不再拦
        self.assertTrue(g.step(1.0, 5, 1080))
        self.assertEqual(g.corners, frozenset({"top-left"}))

    def test_none_corners(self):
        g = EdgeGate(side="right", margin=48, corners="none")
        self.assertEqual(g.corners, frozenset())
        self.assertTrue(g.step(1.0, 5, 1080))


class TestDelay(unittest.TestCase):
    def test_zero_delay_switches_immediately(self):
        g = EdgeGate(delay_ms=0)
        self.assertTrue(g.step(10.0, 500, 1080))

    def test_delay_arms_then_fires(self):
        g = EdgeGate(delay_ms=150)
        self.assertFalse(g.step(10.000, 500, 1080))    # 第一帧只计时
        self.assertTrue(g.armed)
        self.assertFalse(g.step(10.100, 500, 1080))    # 还没到 150ms
        self.assertTrue(g.step(10.150, 500, 1080))     # 到点放行

    def test_retreat_cancels_wait(self):
        g = EdgeGate(delay_ms=150)
        self.assertFalse(g.step(10.0, 500, 1080))
        g.reset()                                      # 鼠标退回安全区
        self.assertFalse(g.armed)
        # 马上再顶回去要重新计时，不能接着上次的时钟
        self.assertFalse(g.step(10.2, 500, 1080))
        self.assertFalse(g.step(10.3, 500, 1080))
        self.assertTrue(g.step(10.36, 500, 1080))

    def test_corner_cancels_wait(self):
        g = EdgeGate(delay_ms=150, side="right", margin=48)
        self.assertFalse(g.step(10.0, 500, 1080))
        self.assertFalse(g.step(10.2, 10, 1080))       # 滑进角落：撤销
        self.assertFalse(g.armed)
        self.assertFalse(g.step(10.3, 500, 1080))      # 出来重新计时
        self.assertTrue(g.step(10.46, 500, 1080))


class TestDescribe(unittest.TestCase):
    def test_describe_reflects_config(self):
        self.assertIn("碰边即切", EdgeGate().describe())
        self.assertIn("150ms", EdgeGate(delay_ms=150).describe())
        self.assertIn("48", EdgeGate().describe())
        self.assertIn("死区关闭", EdgeGate(margin=0).describe())

    def test_bad_values_do_not_raise(self):
        g = EdgeGate(delay_ms="abc", margin="x", corners=123)
        self.assertEqual(g.delay, 0.0)
        self.assertEqual(g.margin, 48)

    def test_block_reason(self):
        g = EdgeGate(delay_ms=150, side="right", margin=48)
        self.assertIn("死区", g.block_reason(10, 1080))
        self.assertIn("150ms", g.block_reason(500, 1080))


class TestServerWiring(unittest.TestCase):
    """确认 server.on_raw 真的走了闸门，而不只是 EdgeGate 自己能过。"""

    def setUp(self):
        from skvm.server import Server
        self.srv = Server({"peer_side": "right", "switch_lock_margin": 48,
                           "switch_lock_corners": "auto", "switch_delay_ms": 0,
                           "sensitivity": 1.0, "hide_local_cursor": False})

        class _Conn:
            alive = True
            sent = []

            def send(self, obj):
                self.sent.append(obj)
                return True

        self.srv.conn = _Conn()
        self.calls = []
        self.srv.switch_to_peer = lambda: self.calls.append("switch")
        self.srv.suppress_raw_until = 0.0

    def _drive(self, dy: int, dx: int = 4):
        """让主机在 (w-1, dy) 处再往右推 dx 像素。"""
        w = self.srv.w
        self.srv.active = "local"
        self.srv.vx, self.srv.vy = w - 1, dy
        # 光标已经贴在右边缘（物理上出不去）→ on_raw 走「累加位移」分支
        self.srv.last_phys = (w - 1, dy)
        with mock.patch.object(WinInput, "cursor_pos", return_value=(w - 1, dy)):
            self.srv.on_raw(dx, 0)

    def test_middle_switches(self):
        self._drive(self.srv.h // 2)
        self.assertEqual(self.calls, ["switch"])

    def test_corner_is_blocked(self):
        self._drive(10)
        self.assertEqual(self.calls, [])
        self.assertLessEqual(self.srv.vx, self.srv.w - 1)   # 夹在边上，不越界

    def test_retreat_disarms(self):
        self.srv.gate = EdgeGate(delay_ms=150, margin=48, side="right")
        self._drive(self.srv.h // 2)
        self.assertTrue(self.srv.gate.armed)
        self.srv.last_phys = (100, 100)
        with mock.patch.object(WinInput, "cursor_pos", return_value=(100, 100)):
            self.srv.on_raw(-4, 0)     # 往左退回安全区
        self.assertFalse(self.srv.gate.armed)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
