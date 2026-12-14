# -*- coding: utf-8 -*-
"""软件KVM —— 一套鼠标键盘，无缝控制两台 Windows 电脑。

真正的实现拆在 skvm/ 包里，本文件只保留入口和向后兼容的名字：
    python kvm.py server [config.json]   主机（持有物理鼠标键盘）
    python kvm.py client [config.json]   副机（被控制）
    python kvm.py selftest               环境自检
    python kvm.py cursortest             验证本机光标隐藏（6 秒）
    python kvm.py buttontest [秒数]      按键诊断：侧键/多功能键真实发出什么
    python kvm.py wired on|off           副机切「有线直通」/「自适应缓冲」
    python kvm.py autostart [on|off]     查看/切换开机自启（最高权限登录任务）

模块分层见 skvm/__init__.py。
"""
from __future__ import annotations

from skvm.buttons import BTN_TO_FLAGS, WPARAM_TO_BTN, btn_mouse_data
from skvm.cli import autostart_cmd, main, wired_cmd
from skvm.client import Client
from skvm.clipboard import ClipSync
from skvm.config import LEGACY_DEFAULT_SECRET, TEMPLATES
from skvm.constants import MAX_QUEUE, PROTO
from skvm.edgegate import EdgeGate
from skvm.cursor import (
    CURSOR_FLAG, clear_hidden, heal_cursor_state, mark_hidden, repaint_cursor,
)
from skvm.diagnostics import buttontest, cursor_test, selftest
from skvm.logutil import LOG_PATH, log
from skvm.pacer import MotionPacer
from skvm.paths import HERE
from skvm.server import Server, firewall_hint
from skvm.stats import RateStat
from skvm.util import clamp
from skvm.win32input import HookEngine, WinInput

__all__ = [
    "BTN_TO_FLAGS", "CURSOR_FLAG", "ClipSync", "Client", "HERE", "HookEngine",
    "EdgeGate", "LEGACY_DEFAULT_SECRET", "LOG_PATH", "MAX_QUEUE",
    "MotionPacer", "PROTO",
    "RateStat", "Server", "TEMPLATES", "WPARAM_TO_BTN", "WinInput",
    "autostart_cmd", "btn_mouse_data", "buttontest", "clamp", "clear_hidden",
    "cursor_test",
    "firewall_hint", "heal_cursor_state", "log", "main", "mark_hidden",
    "repaint_cursor", "selftest", "wired_cmd",
]

if __name__ == "__main__":
    main()
