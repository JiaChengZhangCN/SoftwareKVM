# -*- coding: utf-8 -*-
"""
kvm.py —— 软件对拷 / 软件 KVM
服务端：持有物理鼠标键盘，负责跨屏漫游与输入路由
客户端：接收服务端转发来的输入，用 SendInput 注入本机

用法：
    python kvm.py server [config.json]
    python kvm.py client [config.json]
    python kvm.py selftest
    python kvm.py cursortest   # 验证本机光标隐藏（6 秒）
    python kvm.py buttontest   # 按键诊断：看侧键/多功能键真实发出什么（可加秒数）
"""
from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import deque

from predict import MotionPredict
from protocol import Connection, connect_with_retry
from win32input import (
    INPUT, LLKHF_EXTENDED, LLKHF_UP, MAGIC, VK_CONTROL, VK_END, VK_MENU, VK_SHIFT,
    WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_MOUSEHWHEEL, WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP, WM_SYSKEYDOWN,
    WM_SYSKEYUP, WM_XBUTTONDOWN, WM_XBUTTONUP, HookEngine, WinInput, cursor_showing,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP,
    XBUTTON1, XBUTTON2,
    PreciseTimer, begin_precise_timing, boost_thread_priority, end_precise_timing,
)

if getattr(sys, "frozen", False):
    # PyInstaller onefile：__file__ 指向临时解包目录，配置应取 exe 所在目录
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))


def _force_utf8():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_force_utf8()

LOG_PATH = os.path.join(HERE, "kvm.log")
_LOG_LOCK = threading.Lock()


def _attach_console():
    """窗口化 exe 没有控制台；被 cmd/bat 调用时挂到父控制台，让输出可见。"""
    if sys.stdout is not None:
        return
    try:
        k32 = ctypes.WinDLL("kernel32")
        if k32.AttachConsole(ctypes.c_uint(-1).value):
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = sys.stdout
    except Exception:
        pass


def log(*args):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(a) for a in args)
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass
    try:
        with _LOG_LOCK:
            try:
                if os.path.getsize(LOG_PATH) > 1500000:
                    os.replace(LOG_PATH, LOG_PATH + ".1")
            except OSError:
                pass
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def _msgbox(text: str, title: str = "软件KVM"):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        pass


def firewall_hint() -> str | None:
    """入站规则缺失时返回提示。netsh show 不需要管理员权限，可安全探测。"""
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=SoftwareKVM-In"],
            capture_output=True, timeout=5, creationflags=0x08000000,
        )
    except Exception as e:
        log(f"[net] 防火墙规则探测失败: {e}")
        return None
    if r.returncode == 0:
        return None
    return ("[警告] 未检测到防火墙入站规则 SoftwareKVM-In，副机可能连不上。"
            "请右键安装目录里的「添加防火墙规则.bat」→ 以管理员身份运行。")


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# 协议版本：2 起主机发「绝对坐标 + 时间戳」的 mov 帧，副机按时间插值播放。
# 没有 proto 字段的老客户端只认 rel（相对位移），主机自动降级。
PROTO = 2
# 播放队列的硬上限：正常情况下缓冲只有 1~3 帧，触到上限说明排期跑偏了
MAX_QUEUE = 12


CURSOR_FLAG = os.path.join(HERE, "cursor_hidden.flag")


def heal_cursor_state() -> None:
    """上次异常退出时系统光标可能还是全透明的，启动时先还原。

    SetSystemCursor 是全局改动：进程被强杀时来不及还原，指针会一直隐形。
    用一个标记文件在下次启动时补上还原，等于自带自愈。
    """
    try:
        if not os.path.exists(CURSOR_FLAG):
            return
        from win32input import restore_system_cursors
        ok = restore_system_cursors()
        try:
            os.remove(CURSOR_FLAG)
        except OSError:
            pass
        log(f"[cursor] 上次未正常恢复光标，已重载系统光标方案（{'OK' if ok else '失败'}）")
    except Exception as e:
        log(f"[cursor] 启动恢复光标失败: {e}")


