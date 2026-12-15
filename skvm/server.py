# -*- coding: utf-8 -*-
"""Server：持有物理鼠标键盘的一端，负责跨屏漫游与输入转发。"""
from __future__ import annotations

import ctypes
import socket
import subprocess
import threading
import time

from collections import deque

from .accel import PointerAccel
from .buttons import WPARAM_TO_BTN
from .calibrate import ScreenAlign, parse_align_mode
from .clipboard import ClipSync
from .constants import PROTO
from .cursor import clear_hidden, mark_hidden
from .edgegate import DEFAULT_DELAY_MS, DEFAULT_MARGIN, EdgeGate
from .logutil import log
from .protocol import Connection
from .stats import RateStat
from .util import clamp, link_grade, local_ipv4
from .win32input import (
    LLKHF_EXTENDED, LLKHF_UP, MAGIC, VK_CONTROL, VK_END, VK_MENU, VK_SHIFT,
    WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_XBUTTONDOWN, WM_XBUTTONUP,
    HookEngine, WinInput, XBUTTON1, XBUTTON2,
)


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
        self.rtts = deque(maxlen=60)   # 最近 60 次 RTT，用来算分位数与抖动
        self._hz_told = False   # 是否已提示过「鼠标轮询率偏低」
        self.peer_hz = None     # 副机最近的注入帧率
        self.peer_buf = None    # 副机当前播放缓冲（毫秒）；0 = 直通
        # 屏幕标定：切屏落点与对端漫游共用同一套纵向映射（默认顶→顶、底→底）。
        # 副机分辨率在 hello 里才知道，先用占位（同高=恒等）等握手后重建。
        self.align_mode = parse_align_mode(cfg.get("vertical_align", "stretch"))
        self.align = ScreenAlign(self.h, self.ph if self.ph > 0 else self.h,
                                 self.align_mode)
        self.suppress_raw_until = 0.0
        self._frac_x = 0.0
        self._frac_y = 0.0
        self.last_pong = time.monotonic()
        self.stop = threading.Event()
        self.clip = ClipSync(self._send)
        self.lock = threading.Lock()
        self.gate = EdgeGate(
            cfg.get("switch_delay_ms", DEFAULT_DELAY_MS),
            cfg.get("switch_lock_margin", DEFAULT_MARGIN),
            cfg.get("switch_lock_corners", "auto"),
            self.side,
        )
        self._gate_told = False   # 每段「被闸门挡住」只报一次日志
        # 副屏走绝对坐标、不经过系统加速；要跟主屏同速就需要在主机端把 raw 位移
        # 按 Windows 的指针弹道（EPP 曲线/档位）先过一遍。默认开。
        self.match_accel = cfg.get("match_system_accel", True) is not False
        self.accel: PointerAccel | None = None
        self._key_n = 0           # 近 5 秒转发给副机的键盘事件数（诊断）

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
                self._set_peer_size(pw, ph)
                log(f"[align] {self.align.describe()}")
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
                    self.rtts.append(self.rtt)
                if m.get("hz") is not None:
                    self.peer_hz = int(m["hz"])
                if m.get("buf") is not None:
                    self.peer_buf = float(m["buf"])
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
        addrs = local_ipv4()
        if addrs:
            log("[net] 本机 IPv4：" + " / ".join(
                f"{ip}{'（默认出口）' if d else ''}" for ip, d in addrs))
            log("[net] 副机的 server_ip 要填「默认出口」这个。"
                "若 ipconfig 里还有 169.254 开头的地址（蓝牙/虚拟网卡），那个连不通")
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

    def _link_line(self) -> str | None:
        """把三段延迟拼成一行；没有可用数据时返回 None。"""
        raw = list(self.rtts)
        med = self.raw_stat.med
        parts = []
        if raw:
            srt = sorted(raw)
            p50 = srt[len(srt) // 2] * 1000
            p95 = srt[min(len(srt) - 1, int(len(srt) * 0.95))] * 1000
            # 抖动必须按时间序算：相邻两次的差，排序后就失去意义了
            jit = (sum(abs(a - b) for a, b in zip(raw[1:], raw))
                   / max(1, len(raw) - 1) * 1000)
            parts.append(f"RTT p50 {p50:.2f}ms / p95 {p95:.2f}ms / 抖动 {jit:.2f}ms"
                         f"（{link_grade(p95, jit)}）")
        else:
            parts.append("RTT 未知（副机版本旧，需 1.7+）")
        if self.peer_buf is not None:
            parts.append(f"副机缓冲 {self.peer_buf:.1f}ms"
                         f"{'（直通）' if self.peer_buf <= 0 else ''}")
        if self.peer_hz is not None:
            parts.append(f"副机注入 {self.peer_hz} 帧/s")
        if med > 0:
            parts.append(f"主机采样 {med * 1000:.1f}ms（{1 / med:.0f}Hz）")
        return "[link] " + " · ".join(parts) if parts else None

    def _link_stat(self):
        """每 5 秒打一行「延迟分段」，用来判断瓶颈到底在哪一环。

        一段跨屏延迟是三段串联：主机采样栅格（鼠标轮询率）→ 网络 RTT →
        副机播放缓冲。只报一个瞬时 RTT 根本看不出问题出在哪一段，
        所以这里三段一起报，末尾才是能直接动手改的地方。
        """
        while not self.stop.is_set():
            self.stop.wait(5.0)
            kn = self._key_n
            if kn:
                self._key_n = 0
                log(f"[key] 主机转发 {kn} 个键盘事件/5s（active=peer）")
            c = self.conn
            if not (c and c.alive and self.active == "peer"):
                continue
            line = self._link_line()
            if line:
                log(line)
            # 采样栅格是整条链路的物理下限：125Hz 鼠标每 8ms 才产生一个新位置，
            # 后面串多少段优化都不如把轮询率提上去。
            med = self.raw_stat.med
            if med >= 0.0065 and not self._hz_told:
                self._hz_told = True
                log(f"[link] 主机鼠标上报 {1 / med:.0f}Hz（{med * 1000:.0f}ms 一帧），"
                    "这比网络与算法的影响都大：在鼠标驱动里把轮询率设成 1000Hz，"
                    "单帧降到 1ms，跨屏跟手程度会有肉眼可见的变化")

    # ---------- 跨屏切换 ----------
    def _cursor_hidden(self, hidden: bool) -> None:
        """控制权在对端时把本机光标藏起来，避免它悬在旧屏幕上。"""
        if not self.hide_cursor or self.hooks is None:
            return
        if hidden:
            mark_hidden()
        try:
            self.hooks.set_cursor_hidden(hidden)
        except Exception as e:
            log(f"[cursor] 切换本机光标失败: {e}")
        if not hidden:
            clear_hidden()

    def _set_peer_size(self, pw: int, ph: int) -> None:
        """更新副机分辨率并重建纵向标定映射（每块屏幕新高度都要重新算）。"""
        if pw > 0 and ph > 0:
            self.pw, self.ph = pw, ph
            self.align = ScreenAlign(self.h, self.ph, self.align_mode)

    def _peer_y(self) -> int:
        """主机当前虚拟纵坐标 → 副机纵坐标（与 mov 帧同一个映射）。"""
        return self.align.to_peer(self.vy)

    def switch_to_peer(self):
        if not (self.conn and self.conn.alive):
            return
        self.gate.reset()
        self._gate_told = False
        self.active = "peer"
        px = 0 if self.side == "right" else max(0, self.pw - 1)
        self._send({"t": "abs", "x": px, "y": self._peer_y()})
        # 切屏那一刻先同步剪贴板：Deskflow 也是在离开主屏时补一次剪贴板。
        # 同一条 TCP 流里先于 focus 到达，所以过屏后可以直接粘贴，
        # 不用等轮询线程下一个 0.35s 周期（否则常出现「刚复制过来粘不到」）。
        self.clip.sync_now()
        self._send({"t": "focus"})
        self._cursor_hidden(True)
        log(f">>> 鼠标进入对端屏幕 ({self.side})")

    def switch_to_local(self):
        self._cursor_hidden(False)
        self.active = "local"
        self.gate.reset()
        self._gate_told = False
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
        self.gate.reset()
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
                if c.send({"t": "key", "vk": vk, "scan": int(info.scanCode),
                           "ext": ext, "up": up}):
                    self._key_n += 1
            return True
        return False

    def on_raw(self, dx, dy):
        if time.perf_counter() < self.suppress_raw_until:
            return
        c = self.conn
        if not (c and c.alive):
            return
        self.raw_stat.hit()
        if self.accel is not None:
            # 每个 Raw Input 包恰好过一次（Windows 的弹道按「包」算，状态里有
            # 上一段增益与 16 位余数），没切屏时也过，保持与系统同步。
            dx, dy = self.accel.apply(dx, dy)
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
                # 顶到边了，但「顶到」不等于「要走」：角落死区与切换延迟在这里拦一道，
                # 拦住时把虚拟坐标夹在最后一个像素上（物理指针本来也出不去），
                # 继续往外推仍在计时，一退回安全区就撤销等待。
                if self.gate.step(time.perf_counter(), self.vy, self.h):
                    self.switch_to_peer()
                else:
                    self.vx = clamp(self.vx, 0, max(0, self.w - 1))
                    if not self._gate_told:
                        # 每段「卡在边上」只报一次，否则 125Hz 会刷屏
                        self._gate_told = True
                        log(f"[edge] 顶到出口边但没切屏：{self.gate.block_reason(self.vy, self.h)}")
                return
            self.gate.reset()
            self._gate_told = False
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
            # 与切屏瞬间的 abs 用同一个标定映射：顶→顶、底→底、中间等比
            py = self._peer_y()
            c.send({"t": "mov",
                    "x": clamp(px, 0, self.pw - 1),
                    "y": clamp(py, 0, self.ph - 1),
                    "ts": time.perf_counter()})
            return
        # 老副机（协议 v1）只认相对位移：纵向按标定增益缩放，尽量保持同样比例
        gain = self.align.gain
        if gain != 1.0:
            fy = dy * gain + self._frac_sy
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
        if self.match_accel:
            try:
                self.accel = PointerAccel.from_system()
                log(f"[accel] {self.accel.describe()}")
            except Exception as e:
                self.accel = None
                log(f"[accel] 复刻指针加速失败，副屏按 1:1 走: {e}")
        else:
            log("[accel] 已关闭指针加速复刻（副屏按 1:1 走，match_system_accel=false）")
        log(f"服务端就绪：本机 {self.w}x{self.h}，对端位于{self.side}侧")
        if self.ph > 0:
            log(f"[align] {self.align.describe()}")
        log(f"[edge] {self.gate.describe()}")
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
