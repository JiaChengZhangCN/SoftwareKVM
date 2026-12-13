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

from protocol import Connection, connect_with_retry
from win32input import (
    INPUT, LLKHF_EXTENDED, LLKHF_UP, MAGIC, VK_CONTROL, VK_END, VK_MENU, VK_SHIFT,
    WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP, WM_SYSKEYDOWN,
    WM_SYSKEYUP, WM_XBUTTONDOWN, WM_XBUTTONUP, HookEngine, WinInput, cursor_showing,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP,
    XBUTTON1, XBUTTON2,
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
            # 只统计「连续移动」时的间隔：>200ms 视为停顿，不计入分布
            active = [g for g in gaps if g < 0.2]
            stutters = sum(1 for g in gaps if 0.02 <= g < 0.2)
            med = active[len(active) // 2] if active else 0.0
            p95 = active[int(len(active) * 0.95)] if active else 0.0
            hz = (1.0 / med) if med > 0 else 0.0
            log(f"[stat] {self.name}: {count} 帧/{self.every:g}s"
                f"（{count / self.every:.0f} 帧/s），中位间隔 {med * 1000:.1f}ms"
                f"（≈{hz:.0f}Hz），p95 {p95 * 1000:.1f}ms，"
                f"20~200ms 卡顿 {stutters} 次，最大间隔 {gap * 1000:.0f}ms")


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
}


class MotionSmoother(threading.Thread):
    """把稀疏的位移帧摊成更密的几次注入（可选，config: smooth_motion）。

    多数办公鼠标上报率 125Hz（8ms 一次），对端指针也只能 8ms 动一次。
    打开后每 4ms 走掉剩余位移的一半（单步上限 40px），观感更顺，
    代价是最多约 4ms 额外延迟 —— 追求绝对跟手就关掉。
    """

    TICK = 0.004
    MAX_STEP = 40

    def __init__(self):
        super().__init__(daemon=True, name="smooth")
        self.px = 0.0
        self.py = 0.0
        self.lock = threading.Lock()
        self.ev = threading.Event()
        self.stop = threading.Event()

    def add(self, dx: int, dy: int) -> None:
        with self.lock:
            self.px += dx
            self.py += dy
        self.ev.set()

    @classmethod
    def _step(cls, rem: float) -> int:
        if abs(rem) < 1:
            return 0
        step = rem * 0.5
        step = max(-cls.MAX_STEP, min(cls.MAX_STEP, step))
        if abs(step) < 1:
            step = 1 if rem > 0 else -1
        return int(round(step))

    def run(self) -> None:
        while not self.stop.is_set():
            self.ev.wait(0.05)
            self.ev.clear()
            while not self.stop.is_set():
                with self.lock:
                    if abs(self.px) < 1 and abs(self.py) < 1:
                        self.px = self.py = 0.0
                        break
                    sx = self._step(self.px)
                    sy = self._step(self.py)
                    self.px -= sx
                    self.py -= sy
                if sx or sy:
                    WinInput.move_rel(sx, sy, magic=True)
                time.sleep(self.TICK)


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
            pw = int(m.get("w", 0) or 0)
            ph = int(m.get("h", 0) or 0)
            if pw > 0 and ph > 0:
                self.pw, self.ph = pw, ph
            log(f"[net] 客户端接入，屏幕 {self.pw}x{self.ph}，位置={self.side}")
            self._send({"t": "hello_ack", "w": self.w, "h": self.h})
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
        self.smooth = None
        self.clip = ClipSync(lambda o: bool(self.conn and self.conn.send(o)), log)

    def _on_msg(self, m: dict):
        t = m.get("t")
        if t == "hello_ack":
            log(f"[net] 已握手，服务端屏幕 {m.get('w')}x{m.get('h')}")
        elif t == "rel":
            self.rel_stat.hit()
            self._rel_n += 1
            dx, dy = int(m.get("dx", 0)), int(m.get("dy", 0))
            if self.smooth is not None:
                self.smooth.add(dx, dy)
            else:
                WinInput.move_rel(dx, dy, magic=True)
        elif t == "abs":
            x = clamp(int(m.get("x", 0)), 0, max(0, self.w - 1))
            y = clamp(int(m.get("y", 0)), 0, max(0, self.h - 1))
            WinInput.move_abs(int(x * 65535 / max(1, self.w - 1)),
                              int(y * 65535 / max(1, self.h - 1)))
        elif t == "btn":
            code = m.get("code", "")
            flags = BTN_TO_FLAGS.get(code)
            if flags:
                WinInput.button(flags, int(m.get("data", 0)))
        elif t == "wheel":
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
            pass  # 预留：可在此时隐藏本机光标/显示提示
        elif t == "unfocus":
            pass

    def _on_close(self):
        log("[net] 与服务端断开，重连中…")
        self.conn = None

    def run(self):
        threading.Thread(target=self.clip.loop, daemon=True, name="clip").start()
        threading.Thread(target=self.rel_stat.loop, daemon=True, name="stat").start()
        if self.cfg.get("smooth_motion", False) is True:
            self.smooth = MotionSmoother()
            self.smooth.start()
            log("[smooth] 位移插值已开启（每 4ms 摊一半），如觉得不跟手可在配置里关掉")
        log(f"客户端就绪：本机 {self.w}x{self.h}，连接 {self.host}:{self.port}")
        log("Ctrl+C 退出")
        while not self.stop.is_set():
            try:
                c = connect_with_retry(self.host, self.port, self._on_msg,
                                       self._on_close, log, self.stop)
                self.conn = c
                c.send({"t": "hello", "secret": self.secret,
                        "w": self.w, "h": self.h})
                c.wait()
            except RuntimeError:
                break
            except Exception as e:
                log(f"[net] 异常: {e}")
                self.stop.wait(1.0)
        self.stop.set()
        self.clip.stop.set()
        self.rel_stat.stop.set()
        if self.smooth is not None:
            self.smooth.stop.set()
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
        "smooth_motion": False,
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
    heal_cursor_state()

    if cmd == "selftest":
        _attach_console()
        sys.exit(0 if selftest() else 1)

    if cmd == "cursortest":
        _attach_console()
        sys.exit(0 if cursor_test() else 1)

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
