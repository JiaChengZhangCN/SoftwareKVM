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

回弹（rebound）是怎么来的，以及这里怎么治
    朴素实现 offset = 速度 × 补偿时长，手一停这个量就变成纯误差：
    实测 2500px/s + 15ms 缓冲 → 冲过头 41px，然后在 12ms 内跳回 41px
    （瞬间反向 3268px/s）；4000px/s + 25ms 会直接顶到 60px 上限，
    并在 0ms 内弹回——那不是「回弹」，是瞬移。用户一眼就能看见。

    四个约束一起上，才把这件事压下去：
    1. 幅度压缩（tanh 饱和）：补偿量本身按 max_px 饱和，不再随 v×delay 线性膨胀。
       高速时人本来就靠运动模糊判断位置，少给几像素没人看得出；
       中低速精细定位才是需要追平滞后的场景，那里 tanh 近似线性、一个像素都不少。
    2. 减速提前收手：速度跌破近期峰值的 75% 就认定在减速，增益打到 0.4。
       外推的前提是「速度不变」，减速时外推必然高估，那就提前少推。
    3. 停手立即识别：用「本帧位移」而不是「KF 速度」判断停止——位移是原始信号，
       比滤波器收敛快 1~2 帧，而这几帧正是冲过头的来源。
    4. 单向棘轮收回：补偿量变大立即跟上，变小按 back_rate 限速滑回。
       于是回弹从「16ms 内瞬移 60px」变成「十几毫秒平滑退几像素」，
       而且只要插值本身还在前进，退的这段会被前进量吃掉，净位移不倒退。
    5. 用「没有新帧」判断停手：手停下后主机不再产生 Raw Input 事件，
       副机就再也收不到帧——而此时卡尔曼速度被冻结在最后一帧的值上，
       补偿量会永久停在最大值（实测：连续 40 拍全是 11.55px，一次都不降），
       最后由播放器 settle 一键跳回。这才是「停顿回弹」最刺眼的形态。
       所以真正该看的信号是「多久没收到帧」，不是「速度估计收敛了没有」。