class RateStat:
    """统计位移事件到达速率与间隔分布，用来判断「刷新率」卡在哪一端。

    中位间隔 ≈ 鼠标实际上报周期（8ms ≈ 125Hz，1ms ≈ 1000Hz），
    p95/最大间隔用来发现卡顿（网络抖动、GIL 抢占）。
    """

    def __init__(self, name: str, every: float = 5.0):
        self.name = name
        self.every = every
        self.count = 0
        self.last = None
        self.max_gap = 0.0
        self.gaps = deque(maxlen=5000)
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def hit(self, n: int = 1) -> None:
        now = time.perf_counter()
        with self.lock:
            if self.last is not None:
                gap = now - self.last
                self.gaps.append(gap)
                if gap > self.max_gap:
                    self.max_gap = gap
            self.last = now
            self.count += n

    def loop(self) -> None:
        while not self.stop.is_set():
            self.stop.wait(self.every)
            with self.lock:
                count, self.count = self.count, 0
                gap, self.max_gap = self.max_gap, 0.0
                gaps = sorted(self.gaps)
                self.gaps.clear()
            if not count:
                continue
            # 先取中位数当「鼠标上报周期」，只保留 <=3.5 倍中位的间隔算「连续移动」，
            # 否则用户自己停手产生的 30~90ms 空档会被误读成卡顿。
            active = [g for g in gaps if g < 0.2]
            if not active:
                continue
            med = active[len(active) // 2]
            cont = [g for g in active if g <= med * 3.5]
            p95 = cont[int(len(cont) * 0.95)] if cont else 0.0
            jit = sum(1 for g in cont if g > med * 2.0)   # 抖动：间距超过两倍周期
            pauses = len(active) - len(cont)
            hz = (1.0 / med) if med > 0 else 0.0
            log(f"[stat] {self.name}: {count} 帧/{self.every:g}s"
                f"（{count / self.every:.0f} 帧/s），中位间隔 {med * 1000:.1f}ms"
                f"（≈{hz:.0f}Hz），连续段 p95 {p95 * 1000:.1f}ms，"
                f"抖动 {jit} 次，停顿 {pauses} 次")


# ---------------- 按钮映射 ----------------
WPARAM_TO_BTN = {
    WM_LBUTTONDOWN: "ldown", WM_LBUTTONUP: "lup",
    WM_RBUTTONDOWN: "rdown", WM_RBUTTONUP: "rup",
    WM_MBUTTONDOWN: "mdown", WM_MBUTTONUP: "mup",
    WM_XBUTTONDOWN: "xdown", WM_XBUTTONUP: "xup",
}
BTN_TO_FLAGS = {
    "ldown": MOUSEEVENTF_LEFTDOWN, "lup": MOUSEEVENTF_LEFTUP,
    "rdown": MOUSEEVENTF_RIGHTDOWN, "rup": MOUSEEVENTF_RIGHTUP,
    "mdown": MOUSEEVENTF_MIDDLEDOWN, "mup": MOUSEEVENTF_MIDDLEUP,
    "xdown": MOUSEEVENTF_XDOWN, "xup": MOUSEEVENTF_XUP,
    # 侧键（前进/后退、多键鼠标的第 4/5 键）：注入时必须带 XBUTTONn，否则系统不认
    "x1down": MOUSEEVENTF_XDOWN, "x1up": MOUSEEVENTF_XUP,
    "x2down": MOUSEEVENTF_XDOWN, "x2up": MOUSEEVENTF_XUP,
}


def btn_mouse_data(code: str, fallback: int = 0) -> int:
    """x1*/x2* 需要 XBUTTON1/XBUTTON2 才会被 SendInput 当成第 4/5 键。"""
    if code.startswith("x1"):
        return XBUTTON1
    if code.startswith("x2"):
        return XBUTTON2
    return int(fallback or 0)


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
        self.n_off = 0                # 有补偿量的 tick 数（占比即「预测量」）
        self.sum_off = 0.0            # |补偿| 累计，用来报平均补偿像素
        self.off_active = False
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
            if not self.q:
                self.play_t = now        # 空闲：播放时钟跟回墙钟，别跑到前面去
                return
            self.n_tick += 1             # 分母：有帧可播的 tick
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
            # 预测补偿：缓冲 delay 意味着「现在播的是 delay 之前的位置」，
            # 用卡尔曼估的速度把它往前推，视觉上追平主机当前指针。
            ox = oy = 0.0
            if self.predict is not None:
                ox, oy = self.predict.offset(self.delay + 0.0015)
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
                WinInput.move_to(ix, iy)
                self.emitted = (ix, iy)
                self.n_inject += 1
            if not self.q:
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
            self.n_in = self.n_inject = self.n_late = 0
            self.n_tick = self.n_starve = 0
            self.max_depth = 0
            self.n_off = 0
            self.sum_off = 0.0
            starve = (n_starve / n_tick) if n_tick else 0.0
            # 缓冲厚度自寻优（AIMD，避免来回震荡）：
            # 老是播到「没帧可播」就 +3ms，一直不饿就 -1ms。
            # 这是「丝滑」与「跟手」之间唯一的旋钮。
            if self.fixed_delay is None:
                floor = max(0.006, self.base * 0.9)
                if starve > 0.01:
                    self.delay = min(self.delay + 0.003, 0.030)
                elif starve < 0.001:
                    self.delay = max(self.delay - 0.001, floor)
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
        return line


class ClipSync:
    """双向剪贴板文本同步，带回环抑制。"""

    def __init__(self, send_fn, log_fn=log):
        self.send = send_fn
        self.log = log_fn
        self.lock = threading.Lock()
        self.seq = WinInput.clipboard_seq()
        self.text = WinInput.clipboard_get()
        self.suppress_seq = None
        self.stop = threading.Event()

    def apply_remote(self, text: str):
        if not isinstance(text, str) or len(text) > 2_000_000:
            return
        with self.lock:
            WinInput.clipboard_set(text)
            self.seq = WinInput.clipboard_seq()
            self.suppress_seq = self.seq
            self.text = text

    def loop(self):
        while not self.stop.is_set():
            try:
                seq = WinInput.clipboard_seq()
                with self.lock:
                    if seq != self.seq:
                        self.seq = seq
                        if self.suppress_seq is not None and seq == self.suppress_seq:
                            self.suppress_seq = None
                        else:
                            text = WinInput.clipboard_get()
                            if text and text != self.text:
                                self.text = text
                                self.send({"t": "clip", "text": text})
            except Exception as e:
                self.log(f"[clip] 读取剪贴板异常: {e}")
            self.stop.wait(0.35)


# ==================== 服务端 ====================
class Server:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.port = int(cfg.get("port", 9999))
        self.secret = str(cfg.get("secret") or "")
        self.side = str(cfg.get("peer_side", "right")).lower()
        self.sens = float(cfg.get("sensitivity", 1.0))
        self.w, self.h = WinInput.screen_size()
        self.pw, self.ph = int(cfg.get("peer_width", 0)), int(cfg.get("peer_height", 0))
        self.active = "local"
        self.vx, self.vy = WinInput.cursor_pos()
        self.last_phys = (self.vx, self.vy)
        self.conn: Connection | None = None
        self.hooks = None
        self.peer_proto = 1      # 握手后确定；<2 的老副机只能收相对位移
        self.hide_cursor = cfg.get("hide_local_cursor", True) is not False
        self.raw_stat = RateStat("主机原始位移")
        self._frac_sy = 0.0     # 纵向按副机分辨率缩放时的小数余量
        self.rtt = None         # 往返时延（秒），对端回报后才有效
        self.peer_hz = None     # 副机最近的注入帧率
        self.axis_scale = cfg.get("match_peer_scale", False) is True
        self.suppress_raw_until = 0.0
        self._frac_x = 0.0
        self._frac_y = 0.0
        self.last_pong = time.monotonic()
        self.stop = threading.Event()
        self.clip = ClipSync(self._send)
        self.lock = threading.Lock()

    # ---------- 网络 ----------
    def _send(self, obj: dict) -> bool:
        c = self.conn
        return bool(c and c.alive and c.send(obj))

    def _on_msg(self, m: dict):
        t = m.get("t")
        if t == "hello":
            if not self.secret or m.get("secret") != self.secret:
                log("[net] 客户端密钥不匹配或本机未配置密钥，拒绝")
                return False
            self.peer_proto = int(m.get("proto", 1) or 1)
            pw = int(m.get("w", 0) or 0)
            ph = int(m.get("h", 0) or 0)
            if pw > 0 and ph > 0:
                self.pw, self.ph = pw, ph
            log(f"[net] 客户端接入，屏幕 {self.pw}x{self.ph}，位置={self.side}，"
                f"协议 v{self.peer_proto}"
                f"（{'绝对坐标+时间戳' if self.peer_proto >= 2 else '相对位移，建议升级副机'}）")
            self._send({"t": "hello_ack", "w": self.w, "h": self.h, "proto": PROTO})
            self.last_pong = time.monotonic()
        elif t == "pong":
            now = time.monotonic()
            self.last_pong = now
            try:
                if m.get("ts"):
                    self.rtt = max(0.0, time.perf_counter() - float(m["ts"]))
                if m.get("hz") is not None:
                    self.peer_hz = int(m["hz"])
            except (TypeError, ValueError):
                pass
        elif t == "clip":
            self.clip.apply_remote(m.get("text", ""))

    def _on_close(self):
        log("[net] 客户端断开，已释放控制")
        with self.lock:
            self.conn = None
        self.force_local("客户端断开")

    def _listen(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", self.port))
        except OSError as e:
            log(f"[net] 端口 {self.port} 绑定失败：{e}（可能被其他程序占用，或权限不足）")
            return
        s.listen(1)
        s.settimeout(0.5)
        log(f"[net] 监听 0.0.0.0:{self.port}，等待客户端连接…")
        hint = firewall_hint()
        if hint:
            log(hint)
        while not self.stop.is_set():
            try:
                cli, addr = s.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception as e:
                log(f"[net] accept 异常: {e}")
                continue
            with self.lock:
                if self.conn and self.conn.alive:
                    cli.close()
                    continue
                try:
                    cli.settimeout(None)   # 先转阻塞模式，再交给接收线程
                except OSError:
                    pass
                self.conn = Connection(cli, self._on_msg, self._on_close, log)
                self.conn.start()
            log(f"[net] 已接受 {addr[0]}:{addr[1]}")
        s.close()

    def _heartbeat(self):
        while not self.stop.is_set():
            self._send({"t": "ping", "ts": time.perf_counter()})
            if time.monotonic() - self.last_pong > 8.0 and self.active == "peer":
                log("[net] 心跳超时，释放控制")
                self.force_local("心跳超时")
            self.stop.wait(2.0)

    def _link_stat(self):
        """控制对端时打一行链路指标：RTT + 副机实际注入帧率。"""
        while not self.stop.is_set():
            self.stop.wait(5.0)
            c = self.conn
            if c and c.alive and self.active == "peer":
                rtt = f"{self.rtt * 1000:.1f}ms" if self.rtt is not None else "未知（副机版本旧）"
                hz = f"{self.peer_hz} 帧/s" if self.peer_hz is not None else "未知（副机版本旧）"
                log(f"[stat] 链路：RTT {rtt}，副机注入 {hz}")

    # ---------- 跨屏切换 ----------
    def _cursor_hidden(self, hidden: bool) -> None:
        """控制权在对端时把本机光标藏起来，避免它悬在旧屏幕上。"""
        if not self.hide_cursor or self.hooks is None:
            return
        if hidden:
            try:
                with open(CURSOR_FLAG, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
            except OSError:
                pass
        try:
            self.hooks.set_cursor_hidden(hidden)
        except Exception as e:
            log(f"[cursor] 切换本机光标失败: {e}")
        if not hidden:
            try:
                os.remove(CURSOR_FLAG)
            except OSError:
                pass

    def _yscale(self) -> float:
        return max(0.01, (self.ph - 1) / max(1, self.h - 1)) if self.ph else 1.0

    def _peer_y(self) -> int:
        return clamp(int(self.vy * self._yscale()), 0, max(0, self.ph - 1))

    def switch_to_peer(self):
        if not (self.conn and self.conn.alive):
            return
        self.active = "peer"
        px = 0 if self.side == "right" else max(0, self.pw - 1)
        self._send({"t": "abs", "x": px, "y": self._peer_y()})
        self._send({"t": "focus"})
        self._cursor_hidden(True)
        log(f">>> 鼠标进入对端屏幕 ({self.side})")

    def switch_to_local(self):
        self._cursor_hidden(False)
        self.active = "local"
        x = self.w - 1 if self.side == "right" else 0
        y = clamp(self.vy, 0, self.h - 1)
        self.suppress_raw_until = time.perf_counter() + 0.08
        WinInput.warp_cursor(x, y, magic=True)
        self.last_phys = (x, y)
        self.vx, self.vy = x, y
        self._send({"t": "unfocus"})
        log("<<< 鼠标返回本机屏幕")

    def force_local(self, reason: str = ""):
        self._cursor_hidden(False)
        if self.active != "local":
            self.active = "local"
            x = self.w // 2
            y = self.h // 2
            self.suppress_raw_until = time.perf_counter() + 0.1
            WinInput.warp_cursor(x, y, magic=True)
            self.last_phys = (x, y)
            self.vx, self.vy = x, y
        log(f"[release] 已释放控制{('：' + reason) if reason else ''}")

    # ---------- 钩子回调 ----------
    def on_mouse(self, wparam, info, extra):
        if extra == MAGIC:
            return False  # 自己 warp 的事件放行，不参与逻辑
        if self.active != "peer":
            return False  # 本机屏幕，正常处理
        c = self.conn
        if not (c and c.alive):
            return True
        if wparam in WPARAM_TO_BTN:
            btn = WPARAM_TO_BTN[wparam]
            data = 0
            if wparam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
                hi = (int(info.mouseData) >> 16) & 0xFFFF
                btn = ("x1" if hi == XBUTTON1 else "x2") + ("down" if wparam == WM_XBUTTONDOWN else "up")
                data = XBUTTON1 if hi == XBUTTON1 else XBUTTON2
            c.send({"t": "btn", "code": btn, "data": data})
        elif wparam in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
            delta = ctypes.c_short((int(info.mouseData) >> 16) & 0xFFFF).value
            c.send({"t": "wheel", "d": delta, "h": wparam == WM_MOUSEHWHEEL})
        return True  # 拦截，避免本机响应

    def on_key(self, wparam, info):
        vk = int(info.vkCode)
        up = bool(int(info.flags) & LLKHF_UP)
        ext = bool(int(info.flags) & LLKHF_EXTENDED)
        # 紧急解锁：Ctrl+Alt+Shift+End
        if vk == VK_END and not up and WinInput.key_down(VK_CONTROL) and \
                WinInput.key_down(VK_MENU) and WinInput.key_down(VK_SHIFT):
            self.force_local("紧急解锁热键")
            return True
        if self.active == "peer":
            c = self.conn
            if c and c.alive:
                c.send({"t": "key", "vk": vk, "scan": int(info.scanCode),
                        "ext": ext, "up": up})
            return True
        return False

    def on_raw(self, dx, dy):
        if time.perf_counter() < self.suppress_raw_until:
            return
        c = self.conn
        if not (c and c.alive):
            return
        self.raw_stat.hit()
        fx = dx * self.sens + self._frac_x
        fy = dy * self.sens + self._frac_y
        dx = int(fx)
        dy = int(fy)
        self._frac_x = fx - dx
        self._frac_y = fy - dy
        if dx == 0 and dy == 0:
            return

        if self.active == "local":
            px, py = WinInput.cursor_pos()
            if (px, py) != self.last_phys:
                self.vx, self.vy = px, py
                self.last_phys = (px, py)
            else:
                # 光标被屏幕边缘卡住，用原始位移继续推进
                self.vx += dx
                self.vy = clamp(self.vy + dy, 0, self.h - 1)
            crossed = (self.side == "right" and self.vx >= self.w) or \
                      (self.side == "left" and self.vx < 0)
            if crossed:
                self.switch_to_peer()
            return

        # 控制对端：更新虚拟坐标并向客户端发送相对位移
        self.vx += dx
        self.vy = clamp(self.vy + dy, 0, self.h - 1)
        back = (self.side == "right" and self.vx < self.w) or \
               (self.side == "left" and self.vx >= 0)
        if back:
            self.switch_to_local()
            return
        # 限制在对端屏幕范围内
        if self.side == "right":
            self.vx = min(self.vx, self.w + max(0, self.pw - 1))
        else:
            self.vx = max(self.vx, -max(0, self.pw - 1))
        # 绝对坐标：副机指针位置 = 主机指针位置的映射，不经过副机的指针加速度，
        # 也不会有逐帧取整的累积误差；时间戳让副机按真实采样节奏播放。
        if self.peer_proto >= 2 and self.pw > 0 and self.ph > 0:
            px = (self.vx - self.w) if self.side == "right" else (self.pw - 1 + self.vx)
            py = int(round(self.vy * self._yscale())) if self.axis_scale else int(self.vy)
            c.send({"t": "mov",
                    "x": clamp(px, 0, self.pw - 1),
                    "y": clamp(py, 0, self.ph - 1),
                    "ts": time.perf_counter()})
            return
        # 纵向缩放：默认 1:1（和横向一致、跟手且各向同性）；
        # 需要「整块高度对整块高度」的等比映射时把 match_peer_scale 打开
        if self.axis_scale:
            fy = dy * self._yscale() + self._frac_sy
            scaled_dy = int(fy)
            self._frac_sy = fy - scaled_dy
        else:
            scaled_dy = dy
        if dx or scaled_dy:
            c.send({"t": "rel", "dx": dx, "dy": scaled_dy})

    # ---------- 启动 ----------
    def run(self):
        hooks = HookEngine(self.on_mouse, self.on_key, self.on_raw, log)
        self.hooks = hooks
        hooks.start()
        if not hooks.wait_ready():
            log("[hook] 钩子安装失败，无法启动服务端")
            self.stop.set()
            return
        threading.Thread(target=self.clip.loop, daemon=True, name="clip").start()
        threading.Thread(target=self._listen, daemon=True, name="listen").start()
        threading.Thread(target=self._heartbeat, daemon=True, name="hb").start()
        threading.Thread(target=self.raw_stat.loop, daemon=True, name="stat").start()
        threading.Thread(target=self._link_stat, daemon=True, name="linkstat").start()
        log(f"服务端就绪：本机 {self.w}x{self.h}，对端位于{self.side}侧")
        log("紧急解锁：Ctrl + Alt + Shift + End ；Ctrl+C 退出")
        try:
            while not self.stop.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop.set()
            hooks.stop()
            self.raw_stat.stop.set()
            if self.conn:
                self.conn.close()
            self.clip.stop.set()
            log("服务端已退出")


# ==================== 客户端 ====================
class Client:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.port = int(cfg.get("port", 9999))
        self.host = str(cfg.get("server_ip", "127.0.0.1"))
        self.secret = str(cfg.get("secret") or "")
        self.w, self.h = WinInput.screen_size()
        self.conn: Connection | None = None
        self.stop = threading.Event()
        self.rel_stat = RateStat("副机收到位移")
        self._rel_n = 0
        self._rel_t0 = time.perf_counter()
        self.pacer: MotionPacer | None = None
        self.server_proto = 1
        self._unknown_btns: set[str] = set()
        # 不被控制时隐藏本机光标（副机没有自己的键鼠时，留个假指针只会干扰视线）
        self.hide_cursor = cfg.get("hide_cursor_when_idle", True) is not False
        self._cursor_hidden = False
        self._hide_at = 0.0
        self._hidden_since = 0.0
        self._local_act = 0.0
        self._recent_dv = deque(maxlen=128)
        self.watcher = None
        self.clip = ClipSync(lambda o: bool(self.conn and self.conn.send(o)), log)

    def _on_msg(self, m: dict):
        t = m.get("t")
        if t == "hello_ack":
            self.server_proto = int(m.get("proto", 1) or 1)
            log(f"[net] 已握手，服务端屏幕 {m.get('w')}x{m.get('h')}，协议 v{self.server_proto}")
        elif t == "mov":
            self._count_motion()
            x = clamp(int(m.get("x", 0)), 0, max(0, self.w - 1))
            y = clamp(int(m.get("y", 0)), 0, max(0, self.h - 1))
            if self.pacer is not None:
                self.pacer.push(x, y, m.get("ts"))
            else:
                WinInput.move_to(x, y)
        elif t == "rel":
            self._count_motion()
            dx, dy = int(m.get("dx", 0)), int(m.get("dy", 0))
            if self.pacer is not None:
                self.pacer.push_rel(dx, dy, m.get("ts"))
            else:
                WinInput.move_rel(dx, dy, magic=True)
        elif t == "abs":
            x = clamp(int(m.get("x", 0)), 0, max(0, self.w - 1))
            y = clamp(int(m.get("y", 0)), 0, max(0, self.h - 1))
            if self.pacer is not None:
                self.pacer.snap(x, y)
            else:
                WinInput.move_abs(int(x * 65535 / max(1, self.w - 1)),
                                  int(y * 65535 / max(1, self.h - 1)))
        elif t == "btn":
            code = m.get("code", "")
            flags = BTN_TO_FLAGS.get(code)
            if flags:
                if self.pacer is not None:
                    self.pacer.flush()   # 先把指针落到最新位置，再点
                WinInput.button(flags, btn_mouse_data(code, int(m.get("data", 0))))
            elif code not in self._unknown_btns:
                # 上一次「主机发 x1/x2、副机只认 xdown/xup」的 bug 就是在这里被静默吞掉的，
                # 现在遇到不认识的按钮码必须留一行日志，别再让功能失效看起来像没按
                self._unknown_btns.add(code)
                log(f"[btn] 未知按钮指令 {code!r}，已忽略（主机与本机版本可能不一致）")
        elif t == "wheel":
            if self.pacer is not None:
                self.pacer.flush()
            WinInput.wheel(int(m.get("d", 0)), bool(m.get("h")))
        elif t == "key":
            WinInput.key(int(m.get("vk", 0)), int(m.get("scan", 0)),
                         bool(m.get("ext")), bool(m.get("up")))
        elif t == "clip":
            self.clip.apply_remote(m.get("text", ""))
        elif t == "ping":
            if self.conn:
                now = time.perf_counter()
                elapsed = now - self._rel_t0
                hz = int(self._rel_n / elapsed) if elapsed > 0.05 else 0
                self._rel_n = 0
                self._rel_t0 = now
                self.conn.send({"t": "pong", "ts": m.get("ts"), "hz": hz})
        elif t == "focus":
            # 每次接管前先清掉上次可能残留的按住状态（Ctrl/Shift/鼠标键）
            self._release_stuck()
            self._cancel_hide()
            self._own_cursor(False)
        elif t == "unfocus":
            self._release_stuck()
            self._schedule_hide()

    # 可能被「按住后跨屏」卡住的修饰键（用左右分开的虚拟键，避免通用 VK 状态异常）
    _STICKY_VKS = (0xA2, 0xA3, 0xA0, 0xA1, 0xA4, 0xA5, 0x5B, 0x5C)

    def _release_stuck(self):
        """松开副机上可能还按着的键/鼠标键。

        没有这一步，主机按住 Ctrl（或右键拖拽、侧键）时鼠标滑回本机，
        副机就会一直保持按下状态，表现为「Ctrl 粘住」「一直拖选」。
        """
        if self.pacer is not None:
            self.pacer.flush()
        for vk in self._STICKY_VKS:
            try:
                WinInput.key(vk, 0, False, True)
            except Exception:
                pass
        for data in (XBUTTON1, XBUTTON2):
            try:
                WinInput.button(MOUSEEVENTF_XUP, data)
            except Exception:
                pass
        for flags in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP):
            try:
                WinInput.button(flags, 0)
            except Exception:
                pass

    def _on_close(self):
        log("[net] 与服务端断开，重连中…")
        self.conn = None
        self._cancel_hide()
        self._own_cursor(False)

    # ---------- 副机本机光标：不被控制时就藏起来 ----------
    # 主机推回自己屏幕后，副机屏幕上会留一个不再被任何人控制的指针（和主机那边
    # 「鼠标悬停在屏幕边」是一模一样的问题，只是发生在另一端）。这里在「失去控制权」
    # 之后把副机指针也藏掉，等再次接管/检测到本机真人操作时立刻放回来。
    def _schedule_hide(self):
        if not self.hide_cursor:
            return
        self._hide_at = time.perf_counter() + 0.20   # 防抖：在边缘来回蹭不要反复闪

    def _cancel_hide(self):
        self._hide_at = 0.0

    def _own_cursor(self, hidden: bool):
        if not self.hide_cursor or hidden == self._cursor_hidden:
            return
        import win32input as _w
        try:
            if hidden:
                try:
                    with open(CURSOR_FLAG, "w", encoding="utf-8") as f:
                        f.write(str(os.getpid()))
                except OSError:
                    pass
                n = _w.hide_system_cursors()
                msg = f"副机光标已隐藏（透明系统光标 {n} 个）"
            else:
                try:
                    os.remove(CURSOR_FLAG)
                except OSError:
                    pass
                ok = _w.restore_system_cursors()
                msg = f"副机光标已恢复（重载方案={'OK' if ok else '失败'}）"
            # 换完位图必须让系统重画一次。单纯「原地 warp」有时不会刷新（位置没变，
            # 系统认为无事可做），先挪 1px 再挪回来，保证新位图真的落到屏幕上。
            x, y = WinInput.cursor_pos()
            WinInput.warp_cursor(x + 1, y, magic=True)
            WinInput.warp_cursor(x, y, magic=True)
            self._cursor_hidden = hidden
            if hidden:
                self._hidden_since = time.perf_counter()
            log(f"[cursor] {msg}")
        except Exception as e:
            log(f"[cursor] 副机光标切换异常: {e}")

    def _cursor_watchdog(self):
        """执行延迟隐藏；并在「本机真人动了鼠标」时立刻把指针放回来。

        用 Raw Input（只报物理设备，注入的 SendInput / SetCursorPos 不会出现）
        判断真人操作，比 GetLastInputInfo 可靠——后者在本机实测恒等于 GetTickCount，
        根本分不出「有人动」和「没人动」。
        """
        while not self.stop.is_set():
            self.stop.wait(0.05)
            now = time.perf_counter()
            if self._hide_at and now >= self._hide_at:
                self._hide_at = 0.0
                self._own_cursor(True)
            if self._cursor_hidden and self._local_act > self._hidden_since:
                # 藏起来之后又收到物理位移 → 真人碰了这台机器，把指针放回来
                self._local_act = 0.0
                log("[cursor] 检测到副机本机鼠标活动，恢复光标")
                self._own_cursor(False)

    def _on_local_input(self, dx: int, dy: int):
        """Raw Input 只报物理设备：这里判「真人在动副机自己的鼠标/触摸板」。

        高 DPI 鼠标静止时也可能偶尔报 ±1px 抖动，所以不拿单次事件当准，
        要求 250ms 内累计位移 >= 3px 才算真人操作，否则藏起来的光标会被抖回来。
        """
        if not (dx or dy):
            return
        now = time.perf_counter()
        self._recent_dv.append((now, abs(dx) + abs(dy)))
        while self._recent_dv and now - self._recent_dv[0][0] > 0.25:
            self._recent_dv.popleft()
        if sum(d for _, d in self._recent_dv) >= 3:
            self._local_act = now

    def _count_motion(self):
        self.rel_stat.hit()
        self._rel_n += 1

    def _make_pacer(self) -> "MotionPacer | None":
        mode = self.cfg.get("motion_pacing", "auto")
        if mode is False or (isinstance(mode, (int, float)) and not isinstance(mode, bool) and mode <= 0):
            log("[pace] 位移播放已关闭（逐帧直通，延迟最低但不抗抖动）")
            return None
        if str(mode).strip().lower() in ("false", "off", "no", "0"):
            log("[pace] 位移播放已关闭（逐帧直通，延迟最低但不抗抖动）")
            return None
        delay = None
        if isinstance(mode, (int, float)) and not isinstance(mode, bool):
            delay = float(mode)          # 固定播放延迟（毫秒）
        p = MotionPacer(log, delay, self.cfg.get("motion_predict", "auto"))
        p.start()
        how = f"固定 {delay:g}ms" if delay is not None else "自适应延迟"
        pred = p.predict
        if pred is not None:
            ph = (pred.horizon * 1000.0) if pred.horizon > 0 else 0.0
            pdesc = f"开（补偿 {ph:g}ms 滞后，增益 {pred.gain:g}）" if ph else "开（随时间自适应）"
        else:
            pdesc = "关"
        log(f"[pace] 位移播放已开启（{how}）：到达抖动会被队列吸收，"
            f"副机指针按主机真实节奏匀速走；觉得不跟手把 motion_pacing 设为 false")
        log(f"[predict] 轨迹预测 {pdesc}；觉得「发飘/过冲」把 motion_predict 设为 false")
        return p

    def _pace_stat(self):
        while not self.stop.is_set():
            self.stop.wait(5.0)
            p = self.pacer
            if p is not None:
                line = p.stat_line()
                if line:
                    log(line)

    def run(self):
        threading.Thread(target=self.clip.loop, daemon=True, name="clip").start()
        threading.Thread(target=self.rel_stat.loop, daemon=True, name="stat").start()
        self.pacer = self._make_pacer()
        if self.pacer is not None:
            threading.Thread(target=self._pace_stat, daemon=True, name="pacestat").start()
        if self.hide_cursor:
            # 只注册 Raw Input（不装钩子）：拿物理位移判断「真人是否在动这台机器」
            self.watcher = HookEngine(lambda *a: False, lambda *a: False,
                                      self._on_local_input, log, install_hooks=False)
            self.watcher.start()
            self.watcher.wait_ready(2)
            threading.Thread(target=self._cursor_watchdog, daemon=True,
                             name="cursorwd").start()
            log("[cursor] 副机不被控制时隐藏本机指针；本机鼠标一动立即恢复")
        log(f"客户端就绪：本机 {self.w}x{self.h}，连接 {self.host}:{self.port}")
        log("Ctrl+C 退出")
        while not self.stop.is_set():
            try:
                c = connect_with_retry(self.host, self.port, self._on_msg,
                                       self._on_close, log, self.stop)
                self.conn = c
                c.send({"t": "hello", "secret": self.secret,
                        "w": self.w, "h": self.h, "proto": PROTO})
                c.wait()
            except RuntimeError:
                break
            except Exception as e:
                log(f"[net] 异常: {e}")
                self.stop.wait(1.0)
        self.stop.set()
        self._cancel_hide()
        self._own_cursor(False)
        if self.watcher is not None:
            self.watcher.stop()
        self.clip.stop.set()
        self.rel_stat.stop.set()
        if self.pacer is not None:
            self.pacer.stop.set()
            self.pacer.wake.set()
        log("客户端已退出")


# ==================== 自测 ====================
def cursor_test(seconds: float = 6.0) -> bool:
    """独立验证「本机光标隐藏」是否生效：运行后 6 秒内指针应消失再出现。"""
    log("=== 光标隐藏自测：接下来 6 秒内本机鼠标指针应该消失 ===")
    eng = HookEngine(lambda *a: False, lambda *a: False, lambda *a: None, log)
    eng.start()
    if not eng.wait_ready(3):
        log("[cursor] 钩子线程未就绪，自测中止")
        return False
    eng.set_cursor_hidden(True)
    log(f"[cursor] 隐藏请求已发出，visible={cursor_showing()}（应为 False）")
    time.sleep(seconds)
    eng.set_cursor_hidden(False)
    log(f"[cursor] 已恢复，visible={cursor_showing()}（应为 True）")
    eng.stop()
    eng.join(2)
    return True


def selftest():
    import ctypes as _ct
    from win32input import RAWINPUT, RAWINPUTDEVICE, MSLLHOOKSTRUCT, KBDLLHOOKSTRUCT

    log("=== 自测开始 ===")
    log(f"屏幕: {WinInput.screen_size()}")
    log(f"INPUT 结构: {_ct.sizeof(INPUT)} 字节")
    assert _ct.sizeof(INPUT) in (28, 40), "INPUT 结构大小异常"
    assert _ct.sizeof(MSLLHOOKSTRUCT) > 0 and _ct.sizeof(KBDLLHOOKSTRUCT) > 0
    assert _ct.sizeof(RAWINPUTDEVICE) > 0 and _ct.sizeof(RAWINPUT) > 0
    pos = WinInput.cursor_pos()
    log(f"当前光标: {pos}")
    seq = WinInput.clipboard_seq()
    log(f"剪贴板序号: {seq}")

    # 协议回环
    import protocol as _p
    obj = {"t": "rel", "dx": 5, "dy": -3, "s": "中文"}
    data = _p.encode(obj)
    import socket as _s
    a, b = _s.socketpair()
    a.sendall(data)
    got = []
    _p.decode_stream(b, lambda x: (got.append(x), False)[1])
    assert got and got[0] == obj, "协议回环失败"
    log("协议回环: OK")

    # 侧键（前进/后退 = 第 4/5 键）映射：主机发 x1down/x2down，
    # 副机必须按 XBUTTON1/XBUTTON2 注入，否则浏览器里点了没反应
    assert BTN_TO_FLAGS["x1down"] == MOUSEEVENTF_XDOWN and BTN_TO_FLAGS["x1up"] == MOUSEEVENTF_XUP
    assert BTN_TO_FLAGS["x2down"] == MOUSEEVENTF_XDOWN and BTN_TO_FLAGS["x2up"] == MOUSEEVENTF_XUP
    assert btn_mouse_data("x1down") == XBUTTON1 and btn_mouse_data("x2up") == XBUTTON2
    assert btn_mouse_data("ldown") == 0 and btn_mouse_data("x1down", 9) == XBUTTON1
    log("侧键映射(前进/后退): OK")

    # 端到端：主机钩子回调 → JSON 消息 → 副机消息处理 → SendInput 参数
    class _FakeConn:
        alive = True

        def __init__(self):
            self.sent = []

        def send(self, obj):
            self.sent.append(obj)
            return True

    srv = Server({"role": "server", "port": 9999, "secret": "x"})
    srv.conn = _FakeConn()
    srv.active = "peer"
    srv.peer_proto = 2
    srv.pw, srv.ph = WinInput.screen_size()
    info = MSLLHOOKSTRUCT()
    info.mouseData = XBUTTON2 << 16          # 高字 = 哪个 X 键
    srv.on_mouse(WM_XBUTTONDOWN, info, 0)
    srv.on_mouse(WM_XBUTTONUP, info, 0)
    info.mouseData = ctypes.c_uint32(-120 << 16).value
    srv.on_mouse(WM_MOUSEHWHEEL, info, 0)
    sent = srv.conn.sent
    assert [m.get("code") for m in sent[:2]] == ["x2down", "x2up"], sent
    assert all(m.get("data") == XBUTTON2 for m in sent[:2]), sent
    assert sent[2]["t"] == "wheel" and sent[2]["h"] is True and sent[2]["d"] == -120, sent

    injected = []
    real_button = WinInput.button
    WinInput.button = staticmethod(lambda flags, data=0: injected.append((flags, data)))
    try:
        cli = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999,
                      "motion_pacing": False})
        cli.pacer = None
        for m in sent:
            cli._on_msg(m)
    finally:
        WinInput.button = real_button
    assert injected[:2] == [(MOUSEEVENTF_XDOWN, XBUTTON2), (MOUSEEVENTF_XUP, XBUTTON2)], injected
    log("端到端 侧键/横向滚轮路由: OK")

    # 剪贴板写入读回（恢复原内容）
    old = WinInput.clipboard_get()
    marker = "KVM_SELFTEST_" + str(int(time.time()))
    WinInput.clipboard_set(marker)
    assert WinInput.clipboard_get() == marker, "剪贴板写入失败"
    if old:
        WinInput.clipboard_set(old)
    log("剪贴板读写: OK")

    # 钩子与 Raw Input 初始化（安装后立即卸载）
    events = {"mouse": 0, "key": 0, "raw": 0}
    eng = HookEngine(lambda *a: events.__setitem__("mouse", events["mouse"] + 1) or False,
                     lambda *a: events.__setitem__("key", events["key"] + 1) or False,
                     lambda *a: events.__setitem__("raw", events["raw"] + 1),
                     log)
    eng.start()
    ok = eng.wait_ready(3)
    log(f"钩子安装: {'OK' if ok else '失败'}")
    eng.stop()
    eng.join(3)
    log("=== 自测通过 ===")
    return ok


