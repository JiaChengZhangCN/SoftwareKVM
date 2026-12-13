# -*- coding: utf-8 -*-
"""系统光标的隐藏与恢复。

SetSystemCursor 改的是全局光标方案，进程被强杀时来不及还原，指针会一直是隐形的。
所以隐藏期间写一个标记文件，下次启动由 heal_cursor_state() 补做还原。
"""
from __future__ import annotations

import os

from .logutil import log
from .paths import HERE
from .win32input import WinInput, restore_system_cursors

CURSOR_FLAG = os.path.join(HERE, "cursor_hidden.flag")


def mark_hidden() -> None:
    """动全局光标之前先落标记：异常退出后下次启动能自愈。"""
    try:
        with open(CURSOR_FLAG, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass


def clear_hidden() -> None:
    try:
        os.remove(CURSOR_FLAG)
    except OSError:
        pass


def repaint_cursor() -> None:
    """换完光标位图后逼系统重画。

    原地 warp 有时不会刷新（位置没变，系统认为无事可做），实测会出现
    「已经恢复了，但读回来的还是透明位图」。先挪 1px 再挪回来保证新位图生效。
    """
    try:
        x, y = WinInput.cursor_pos()
        WinInput.warp_cursor(x + 1, y, magic=True)
        WinInput.warp_cursor(x, y, magic=True)
    except Exception as e:
        log(f"[cursor] 重画光标失败: {e}")


def heal_cursor_state() -> None:
    """上次异常退出时系统光标可能还是全透明的，启动时先还原。

    SetSystemCursor 是全局改动：进程被强杀时来不及还原，指针会一直隐形。
    用一个标记文件在下次启动时补上还原，等于自带自愈。
    """
    try:
        if not os.path.exists(CURSOR_FLAG):
            return
        ok = restore_system_cursors()
        try:
            os.remove(CURSOR_FLAG)
        except OSError:
            pass
        log(f"[cursor] 上次未正常恢复光标，已重载系统光标方案（{'OK' if ok else '失败'}）")
    except Exception as e:
        log(f"[cursor] 启动恢复光标失败: {e}")
