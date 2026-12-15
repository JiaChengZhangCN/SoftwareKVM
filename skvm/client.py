# -*- coding: utf-8 -*-
"""Client：接收主机转发的输入，用 SendInput 注入本机。"""
from __future__ import annotations

import threading
import time
from collections import deque

from .buttons import BTN_TO_FLAGS, btn_mouse_data
from .clipboard import ClipSync
from .constants import PROTO
from .cursor import clear_hidden, mark_hidden, repaint_cursor
from .logutil import log
from .pacer import MotionPacer
from .protocol import Connection, connect_with_retry
from .stats import RateStat
from .util import clamp
from .win32input import (
    MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_XUP,
    HookEngine, WinInput, XBUTTON1, XBUTTON2,
    hide_system_cursors, restore_system_cursors,
)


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
        # run() 里才真正建出来；先给 None，否则任何在 run 之前到达的消息
        # 都会在 self.pacer is not None 上抛 AttributeError
        self.pacer = None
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
        self._key_n = 0           # 近 5 秒收到的键盘事件（诊断）
        self._key_bad = 0         # 其中 SendInput 返回 0（被 UIPI 等拒绝）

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
                # 相对位移要 1:1：否则系统「提高指针精确度」会把慢移放大、
                # 快甩压缩，主机算好的位移到这边就不是同一个数了
                WinInput.move_rel(dx, dy, magic=True, one_to_one=True)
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
            n = WinInput.key(int(m.get("vk", 0)), int(m.get("scan", 0)),
                             bool(m.get("ext")), bool(m.get("up")))
            self._key_n += 1
            if not n:
                self._key_bad += 1
        elif t == "clip":
            self.clip.apply_remote(m.get("text", ""))
        elif t == "ping":
            if self.conn:
                now = time.perf_counter()
                elapsed = now - self._rel_t0
                hz = int(self._rel_n / elapsed) if elapsed > 0.05 else 0
                self._rel_n = 0
                self._rel_t0 = now
                # 把播放缓冲一起回报：主机侧才能把「延迟」拆成
                # 采样栅格 / 网络 RTT / 副机缓冲 三段，而不是只看一个 RTT。
                buf = round(self.pacer.delay * 1000, 1) if self.pacer is not None else 0.0
                self.conn.send({"t": "pong", "ts": m.get("ts"), "hz": hz, "buf": buf})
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
        try:
            if hidden:
                mark_hidden()
                n = hide_system_cursors()
                msg = f"副机光标已隐藏（透明系统光标 {n} 个）"
            else:
                clear_hidden()
                ok = restore_system_cursors()
                msg = f"副机光标已恢复（重载方案={'OK' if ok else '失败'}）"
            repaint_cursor()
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

    def _key_stat(self):
        """每 5 秒报一次键盘到达/注入情况，用来定位「键盘用不了」断在哪。"""
        while not self.stop.is_set():
            self.stop.wait(5.0)
            n, bad = self._key_n, self._key_bad
            self._key_n = self._key_bad = 0
            if n:
                extra = (f"，SendInput 失败 {bad} 次（被拒：前台窗口权限更高/UIPI）"
                         if bad else "")
                log(f"[key] 副机收到 {n} 个键盘事件/5s{extra}")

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
        threading.Thread(target=self._key_stat, daemon=True, name="keystat").start()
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