VK_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "CapsLock",
    0x1B: "Esc", 0x20: "Space", 0x21: "PageUp", 0x22: "PageDown", 0x23: "End",
    0x24: "Home", 0x25: "←", 0x26: "↑", 0x27: "→", 0x28: "↓",
    0x2C: "PrintScreen", 0x2D: "Insert", 0x2E: "Delete",
    0x5B: "左Win", 0x5C: "右Win", 0x5D: "Menu",
    0x90: "NumLock", 0x91: "ScrollLock",
    0xA0: "左Shift", 0xA1: "右Shift", 0xA2: "左Ctrl", 0xA3: "右Ctrl",
    0xA4: "左Alt", 0xA5: "右Alt",
    0xA6: "浏览器后退", 0xA7: "浏览器前进", 0xA8: "浏览器刷新",
    0xA9: "浏览器停止", 0xAA: "浏览器搜索", 0xAB: "浏览器收藏",
    0xAC: "浏览器主页",
    0xAD: "静音", 0xAE: "音量-", 0xAF: "音量+",
    0xB0: "下一曲", 0xB1: "上一曲", 0xB2: "停止播放", 0xB3: "播放/暂停",
    0xB4: "启动邮件", 0xB5: "启动媒体", 0xB6: "启动应用1", 0xB7: "启动应用2",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
    0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}


