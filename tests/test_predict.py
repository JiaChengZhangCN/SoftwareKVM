# -*- coding: utf-8 -*-
"""预测层的回弹治理。

这一组用例守的是「用户能看见的那个毛病」：手一停，指针往前冲一下再弹回来。
核心不是幅度调参，而是三条不变量：

1. 队列空了（手停了）→ 补偿必须自己收干净。
   手停下后主机不再产生 Raw Input 事件，副机收不到帧，KF 速度会被冻结在
   最后一帧上。早期实现里补偿量会永久停在最大值（实测连续 40 拍全是 11.55px），
   最后只能由播放器 settle 一键跳回——那才是最难看的回弹。
2. 任意速度下补偿量都不超过 max_px，且收回速率受限（→ 单帧倒退不超过 1~2px）。
3. 反向甩动时补偿要立刻跟随，不能被「收回限速」卡在旧方向上。
"""
import unittest

from skvm.predict import MotionPredict

HZ = 125.0
DT = 1.0 / HZ
AHEAD = 0.0095          # 典型缓冲延迟（8ms delay + 1.5ms 余量）


def _run(speed: float, frames: int = 40, p: MotionPredict | None = None):
    """按 125Hz 匀速喂帧，返回 (predictor, 运动结束时的补偿量, 时钟)。"""
    p = p or MotionPredict(horizon=0.0)
    t = 0.0
    ox = 0.0
    for k in range(frames):
        p.feed(100.0 + k * speed / HZ, 500.0, t, t)
        t += DT
        ox = p.offset(AHEAD, t)[0]
    return p, ox, t


def _drain(p: MotionPredict, t: float, ticks: int = 80, tick: float = 0.002):
    """队列已空：只取补偿，不再喂帧。返回每拍的补偿量（取整，即实际注入的像素）。"""
    seq = []
    for _ in range(ticks):
        t += tick
        seq.append(round(p.offset(AHEAD, t, starved=True)[0]))
    return seq, t


class TestRebound(unittest.TestCase):
    def test_compensation_collapses_after_stop(self):
        """停手后补偿必须归零——这是回弹的根因，不能靠播放器 settle 兜底。"""
        for speed in (400, 1200, 2500, 4000):
            with self.subTest(speed=speed):
                p, moving, t = _run(speed)
                self.assertGreater(moving, 1.0, "匀速时应当有补偿")
                seq, _ = _drain(p, t)
                self.assertEqual(seq[-1], 0, f"{speed}px/s 停手后补偿没归零")
                self.assertFalse(p.pending(), "pending() 未清，播放器会一直空转")
                # 40 拍 = 80ms 内必须收完
                self.assertIn(0, seq[:40], "收回超过 80ms")

    def test_compensation_is_bounded(self):
        """补偿幅度不随速度线性膨胀：8px 上限，std 也压住。"""
        p, ox, _ = _run(40000.0)      # 极端速度（4000px/s 的 10 倍）
        self.assertLessEqual(abs(ox), 8.01, f"补偿超上限: {ox}")

    def test_step_back_is_subpixel(self):
        """收回过程每拍倒退不超过 2px：这是肉眼直接看到的那一下。"""
        p, _, t = _run(2500.0)
        seq, _ = _drain(p, t)
        steps = [seq[i - 1] - seq[i] for i in range(1, len(seq)) if seq[i - 1] > seq[i]]
        self.assertLessEqual(max(steps, default=0), 2, f"单拍倒退过大: {steps}")

    def test_reverse_flick_follows_immediately(self):
        """反向甩动：补偿要跟着翻符号，不能被限速卡住。"""
        p, _, t = _run(2500.0)
        before = p.offset(AHEAD, t)[0]
        self.assertGreater(before, 4.0)
        x = 100.0 + 39 * 2500.0 / HZ
        seq = []
        for _ in range(4):
            x -= 2500.0 / HZ
            p.feed(x, 500.0, t, t)
            t += DT
            seq.append(p.offset(AHEAD, t)[0])
        self.assertLess(seq[-1], -4.0, f"反向 4 帧后补偿仍是 {seq[-1]:.2f}")

    def test_no_decay_while_queue_busy(self):
        """队列里还有帧（网络抖动中）时不能衰减，否则补偿会随抖动来回跳。"""
        p, moving, t = _run(2500.0)
        for _ in range(6):            # 12ms 没新帧，但队列非空
            t += 0.002
            p.offset(AHEAD, t, starved=False)
        self.assertGreater(p.offset(AHEAD, t, starved=False)[0], moving * 0.8,
                           "队列非空时补偿被错误衰减")

    def test_idle_resets_after_motion_resumes(self):
        """停手后补偿归零，再动起来要能重新涨回去。"""
        p, _, t = _run(1200.0)
        t = _drain(p, t)[1]
        self.assertEqual(p.offset(AHEAD, t, starved=True)[0], 0)
        x = 0.0
        for k in range(12):
            x += 1200.0 / HZ
            p.feed(x, 500.0, t, t)
            t += DT
            p.offset(AHEAD, t, starved=False)
        self.assertGreater(p.offset(AHEAD, t, starved=False)[0], 3.0, "运动恢复后补偿没回来")

    def test_jitter_frame_does_not_jump(self):
        """静置时来一帧 ±1px 抖动帧，补偿不能从 0 跳到满值（指针会前跳 8px）。"""
        p, _, t = _run(2500.0)
        t = _drain(p, t)[1]
        self.assertEqual(p.offset(AHEAD, t, starved=True)[0], 0)
        x = 100.0 + 39 * 2500.0 / HZ + 1.0     # 只挪了 1px
        p.feed(x, 500.0, t, t)
        t += DT
        ox = p.offset(AHEAD, t, starved=False)[0]
        self.assertLess(abs(ox), 2.0, f"抖动帧把补偿顶到 {ox:.2f}px")


if __name__ == "__main__":
    unittest.main()
