# -*- coding: utf-8 -*-
"""鼠标按钮：钩子消息 → 协议按钮码 → SendInput 标志。"""
from __future__ import annotations

from .win32input import (
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP,
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP,
    WM_RBUTTONDOWN, WM_RBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP,
    XBUTTON1, XBUTTON2,
)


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