def vk_name(vk: int) -> str:
    if 0x30 <= vk <= 0x39:
        return chr(vk)
    if 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"小键盘{vk - 0x60}"
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    return VK_NAMES.get(vk, f"VK_{vk:#04x}")


def buttontest(seconds: float = 0.0):
    """逐条打印物理鼠标键 / 键盘键的「真实形态」，用来确认多功能键到底发的是什么。

    按一下鼠标侧键或雷蛇/罗技的宏键，看输出：
      XBUTTON1/XBUTTON2      → 标准第 4/5 键，跨屏会转发成前进/后退
      键盘事件 + injected=1  → 驱动把按键映射成了键盘宏，走键盘转发
      什么都没有             → 固件级按键（DPI/灯效/板载配置）或被厂商软件独占，转发不了
    """
    mouse_names = {
        WM_LBUTTONDOWN: "左键按下", WM_LBUTTONUP: "左键抬起",
        WM_RBUTTONDOWN: "右键按下", WM_RBUTTONUP: "右键抬起",
        WM_MBUTTONDOWN: "中键按下", WM_MBUTTONUP: "中键抬起",
        WM_MOUSEWHEEL: "滚轮", WM_MOUSEHWHEEL: "横向滚轮",
    }
    stat = {"x": 0, "key": 0, "macro": 0, "other": 0, "move": 0}

    def on_mouse(wparam, info, extra):
        data = int(info.mouseData)
        if wparam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            hi = (data >> 16) & 0xFFFF
            idx = hi if hi else 0
            what = f"XBUTTON{idx}" if idx else "XBUTTON?"
            hint = "（后退/第4键）" if idx == 1 else ("（前进/第5键）" if idx == 2 else "")
            stat["x"] += 1
            log(f"[btn] {what}{hint} {'按下' if wparam == WM_XBUTTONDOWN else '抬起'}"
                f"  mouseData=0x{data:08X}  屏幕坐标=({info.pt.x},{info.pt.y})")
            return False
        if wparam in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
            delta = ctypes.c_short((data >> 16) & 0xFFFF).value
            log(f"[btn] {mouse_names[wparam]} {delta:+d}"
                f"（{'横向' if wparam == WM_MOUSEHWHEEL else '纵向'}）")
            stat["other"] += 1
            return False
        if wparam in mouse_names:
            log(f"[btn] {mouse_names[wparam]}  ({info.pt.x},{info.pt.y})")
            stat["other"] += 1
            return False
        if wparam == WM_MOUSEMOVE:      # 只计数，不刷屏
            stat["move"] += 1
        return False

    def on_key(wparam, info):
        vk = int(info.vkCode)
        flags = int(info.flags)
        up = bool(flags & LLKHF_UP)
        injected = bool(flags & 0x10)          # LLKHF_INJECTED
        scan = int(info.scanCode)
        if injected:
            stat["macro"] += 1
        stat["key"] += 1
        log(f"[key] {vk_name(vk):<12} vk=0x{vk:02X} scan=0x{scan:02X}"
            f" {'抬起' if up else '按下'}"
            f"{' 扩展' if flags & LLKHF_EXTENDED else ''}"
            f"{' [injected 驱动宏]' if injected else ''}"
            f"{'  ← 无扫描码，注入时走虚拟键' if scan == 0 else ''}")
        return False

    eng = HookEngine(on_mouse, on_key, lambda dx, dy: None, log)
    eng.start()
    if not eng.wait_ready(3):
        log("[btn] 钩子安装失败，无法测试")
        return False
    log("=== 按键测试开始 ===")
    log("请依次按：鼠标左/右/中键、滚轮、侧键（前进/后退），以及鼠标上的多功能键")
    log("雷蛇/罗技的宏键如果输出 [key] 且带 injected 标记，说明它走键盘转发，跨屏同样有效")
    if seconds > 0:
        log(f"{seconds:g} 秒后自动结束")
    else:
        log("按 Ctrl+C 结束（窗口版可加秒数参数：kvm.exe buttontest 20）")
    t0 = time.time()
    try:
        while True:
            time.sleep(0.1)
            if seconds > 0 and time.time() - t0 >= seconds:
                break
    except KeyboardInterrupt:
        pass
    eng.stop()
    eng.join(2)
    log(f"=== 按键测试结束 === 收到 X 键 {stat['x']} 次、键盘 {stat['key']} 次"
        f"（其中驱动注入 {stat['macro']} 次）、其它鼠标键 {stat['other']} 次")
    if stat["x"]:
        log("[btn] 结论：侧键走标准 XBUTTON，跨屏会转发成前进/后退（副机需 1.7.0+）")
    elif stat["macro"]:
        log("[btn] 结论：多功能键被驱动映射成了键盘事件，走键盘转发（同样能跨屏用）")
    elif stat["key"]:
        log("[btn] 结论：只收到普通键盘事件，没有 X 键。若侧键毫无输出，说明该键被厂商软件独占")
    else:
        log("[btn] 结论：本次没有收到任何按键。若你确实按了侧键/宏键却毫无输出，"
            "说明它由鼠标固件处理或被厂商软件独占，无法转发")
    return True