"""

from __future__ import annotations

import math
import time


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
    """双轴预测器 + 回弹治理。

    输出的是「补偿位移」而不是绝对位置：调用方把插值位置再加上这个量。
    这样预测只在有速度时起作用，静止时严格等于插值（不会自己爬）。
    """

    # 减速判定：速度跌破近期峰值这个比例，就认为手在收
    BRAKE_RATIO = 0.75
    # 减速段增益（1.0 表示照常外推）
    BRAKE_GAIN = 0.40
    # 峰值衰减（每帧，125Hz 下单帧 8ms，约 60ms 衰减一半）
    PEAK_DECAY = 0.92
    # 补偿量死区：小于这个值直接归零，避免 1px 级抖动
    DEADBAND = 0.8
    # 「队列空」持续多久后开始收缩补偿（秒）：要盖住正常播放饥饿（实测 5%），
    # 8ms 以内的瞬空是常态，不能触发收缩，否则补偿会随网络抖动来回跳。
    STARVE_GRACE = 0.008
    # 队列持续空之后的衰减时间常数（秒）。
    # 10ms 时 18ms 已衰减到 37%、28ms 到 13%——比等 KF 收敛快一个数量级。
    STARVE_TAU = 0.010
    # 速度软门限（px/s）：低于 V_LO 完全不补偿，高于 V_HI 才给满。
    # 鼠标静置时机械抖动会以 ±1px/帧 冒出来（约 125px/s 的假速度），
    # 若按满增益补偿，指针会随抖动前后跳 8px；这道门限让补偿随速度连续长出来，
    # 而不是「有帧就 8px、没帧就 0」的开关式跳变。
    V_LO = 80.0
    V_HI = 300.0

    def __init__(self, horizon: float = 0.012, gain: float = 1.0,
                 max_px: float = 8.0, q_acc: float = 30000.0,
                 back_rate: float = 500.0, still_px: float = 1.5):
        self.kx = KalmanAxis(q_acc=q_acc)
        self.ky = KalmanAxis(q_acc=q_acc)
        self.horizon = max(0.0, float(horizon))   # 补偿多少秒的滞后
        self.gain = max(0.0, min(1.5, float(gain)))
        self.max_px = max(0.5, float(max_px))     # 补偿量饱和上限
        self.back_rate = max(60.0, float(back_rate))   # 收回速度上限 px/s
        self.still_px = max(0.0, float(still_px))      # 判定「停手」的单帧位移
        self.last_ts = None
        self.last_now = None     # 老主机无 ts 时的到达时刻
        self.idle = 0.0          # 距最后一次「有位移」的时间（秒）
        self.n = 0
        self._vx = 0.0
        self._vy = 0.0
        self._warm = 0
        # --- 回弹治理状态 ---
        self.braking = False     # 是否处于减速段
        self._sp_peak = 0.0      # 近期速度峰值（带衰减）
        self._lx = None          # 上一帧位置，用来算「本帧位移」
        self._ly = None
        self._ox = 0.0           # 当前已施加的补偿量（棘轮状态）
        self._oy = 0.0
        self._t_off = None       # 上次 offset() 时刻，用于限速积分
        self._t_starve = None    # 队列开始变空的时刻（播放器告知），判「手停了」

    def reset(self) -> None:
        self.kx.ready = False
        self.ky.ready = False
        self.last_ts = None
        self.last_now = None
        self.idle = 0.0
        self._vx = self._vy = 0.0
        self._warm = 0
        self.braking = False
        self._sp_peak = 0.0
        self._lx = self._ly = None
        self._ox = self._oy = 0.0
        self._t_off = None
        self._t_starve = None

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

        # 停手判定：看「本帧位移」这个原始信号，而不是等 KF 速度收敛。
        # 手停下到速度估计归零之间有 1~2 帧（8~16ms），这段正是冲过头的来源。
        if self._lx is None:
            d = 1e9
        else:
            d = math.hypot(x - self._lx, y - self._ly)
        self._lx, self._ly = float(x), float(y)
        if d <= self.still_px:
            self.idle += dt if dt > 0 else 0.008
        else:
            self.idle = 0.0

        # 减速判定：与近期峰值比。用峰值而不是上一帧速度，避免单帧噪声误触发。
        sp = math.hypot(self.kx.v, self.ky.v)
        self._sp_peak = sp if sp > self._sp_peak else self._sp_peak * self.PEAK_DECAY
        self.braking = self._sp_peak > 200.0 and sp < self._sp_peak * self.BRAKE_RATIO

        self.n += 1

    def pending(self) -> bool:
        """是否还有补偿量没收回（播放器用它决定要不要继续跑收缩动画）。"""
        return abs(self._ox) > 0.05 or abs(self._oy) > 0.05

    def _elapsed(self, now: float | None) -> float:
        """距上次取补偿的时间，用于按时间积分限速。"""
        if now is None:
            now = time.perf_counter()
        if self._t_off is None:
            dtt = 0.002
        else:
            dtt = now - self._t_off
            if dtt < 0.0:
                dtt = 0.0
            elif dtt > 0.05:          # 播放器被挂起过，别一次退太多
                dtt = 0.05
        self._t_off = now
        return dtt

    def offset(self, ahead: float | None = None,
               now: float | None = None,
               starved: bool = False) -> tuple[float, float]:
        """当前应补偿的位移（px）。静止时严格为 0。

        ahead  ：要补偿多少秒的滞后。默认用构造时给的 horizon；
                 播放器每次会把当前缓冲延迟传进来（缓冲变厚，补偿也自动变多）。
        now    ：本次取值时刻，用于给「收回」限速积分；不传则自己取时钟。
        starved：播放器队列是否已空。空队列说明再没有待播位移——手停了。
                 这是「停手」最可靠的信号：手停下后主机不再产生 Raw Input 事件，
                 副机收不到帧，KF 速度会被冻结在最后一帧上，补偿量不衰减就会
                 一直停在最大值，最后只能由播放器 settle 一键跳回（最刺眼的回弹）。
        """
        h = self.horizon if self.horizon > 0 else (
            0.0 if ahead is None else max(0.0, float(ahead)))
        if now is None:
            now = time.perf_counter()
        tx = ty = 0.0
        if self.gain > 0.0 and h > 0.0 and self.kx.ready:
            k = self.gain
            # 速度软门限：静止抖动不该被当成运动去补偿
            sp = math.hypot(self.kx.v, self.ky.v)
            g = (sp - self.V_LO) / (self.V_HI - self.V_LO)
            k *= 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
            if self.braking:              # 减速段外推必然高估：提前收手
                k *= self.BRAKE_GAIN
            if self.idle > 0.0:
                # 最近一帧几乎没有位移 = 手已经停了。
                # 此刻队列里通常还有 2~3 帧没播完，趁插值仍在前进时收补偿，
                # 收回量会被前进量吃掉，净位移不倒退（这是消掉回弹观感的关键）。
                k *= 0.30
            if self.idle > 0.010:         # 连着好几帧不动：彻底收干净
                k *= max(0.0, 1.0 - (self.idle - 0.010) / 0.020)
            if starved:
                if self._t_starve is None:
                    self._t_starve = now
                sd = now - self._t_starve
                if sd > self.STARVE_GRACE:
                    k *= math.exp(-(sd - self.STARVE_GRACE) / self.STARVE_TAU)
            else:
                self._t_starve = None
            if k > 0.0:
                m = self.max_px
                # tanh 饱和：小量时近似线性（精细定位一个像素都不少给），
                # 大量时压到 max_px（高速甩动不再线性放大成几十像素的误差）。
                tx = m * math.tanh(self.kx.v * h / m) * k
                ty = m * math.tanh(self.ky.v * h / m) * k

        # 单向棘轮：变大立即跟上（跟手不能等），变小按 back_rate 滑回。
        # 只要插值本身还在前进，退的这段就会被前进量吃掉，净位移不倒退。
        # 符号反转要放行：那是「反向甩动」而不是「收回」，限速会让反向动作
        # 开头 30ms 里补偿还卡在旧方向上，手一翻腕就发木。
        step = self.back_rate * self._elapsed(now)
        if tx >= self._ox or tx * self._ox < 0.0:
            ox = tx
        else:
            ox = max(tx, self._ox - step)
        if ty >= self._oy or ty * self._oy < 0.0:
            oy = ty
        else:
            oy = max(ty, self._oy - step)
        if abs(ox) < self.DEADBAND:
            ox = 0.0
        if abs(oy) < self.DEADBAND:
            oy = 0.0
        self._ox, self._oy = ox, oy
        return ox, oy
