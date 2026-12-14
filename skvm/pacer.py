# -*- coding: utf-8 -*-
"""MotionPacer：按主机采样时间重播位移。

逐帧原样注入会「走一下停一下」——帧到达时刻被网络和调度抖过。
这里用主机时间戳重新排期，把抖动吸收进队列，副机走的是主机鼠标真实的时间轨迹。
"""
from __future__ import annotations

import threading
import time
from collections import deque

from .constants import MAX_QUEUE
from .logutil import log
from .predict import MotionPredict
from .util import clamp
from .win32input import (
    PreciseTimer, WinInput, begin_precise_timing, boost_thread_priority,
    end_precise_timing,
)


class MotionPacer(threading.Thread):
    """按「主机采样时间」重新播放位移，让副机指针匀速移动。

    为什么需要它：主机每 8ms（125Hz 鼠标）产生一帧位移，但这一帧经历网络、
    GIL、调度后到达副机的时刻是抖的——实测帧间距 p95 到 20~90ms。
    逐帧原样注入，指针就是「走一下停一下」，眼睛读成抖动。

    做法：主机给每帧打时间戳，这里按时间戳差值排队，每 2ms 播一次线性插值，
    到达时刻的抖动被吸收进队列，走出的是主机鼠标真实的时间轨迹。
    代价是排队引入约一帧（8ms）延迟，可关；追求极限跟手就关掉。
    """

    TICK = 0.002
    # 自适应缓冲上限。缓冲是「丝滑」与「跟手」之间唯一的旋钮，而它一旦涨上去
    # 就再也不会自己降（旧的滞回带是 0.1%~1%，一次饥饿就再也回不去），
    # 于是几十秒后手感变成「拖着一根皮筋」。上限压到 12ms：
    # 超过这个量的抖动不再靠加缓冲吸收，改为丢中间帧（见 _play）。
    MAX_DELAY = 0.012
    # 积压预算：队尾排期领先播放时钟超过 delay+此值，就快进到队尾。
    # 丢掉几帧中间画面几乎看不出来，而延迟一旦累积就是全程可感知的。
    MAX_LAG = 0.025

    def __init__(self, log_fn=log, delay_ms: float | None = None,
                 predict: object = "auto"):
        super().__init__(daemon=True, name="pacer")
        self.log = log_fn
        self.fixed_delay = None if delay_ms is None else max(0.0, float(delay_ms) / 1000.0)
        self.base = 0.008                      # 单帧周期估计（随鼠标上报率自适应）
        self.delay = self.fixed_delay if self.fixed_delay is not None else 0.008
        self.late_ema = 0.0
        self.q = deque()                       # [(播放时刻, x, y)]
        self.cur_t = 0.0
        self.cur_x = 0.0
        self.cur_y = 0.0
        self.cur_valid = False
        self.emitted = None
        self.last_ts = None
        self.anchor_ts = None                  # 排期锚点：源时间戳 → 本机播放时刻
        self.anchor_wall = 0.0
        self.play_t = 0.0                      # 播放时钟（可略快/略慢于墙钟）
        self.rate = 1.0
        self.n_in = 0
        self.n_inject = 0
        self.n_late = 0
        self.n_tick = 0
        self.n_starve = 0
        self.last_arrival = 0.0
        self.max_depth = 0
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        # 预测补偿：把「缓冲延迟造成的一帧滞后」用速度外推补回来。
        # 传 "auto" 用默认参数；传数字=补偿毫秒数（同时开启）；传 False/0 关闭。
        self.predict = self._make_predict(predict)
        self.n_skip = 0               # 积压快进次数（丢了中间帧）
        self.n_off = 0                # 有补偿量的 tick 数（占比即「预测量」）
        self.sum_off = 0.0            # |补偿| 累计，用来报平均补偿像素
        self.off_active = False
        self.pend_ticks = 0           # 空队列下「收回补偿」已跑的节拍数（兜底用）
        try:
            self.scr = WinInput.screen_size()
        except Exception:
            self.scr = None

    @staticmethod
    def _make_predict(spec) -> MotionPredict | None:
        if spec is None or spec is False:
            return None
        if isinstance(spec, str):
            s = spec.strip().lower()
            if s in ("false", "off", "no", "0", "none"):
                return None
            if s in ("auto", "true", "yes", "on", ""):
                return MotionPredict(horizon=0.0)   # 0=跟随播放延迟动态补偿
            try:
                ms = float(s)
            except ValueError:
                return MotionPredict(horizon=0.0)
            if ms <= 0:
                return None
            return MotionPredict(horizon=ms / 1000.0)
        if isinstance(spec, (int, float)):
            return MotionPredict(horizon=float(spec) / 1000.0) if spec > 0 else None
        return MotionPredict(horizon=0.0)

    # ---------- 输入 ----------
    def push(self, x: float, y: float, ts: float | None = None) -> None:
        with self.lock:
            now = time.perf_counter()
            if ts is not None and self.last_ts is not None:
                d = ts - self.last_ts
                if 0.0004 < d < 0.06:      # 停顿/断线后的跳变不参与估计
                    self.base += (d - self.base) * 0.15
            if ts is not None:
                self.last_ts = ts
            if not self.cur_valid:
                cx, cy = WinInput.cursor_pos()
                self.cur_x, self.cur_y = float(cx), float(cy)
                self.emitted = (cx, cy)
                self.cur_valid = True

            if ts is not None:
                if self.anchor_ts is None:
                    # 起播（或上一段运动已播完）：从现在算起，等一个 delay 再走
                    self.anchor_ts = ts
                    self.anchor_wall = now + self.delay
                    t_play = self.anchor_wall
                    self.cur_t = now
                    self.play_t = now
                else:
                    # 按「源时间戳」排期：排期只跟主机采样时刻有关，
                    # 不会因为某帧迟到就把后面所有帧一起往后推（那会累积延迟）。
                    t_play = self.anchor_wall + (ts - self.anchor_ts)
                if t_play < now:
                    # 迟到：立刻播，并把锚点拉平回「现在 + 一丁点」
                    self.late_ema += ((now - t_play) - self.late_ema) * 0.2
                    self.n_late += 1
                    self.anchor_wall += (now + 0.0015) - t_play
                    t_play = now + 0.0015
            else:
                # 老主机（协议 v1）不带时间戳：用到达间隔估单帧周期，
                # 否则鼠标上报率不是 125Hz 时排期会跑偏、队列一直涨。
                if self.last_arrival:
                    d = now - self.last_arrival
                    if 0.0003 < d < 0.06:
                        # 收敛要快：初值 8ms 若遇上 1000Hz 鼠标，队列会先涨到上限丢位移
                        self.base += (clamp(d, 0.0008, 0.02) - self.base) * 0.25
                t_play = (self.q[-1][0] + self.base) if self.q else (now + self.delay)
                if not self.q:
                    self.cur_t = now
                    self.play_t = now      # 这一段刚开始，播放时钟对齐墙钟
                if t_play < now:
                    t_play = now
            self.q.append((t_play, float(x), float(y)))
            if len(self.q) > MAX_QUEUE:      # 兜底：任何情况下都不让延迟无限增长
                drop = len(self.q) - MAX_QUEUE
                for _ in range(drop):
                    self.cur_t, self.cur_x, self.cur_y = self.q.popleft()
                self.n_late += drop
                # 跳过的位移会让速度估计失真（观测出现跳变），重置更安全
                if self.predict is not None:
                    self.predict.reset()
            if len(self.q) > self.max_depth:
                self.max_depth = len(self.q)
            self.n_in += 1
            self.last_arrival = now
            if self.predict is not None:
                # 用「源时间戳」推进模型：速度靠主机采样时刻算，
                # 网络到达抖动不会污染估计（那是我们正要对抗的东西）。
                try:
                    self.predict.feed(float(x), float(y), ts, now)
                except Exception:
                    pass
        self.wake.set()

    def push_rel(self, dx: int, dy: int, ts: float | None = None) -> None:
        """老主机只发相对位移：从当前目标继续累加，等价于绝对坐标。"""
        with self.lock:
            if self.q:
                bx, by = self.q[-1][1], self.q[-1][2]
            elif self.cur_valid:
                bx, by = self.cur_x, self.cur_y
            else:
                bx, by = WinInput.cursor_pos()
        self.push(bx + dx, by + dy, ts)

    def snap(self, x: int | None = None, y: int | None = None) -> None:
        """立刻定位（跨屏进入、切换屏幕）：清空队列，不做插值。"""
        with self.lock:
            self.q.clear()
            if self.predict is not None:
                self.predict.reset()     # 跳变不是运动，别让速度估计跟着飞
            self.off_active = False
            if x is None or y is None:
                x, y = WinInput.cursor_pos()
            WinInput.move_to(x, y)
            self.cur_x, self.cur_y = float(x), float(y)
            self.cur_t = time.perf_counter()
            self.emitted = (int(x), int(y))
            self.cur_valid = True
            self.n_inject += 1

    def flush(self) -> None:
        """点击/滚轮前把队列收干，避免「点击落点比指针早」的错位。"""
        with self.lock:
            self.off_active = False
            if self.predict is not None:
                self.predict.reset()     # 点击要落在真实目标上，不留预测超前量
            if not self.q:
                return
            _, x, y = self.q[-1]
            self.q.clear()
            ix, iy = int(round(x)), int(round(y))
            if self.emitted != (ix, iy):
                WinInput.move_to(ix, iy)
                self.emitted = (ix, iy)
                self.n_inject += 1
            self.cur_x, self.cur_y = x, y
            self.cur_t = time.perf_counter()

    def _settle(self) -> None:
        """把带预测超前量的指针精确收回最后的目标位置。

        队列播空说明这段运动结束了：预测补偿的「提前量」此时就是误差，
        必须归零，否则手停下后指针会停在目标前面几个像素。
        """
        with self.lock:
            if not self.off_active:
                return
            self.off_active = False
            ix, iy = int(round(self.cur_x)), int(round(self.cur_y))
            if self.emitted != (ix, iy):
                WinInput.move_to(ix, iy)
                self.emitted = (ix, iy)
                self.n_inject += 1

    # ---------- 播放 ----------
    def _play(self) -> None:
        with self.lock:
            if not self.cur_valid:
                return
            now = time.perf_counter()
            live = bool(self.q)
            if live:
                self.n_tick += 1         # 分母：有帧可播的 tick
                # 延迟优先：积压（队尾排期 - 播放时钟）超过预算就直接快进到队尾，
                # 把中间帧丢掉。网络来一次 60ms 尖峰，队列就会多压进七八帧，
                # 光靠下面那个 ±10% 的伺服要吃好几秒——这几秒正好就是用户说的「肉」。
                # 丢几帧中间画面眼睛看不出来，拖 20ms 全程都能感觉到。
                lag = self.q[-1][0] - self.play_t
                if lag > self.delay + self.MAX_LAG:
                    self.play_t = self.q[-1][0] - self.delay
                    self.n_skip += 1
                # 伺服：队尾样本的排期应落在播放时钟之后约 delay。
                # 偏厚（突发把排期挤到后面）就短暂加速播放把多余延迟吃掉；
                # 否则每来一次突发就永久累加几毫秒，几十秒后手感就明显变「肉」。
                target = max(self.delay, 0.004)
                err = (self.q[-1][0] - self.play_t) - target
                # 只做很小的速率修正（±8%），把慢慢渗进来的多余延迟悄悄吃掉；
                # 调太猛会把节奏弄毛，反而更不丝滑。
                self.rate = 1.0 + clamp(err / target * 0.10, -0.08, 0.10)
                self.play_t += self.TICK * self.rate
                t = self.play_t
                while self.q and self.q[0][0] <= t:
                    self.cur_t, self.cur_x, self.cur_y = self.q.popleft()
                if self.q:
                    t1, x1, y1 = self.q[0]
                    span = t1 - self.cur_t
                    r = 1.0 if span <= 1e-6 else (t - self.cur_t) / span
                    r = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
                    x = self.cur_x + (x1 - self.cur_x) * r
                    y = self.cur_y + (y1 - self.cur_y) * r
                else:
                    x, y = self.cur_x, self.cur_y
            else:
                # 队列已播空：停在最后目标上，但仍然要走一遍「补偿收缩」。
                # 这是回弹最关键的一段——剩下的超前量必须在这里平滑退掉，
                # 否则只能靠 _settle 一键跳回，那就是肉眼可见的瞬移。
                self.play_t = now        # 空闲：播放时钟跟回墙钟，别跑到前面去
                x, y = self.cur_x, self.cur_y
            # 预测补偿：缓冲 delay 意味着「现在播的是 delay 之前的位置」，
            # 用卡尔曼估的速度把它往前推，视觉上追平主机当前指针。
            # 队列空 = 再没有待播位移（手停了），此时必须让补偿收回去。
            ox = oy = 0.0
            if self.predict is not None:
                ox, oy = self.predict.offset(self.delay + 0.0015, now,
                                             starved=not live)
            if ox or oy:
                x += ox
                y += oy
                if self.scr:                 # 别把指针推到屏幕外（会被系统夹住后抖）
                    x = clamp(x, 0.0, self.scr[0] - 1.0)
                    y = clamp(y, 0.0, self.scr[1] - 1.0)
                self.off_active = True
                self.n_off += 1
                self.sum_off += abs(ox) + abs(oy)
            else:
                self.off_active = False
            ix, iy = int(round(x)), int(round(y))
            if self.emitted != (ix, iy):
                self.emitted = (ix, iy)
                self.n_inject += 1
                target_px = (ix, iy)
            else:
                target_px = None
        # 注入放到锁外：SendInput 是内核调用，慢的时候能到几十毫秒。
        # 收包线程（回 pong、push 新帧）抢的是同一把锁，把它压在锁内
        # 会让「网络 RTT」凭空多出我们的注入耗时——诊断数据自己骗自己。
        if target_px is not None:
            WinInput.move_to(*target_px)
            if live and not self.q:
                self.anchor_ts = None    # 这段运动播完了：下一段重新定锚，清掉累积延迟

    def run(self) -> None:
        boost_thread_priority()
        begin_precise_timing()
        timer = PreciseTimer()
        next_t = time.perf_counter()
        try:
            while not self.stop.is_set():
                if not self.q:
                    now = time.perf_counter()
                    self.n_tick += 1
                    # 补偿残留：继续按 2ms 节拍平滑收回，别丢给 _settle 一键跳回。
                    # 兜底 150 拍（≈300ms），防止 pending 卡住时死循环。
                    if (self.predict is not None and self.predict.pending()
                            and self.pend_ticks < 150):
                        self.pend_ticks += 1
                        self.n_starve += 1
                        self._play()
                        timer.wait(self.TICK)
                        next_t = time.perf_counter()
                        continue
                    self.pend_ticks = 0
                    if self.last_arrival and now - self.last_arrival < self.base * 4:
                        # 刚才还在动就没帧了 = 网络卡顿。保持 2ms 节拍继续等
                        # （一旦有帧立刻能播），并记录「饥饿」比例供缓冲自适应用。
                        self.n_starve += 1
                        self.play_t = now
                        timer.wait(self.TICK)
                        next_t = time.perf_counter()
                        continue
                    # 运动真的结束了：把预测超前量收回最后的目标位置。
                    # （主循环在队列空时不调 _play，所以必须在这里收。）
                    self._settle()
                    self.wake.clear()
                    if not self.q:          # 防「清标志」与「入队」交错漏帧
                        self.wake.wait(0.2)
                        next_t = time.perf_counter()
                        if self.stop.is_set():
                            break
                        continue
                next_t += self.TICK
                now = time.perf_counter()
                if next_t > now + 0.05:    # 被系统挂起过，别去追
                    next_t = now + self.TICK
                if next_t > now:
                    timer.wait(next_t - now)
                self._play()
        finally:
            timer.close()
            end_precise_timing()

    def stat_line(self, every: float = 5.0) -> str:
        with self.lock:
            n_in, n_inject, n_late = self.n_in, self.n_inject, self.n_late
            n_tick, n_starve, depth = self.n_tick, self.n_starve, self.max_depth
            n_off, sum_off = self.n_off, self.sum_off
            n_skip = self.n_skip
            self.n_in = self.n_inject = self.n_late = 0
            self.n_tick = self.n_starve = 0
            self.max_depth = 0
            self.n_skip = 0
            self.n_off = 0
            self.sum_off = 0.0
            starve = (n_starve / n_tick) if n_tick else 0.0
            # 缓冲厚度自寻优（AIMD）：延迟优先。
            # 旧的「+3ms 容易 / -1ms 要饿到 0.1% 以下」是单向阀——一次饥饿之后
            # starve 永远 ≥0.01%，于是 delay 只涨不跌，实测一路顶到上限。
            # 现在带宽放大到 0.8%~2%：真的常常饿才 +2ms，不饿就 -2ms 往回收。
            if self.fixed_delay is None:
                floor = max(0.006, self.base * 0.9)
                if starve > 0.02:
                    self.delay = min(self.delay + 0.002, self.MAX_DELAY)
                elif starve < 0.008:
                    self.delay = max(self.delay - 0.002, floor)
            delay, base = self.delay, self.base
        if not n_in:
            return ""
        line = (f"[pace] 收到 {n_in} 帧，注入 {n_inject} 次（{n_inject / every:.0f} 次/s），"
                f"缓冲 {depth} 帧 / 播放延迟 {delay * 1000:.1f}ms"
                f"（单帧 {base * 1000:.1f}ms），饥饿 {starve * 100:.1f}%，"
                f"迟到 {n_late * 100.0 / n_in:.0f}%")
        if n_off:
            line += (f"；预测补偿 {n_off * 100.0 / n_tick:.0f}% 的节拍，"
                     f"平均 {sum_off / n_off:.1f}px" if n_tick else "")
        if n_skip:
            line += f"；积压快进 {n_skip} 次（丢中间帧，换延迟）"
        return line