LEGACY_DEFAULT_SECRET = "wb-kvm-2026"

TEMPLATES = {
    "server": {
        "role": "server", "port": 9999, "secret": "",
        "peer_side": "right", "sensitivity": 1.0,
        "peer_width": 0, "peer_height": 0,
        "hide_local_cursor": True, "match_peer_scale": False,
    },
    "client": {
        "role": "client", "server_ip": "192.168.1.100",
        "port": 9999, "secret": "",
        # "auto"=自适应播放延迟（默认，最顺）/ 数字=固定毫秒 / false=逐帧直通（延迟最低）
        "motion_pacing": "auto",
        # 轨迹预测：用卡尔曼把「缓冲造成的一帧滞后」用速度外推补回来。
        # "auto"=跟着播放延迟走（默认）/ 数字=固定补偿毫秒 / false=关（最保守）
        "motion_predict": "auto",
        # 不被主机控制时隐藏副机本机指针（副机自己接了鼠标/触摸板要单独用时设 false）
        "hide_cursor_when_idle": True,
    },
}


def _new_secret() -> str:
    """随机生成连接密钥，避免把固定默认密钥写进公开仓库。"""
    return secrets.token_hex(8)


def _ensure_secret(cfg: dict, path: str) -> None:
    """缺少密钥、或仍是旧版固定默认密钥时，生成随机密钥并写回配置。"""
    cur = str(cfg.get("secret") or "").strip()
    if cur and cur != LEGACY_DEFAULT_SECRET:
        return
    cfg["secret"] = _new_secret()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log(f"已生成随机连接密钥: {cfg['secret']}")
        log("副机安装时请填写同一密钥，否则无法连接")
    except OSError as e:
        log(f"密钥写回配置失败: {e}（仅本次运行生效）")


