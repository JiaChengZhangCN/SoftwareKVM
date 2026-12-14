# -*- coding: utf-8 -*-
"""MotionPacer：延迟优先的缓冲自适应 + 积压快进。

锁住两个曾经真实发生的退化：
1. 缓冲只涨不跌（滞回带 0.1%~1%，一次饥饿就永远回不去，实测顶到 19.5ms）
2. 积压靠 ±10% 伺服慢慢吃，一次 60ms 尖峰要好几秒才消化完 → 手感「肉」
"""
import time
import unittest
from unittest import mock

from skvm import pacer as pacer_mod
from skvm.pacer import MotionPacer


def _make_pacer(delay=None):
    with mock.patch.object(pacer_mod.WinInput, "screen_size",
                           return_value=(1920, 1080)):
        p = MotionPacer(lambda _s: None, delay, False)
    p.base = 0.008
    p.delay = 0.008 if delay is None else float(delay) / 1000.0
    p.cur_valid = True
    p.cur_x, p.cur_y = 100.0, 100.0
    return p


def _feed_stat(p, starve, ticks=2500):
    """构造一个 5 秒统计窗口：饿的比例 = starve。"""
    p.n_tick = ticks
    p.n_starve = int(ticks * starve)
    p.n_in = 1


class TestAdaptiveDelay(unittest.TestCase):
    def test_starving_grows(self):
        p = _make_pacer()
        _feed_stat(p, 0.03)                 # 3% 饥饿：真的不够厚
        p.stat_line()
        self.assertAlmostEqual(p.delay, 0.010, places=6)   # +2ms

    def test_idle_shrinks(self):
        p = _make_pacer()
        p.delay = 0.020
        _feed_stat(p, 0.001)                # 0.1% 饥饿：够厚了，往回收
        p.stat_line()
        self.assertAlmostEqual(p.delay, 0.018, places=6)   # -2ms

    def test_capped(self):
        p = _make_pacer()
        p.delay = p.MAX_DELAY
        _feed_stat(p, 0.5)
        p.stat_line()
        self.assertLessEqual(p.delay, p.MAX_DELAY)

    def test_recovers_from_runaway(self):
        """旧版从 19.5ms 再也降不回来；新版必须一路降到下限。"""
        p = _make_pacer()
        p.delay = 0.0195
        for _ in range(20):
            _feed_stat(p, 0.0)
            p.stat_line()
        self.assertLessEqual(p.delay, 0.008 + 1e-9)
        self.assertGreaterEqual(p.delay, p.base * 0.9 - 1e-9)

    def test_fixed_delay_is_untouched(self):
        p = _make_pacer(delay=8)
        _feed_stat(p, 0.5)
        p.stat_line()
        self.assertAlmostEqual(p.delay, 0.008, places=6)

    def test_hysteresis_band_is_wide(self):
        """1% 饥饿正好落在滞回带（0.8%~2%）里，既不该涨也不该降。"""
        p = _make_pacer()
        p.delay = 0.010
        _feed_stat(p, 0.010)
        p.stat_line()
        self.assertAlmostEqual(p.delay, 0.010, places=6)


class TestBacklogSkip(unittest.TestCase):
    def setUp(self):
        self.move = mock.patch.object(pacer_mod.WinInput, "move_to").start()
        self.addCleanup(mock.patch.stopall)

    def test_backlog_fast_forwards(self):
        p = _make_pacer()
        now = time.perf_counter()
        p.play_t = now
        p.cur_t = now
        for i in range(10):                 # 队尾排期≈now+100ms，远超预算
            p.q.append((now + 0.010 * (i + 1), 100.0 + i, 100.0))
        p._play()
        self.assertEqual(p.n_skip, 1)
        self.assertAlmostEqual(p.play_t, now + 0.100 - p.delay, delta=0.002)

    def test_short_backlog_is_not_skipped(self):
        p = _make_pacer()
        now = time.perf_counter()
        p.play_t = now
        p.cur_t = now
        for i in range(2):                  # 队尾只领先 4ms，在预算内
            p.q.append((now + 0.002 * (i + 1), 100.0 + i, 100.0))
        p._play()
        self.assertEqual(p.n_skip, 0)

    def test_skip_reported_in_stat_line(self):
        p = _make_pacer()
        p.n_tick, p.n_starve, p.n_in, p.n_skip = 2500, 0, 10, 3
        line = p.stat_line()
        self.assertIn("积压快进 3", line)


if __name__ == "__main__":
    unittest.main()
