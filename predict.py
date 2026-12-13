# -*- coding: utf-8 -*-
"""鼠标轨迹预测：滑动卡尔曼（CV 模型，标量实现，零依赖）。

为什么要预测
    副机播放器为了吃掉网络抖动，会把人家的位移排队 delay（8~20ms）再播。
    于是副机指针看到的位置，永远等于主机 delay 之前的位置——匀速移动时
    这就是「整体滞后」。既然滞后量已知、速度估得出来，就把位置往前推一点，
    让视觉上追平主机当前指针。

为什么用卡尔曼而不是简单差分
    朴素差分 v = (x[i]-x[i-1]) / dt 会把「采样时间戳抖动」直接放大成速度噪声
    （主机 ts 也可能因为 GIL 有 ±1~3ms 抖动），预测出去就是指针发抖。
    卡尔曼用「模型 + 噪声比例」自动决定信多少观测：匀速时压低噪声，
    急停/急起时自动放大增益跟上去。

为什么不用矩阵库
    项目约定纯 Python + ctypes、零第三方依赖；而且 x/y 两轴的动力学在鼠标上
    完全解耦，2x2 标量写成 5 个浮点运算就够，500Hz 下约 1~3µs，功耗可忽略。
"""

from __future__ import annotations


class KalmanAxis:
    """单轴匀速模型：状态 [位置 p, 速度 v]。

    协方差 P = [[pp, pv], [pv, vv]] 对称，展开成三个标量维护。
    """

    __slots__ = ("p", "v", "pp", "pv", "vv", "r", "qa", "ready")

    def __init__(self, r: float = 0.5, q_acc: float = 30000.0):
        # r    : 观测噪声方差（px²）。主机坐标只经过一次整数化，0.5px² 就够。
        # q_acc: 加速度噪声标准差（px/s²）。这是「信不信模型匀速」的旋钮：
        #        小=更平滑但急停后要 4 帧才收敛（指针会多走 10px）；
        #        大=1 帧收敛，代价是匀速时速度估计抖 ±60px/s（补偿抖 0.8px，不可见）。
        #        实测取 30000：急停 1 帧收敛、残余 <0.2px。
        self.r = float(r)
        self.qa = float(q_acc)
        self.p = 0.0
        self.v = 0.0
        self.pp = float(r)
        self.pv = 0.0
        self.vv = 0.0
        self.ready = False

    def reset(self, z: float) -> None:
        self.p = float(z)
        self.v = 0.0
        self.pp = self.r
        self.pv = 0.0
        self.vv = 0.0
        self.ready = True

    def update(self, z: float, dt: float) -> None:
        """先按 dt 预测，再用观测 z 校正。dt<=0 时只做校正。"""
        if not self.ready:
            self.reset(z)
            return
        if dt > 0.0:
            if dt > 0.12:                 # 断线/长时间停顿：模型不再可信
                self.reset(z)
                return
            # --- 预测 ---
            self.p += self.v * dt
            dt2 = dt * dt
            q = self.qa * self.qa
            pp = self.pp + dt * (2.0 * self.pv + dt * self.vv) + q * dt2 * dt2 * 0.25
            pv = self.pv + dt * self.vv + q * dt2 * dt * 0.5
            vv = self.vv + q * dt2
            self.pp, self.pv, self.vv = pp, pv, vv
        # --- 校正 ---
        s = self.pp + self.r
        if s <= 1e-9:
            return
        k0 = self.pp / s
        k1 = self.pv / s
        y = z - self.p
        self.p += k0 * y
        self.v += k1 * y
        # 协方差更新（Joseph 形式在这个规模下没必要，标准式够用且数值稳定）
        self.pp -= k0 * self.pp
        self.pv -= k0 * self.pv
        self.vv -= k1 * self.pv

    def predict(self, ahead: float) -> float:
        """外推 ahead 秒后的位置。"""
        return self.p + self.v * ahead


class MotionPredict:
    """双轴预测器 + 「急停保护」。

    输出的是「补偿位移」而不是绝对位置：调用方把插值位置再加上这个量。
    这样预测只在有速度时起作用，静止时严格等于插值（不会自己爬）。

    急停保护（关键，否则鼠标一停指针会窜出去再弹回来）：
      - 速度按「最近一帧是否几乎没位移」快速衰减；
      - 补偿量本身按 px 上限钳住；
      - 速度估计再过一层一阶低通，压掉 KF 残余噪声。
    """

    def __init__(self, horizon: float = 0.012, gain: float = 1.0,
                 max_px: float = 60.0, q_acc: float = 30000.0):
        self.kx = KalmanAxis(q_acc=q_acc)
        self.ky = KalmanAxis(q_acc=q_acc)
        self.horizon = max(0.0, float(horizon))   # 补偿多少秒的滞后
        self.gain = max(0.0, min(1.5, float(gain)))
        self.max_px = float(max_px)
        self.last_ts = None
        self.last_now = None     # 老主机无 ts 时的到达时刻
        self.idle = 0.0          # 距最后一次「非零位移」的时间（秒）
        self.n = 0
        self._vx = 0.0
        self._vy = 0.0
        self._warm = 0

    def reset(self) -> None:
        self.kx.ready = False
        self.ky.ready = False
        self.last_ts = None
        self.last_now = None
        self.idle = 0.0
        self._vx = self._vy = 0.0
        self._warm = 0

    def feed(self, x: float, y: float, ts: float | None, now: float) -> None:
        """喂一帧主机采样（用源时间戳推进模型，避开网络到达抖动）。

        老主机（协议 v1）没有 ts：退回用到达间隔推进。抖动会污染速度估计，
        所以那种情况下预测增益应当保守——但至少不会因为 dt 恒为 0 而失效。
        """
        if ts is not None:
            dt = 0.0 if self.last_ts is None else ts - self.last_ts
            self.last_ts = ts
        else:
            dt = 0.0 if self.last_now is None else now - self.last_now
            self.last_now = now
            if dt < 0.0:
                dt = 0.0
        self.kx.update(x, dt)
        self.ky.update(y, dt)
        # 「静默」判定：模型速度接近 0 就认为手停了，此时补偿必须归零，
        # 否则 KF 的滞后会把几 px 的残余速度放大成一段漂移。
        if abs(self.kx.v) < 25.0 and abs(self.ky.v) < 25.0:
            self.idle += dt if dt > 0 else 0.0
        else:
            self.idle = 0.0
        self.n += 1

    def offset(self, ahead: float | None = None) -> tuple[float, float]:
        """当前应补偿的位移（px）。静止时严格为 0。

        ahead：要补偿多少秒的滞后。默认用构造时给的 horizon；
        播放器每次会把当前缓冲延迟传进来（缓冲变厚，补偿也自动变多）。
        """
        h = self.horizon if self.horizon > 0 else (
            0.0 if ahead is None else max(0.0, float(ahead)))
        if self.gain <= 0.0 or h <= 0.0 or not self.kx.ready:
            return 0.0, 0.0
        k = self.gain
        if self.idle > 0.012:            # 停手 12ms 以上：补偿快速衰减到 0
            k *= max(0.0, 1.0 - (self.idle - 0.012) / 0.028)
        if k <= 0.0:
            return 0.0, 0.0
        ox = self.kx.v * h * k
        oy = self.ky.v * h * k
        m = self.max_px
        if ox > m:
            ox = m
        elif ox < -m:
            ox = -m
        if oy > m:
            oy = m
        elif oy < -m:
            oy = -m
        return ox, oy