def _default_cfg(role: str) -> str:
    return os.path.join(HERE, f"config_{role}.json")


def _load_cfg(role: str, path: str) -> dict:
    if not os.path.exists(path):
        tpl = TEMPLATES[role]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(tpl, f, ensure_ascii=False, indent=2)
        log(f"已生成默认配置: {path}")
        if role == "client":
            log("请先修改其中的 server_ip 为主机 IP，再重新启动客户端")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    # 老配置没有 role 字段：补上，之后托盘才能无参启动
    if not str(cfg.get("role", "")).strip() in ("server", "client"):
        cfg["role"] = _role_from_cfg(cfg, role)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    _ensure_secret(cfg, path)
    return cfg


def _role_from_cfg(cfg: dict, fallback: str = "server") -> str:
    r = str(cfg.get("role", "")).lower()
    if r in ("server", "client"):
        return r
    m = str(cfg.get("mode", "")).lower()
    if m in ("server", "client"):
        return m
    return "client" if str(cfg.get("server_ip", "")).strip() else fallback


def _peek_role(path: str) -> str | None:
    """配置已存在时先探出角色，避免把副机配置误当主机模板。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _role_from_cfg(json.load(f))
    except Exception:
        return None


def _engine_run(engine):
    try:
        engine.run()
    except Exception as e:
        log(f"运行异常: {e}")
        import traceback
        log(traceback.format_exc())


def main():
    raw = sys.argv[1:]
    relaunch = "--relaunch" in raw
    argv = [a for a in raw if not a.startswith("--")]
    cmd = argv[0].lower() if argv else ""

    # 输入链路对调度延迟敏感：把 GIL 切换间隔从 5ms 压到 0.5ms
    try:
        sys.setswitchinterval(0.0005)
    except Exception:
        pass
    # 系统默认时钟节拍 15.6ms，会把「按毫秒插值/等待」全变成 15.6ms 的大跳
    begin_precise_timing()
    heal_cursor_state()

    if cmd == "selftest":
        _attach_console()
        sys.exit(0 if selftest() else 1)

    if cmd == "cursortest":
        _attach_console()
        sys.exit(0 if cursor_test() else 1)

    if cmd == "buttontest":
        _attach_console()
        secs = 0.0
        if len(argv) > 1:
            try:
                secs = float(argv[1])
            except ValueError:
                secs = 0.0
        sys.exit(0 if buttontest(secs) else 1)

    if cmd not in ("", "tray", "server", "client"):
        _attach_console()
        print(__doc__)
        return

    role_arg = cmd if cmd in ("server", "client") else None
    cfg_path = argv[1] if len(argv) > 1 else os.path.join(HERE, "config.json")
    if not os.path.isabs(cfg_path):
        cfg_path = os.path.join(HERE, cfg_path)

    role_hint = role_arg or _peek_role(cfg_path) or "server"
    try:
        cfg = _load_cfg(role_hint, cfg_path)
    except json.JSONDecodeError as e:
        log(f"配置文件格式错误: {e}")
        _msgbox(f"配置文件格式错误：\n{e}\n\n{cfg_path}")
        return
    except OSError as e:
        log(f"配置文件读写失败: {e}")
        _msgbox(f"配置文件读写失败：\n{e}\n\n{cfg_path}")
        return

    role = role_arg or _role_from_cfg(cfg, role_hint)
    log(f"启动：{'主机（服务端）' if role == 'server' else '副机（客户端）'} · 配置 {cfg_path}")

    engine = Server(cfg) if role == "server" else Client(cfg)
    threading.Thread(target=_engine_run, args=(engine,), daemon=True, name="engine").start()

    from tray import run_tray
    run_tray(engine, role, cfg, cfg_path, log,
             allow_existing=relaunch, log_path=LOG_PATH)


if __name__ == "__main__":
    main()
