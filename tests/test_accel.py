# -*- coding: utf-8 -*-
"""PointerAccel：Windows 指针弹道复刻（EPP 曲线 / 档位 / 余数）与 server 接线。"""
import unittest

from skvm.accel import DEFAULT_CURVE_X, DEFAULT_CURVE_Y, PointerAccel


def sign(v: int) -> int:
    return (v > 0) - (v < 0)


def _gain(dx: int, n: int = 200, accel: PointerAccel | None = None) -> float:
    a = accel or PointerAccel.from_system()
    total = 0
    for _ in range(n):
        ox, _ = a.apply(dx, 0)
        total += ox
    return total / float(n * dx)


class TestCurve(unittest.TestCase):
    def test_epp_slow_finer_fast_accelerates(self):
        # EPP 开：慢速被压细（提高精度），快速放大；中速接近 1:1
        slow = _gain(1)
        mid = _gain(8)
        fast = _gain(64)
        self.assertLess(slow, 0.7)
        self.assertLess(slow, mid)
        self.assertAlmostEqual(mid, 1.0, delta=0.15)
        self.assertGreater(fast, 1.2)

    def test_zero_stays_zero(self):
        a = PointerAccel()
        self.assertEqual(a.apply(0, 0), (0, 0))
        self.assertEqual(a.apply(0, 0), (0, 0))

    def test_symmetry_between_axes(self):
        a, b = PointerAccel(), PointerAccel()
        for _ in range(5):
            ox, _ = a.apply(7, 0)
            _, py = b.apply(0, 7)
        self.assertEqual(ox, py)                # X 轴位移与 Y 轴位移对称

    def test_negative_direction_symmetric(self):
        a, b = PointerAccel(), PointerAccel()
        sa, sb = 0, 0
        for _ in range(20):
            sa += a.apply(9, -3)[0]
            sb += b.apply(-9, 3)[0]
        self.assertEqual(abs(sa), abs(sb))      # 反向移动 |位移| 相同
        self.assertEqual(sign(sa), -sign(sb))

    def test_huge_speed_is_clamped_to_last_segment(self):
        a = PointerAccel()
        self.assertEqual(len(a.x), 5)
        ox, _ = a.apply(100000, 0)
        self.assertGreater(ox, 100000)          # 加速过；没崩、没 IndexError

    def test_short_curve_falls_back_to_defaults(self):
        a = PointerAccel(curve_x=(1, 2, 3), curve_y=(1, 2, 3))
        self.assertEqual(a.curve_x, DEFAULT_CURVE_X)
        self.assertEqual(a.curve_y, DEFAULT_CURVE_Y)


class TestLinear(unittest.TestCase):
    def test_epp_off_default_slider_is_identity(self):
        a = PointerAccel(10, False, 96)
        for d in (1, 5, 50, 300):
            self.assertEqual(a.apply(d, -d), (d, -d))

    def test_epp_off_slider_20_is_3_5x(self):
        a = PointerAccel(20, False, 96)
        self.assertEqual(a.apply(10, 0), (35, 0))

    def test_epp_off_remainder_carries(self):
        # factor=896 (3.5x)：1px 一包 → 3,4,3,4 交替，4 包累计 14
        a = PointerAccel(20, False, 96)
        got = [a.apply(1, 0)[0] for _ in range(4)]
        self.assertEqual(got, [3, 4, 3, 4])
        self.assertEqual(sum(got), 14)

    def test_epp_off_slider_1(self):
        a = PointerAccel(1, False, 96)
        total = 0
        for _ in range(3200):                   # 1/32x，累计 100
            total += a.apply(1, 0)[0]
        self.assertEqual(total, 100)


class TestFromSystem(unittest.TestCase):
    def test_reads_valid_settings(self):
        a = PointerAccel.from_system()
        self.assertTrue(1 <= a.sensitivity <= 20)
        self.assertIsInstance(a.epp, bool)
        self.assertTrue(a.dpi >= 48)
        self.assertIn("sensitivity", a.describe().replace("档位", "sensitivity"))

    def test_describe_mentions_epp_state(self):
        on = PointerAccel(10, True, 96).describe()
        off = PointerAccel(10, False, 96).describe()
        self.assertIn("EPP 开", on)
        self.assertIn("EPP 关", off)


class TestServerAccelWiring(unittest.TestCase):
    """确认 server.on_raw 真的先把 raw 位移过一遍加速，再累加虚拟坐标。"""

    def _srv(self):
        from skvm.server import Server

        srv = Server({"peer_side": "left", "hide_local_cursor": False,
                      "sensitivity": 1.0, "match_system_accel": True})

        class _Conn:
            alive = True

            def __init__(self):
                self.sent = []

            def send(self, o):
                self.sent.append(o)
                return True

        srv.conn = _Conn()
        srv.active = "peer"
        srv.peer_proto = 2
        srv.pw, srv.ph = 1707, 1067
        srv.vx, srv.vy = -10, 100
        srv.suppress_raw_until = 0.0
        return srv

    def test_on_raw_runs_accel_before_virtual_coords(self):
        srv = self._srv()

        class _Fake:
            def __init__(self):
                self.calls = []

            def apply(self, dx, dy):
                self.calls.append((dx, dy))
                return dx * 2, dy

        srv.accel = _Fake()
        srv.on_raw(4, 0)
        self.assertEqual(srv.accel.calls, [(4, 0)])
        mov = [m for m in srv.conn.sent if m["t"] == "mov"]
        self.assertEqual(len(mov), 1)
        # vx = -10 + 4*2 = -2 → px = pw-1 + vx = 1704
        self.assertEqual(srv.vx, -2)
        self.assertEqual(mov[0]["x"], 1707 - 1 - 2)

    def test_accel_off_passes_raw_through(self):
        srv = self._srv()
        srv.accel = None
        srv.on_raw(4, 0)
        self.assertEqual(srv.vx, -6)            # -10 + 4
        mov = [m for m in srv.conn.sent if m["t"] == "mov"]
        self.assertEqual(mov[0]["x"], 1707 - 1 - 6)


if __name__ == "__main__":
    unittest.main()
