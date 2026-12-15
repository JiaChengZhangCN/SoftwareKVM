# -*- coding: utf-8 -*-
"""屏幕标定：跨屏时鼠标的纵向对齐。

两台电脑的分辨率/宽高比经常不同（例如主机 2560x1440、笔记本副机 2560x1600）。
如果副机纵向按 1:1 走，主机最底下 1439 只对应到副机的 1439，下面 160 行永远
到不了；切屏瞬间的落点与之后的移动用的又不是同一套比例，一进去就跳一截。

默认 ``stretch`` 把主机的纵向整数范围 [0, h-1] 线性映射到副机 [0, ph-1]：
最上方 -> 最上方、最下方 -> 最下方，中间任意位置按同一比例对齐（标定）。
主机虚拟坐标始终以主机像素为单位，切到副机与在副机里移动都走同一个
``to_peer()``，所以不会出现「切屏落点」与「后续移动」两套坐标。

纯逻辑、不碰 Win32：可以脱离显示器直接单测。
"""
from __future__ import annotations

from .util import clamp

ALIGN_MODES = ("stretch", "center", "top", "bottom")

_ALIASES = {
    "stretch": "stretch", "scale": "stretch", "fit": "stretch",
    "proportional": "stretch", "align": "stretch", "上下对齐": "stretch",
    "center": "center", "middle": "center", "居中": "center",
    "top": "top", "none": "top", "off": "top", "1:1": "top",
    "false": "top", "顶对齐": "top",
    "bottom": "bottom", "底对齐": "bottom",
}

MODE_LABEL = {
    "stretch": "上下对齐（顶→顶、底→底）",
    "center": "1:1 居中",
    "top": "1:1 顶对齐",
    "bottom": "1:1 底对齐",
}


def parse_align_mode(raw) -> str:
    """把配置里的 vertical_align 归一成合法模式；缺省/写错都回到 stretch。"""
    if raw is None or raw is True:
        return "stretch"
    if raw is False:
        return "top"
    return _ALIASES.get(str(raw).strip().lower(), "stretch")


class ScreenAlign:
    """两块屏幕之间的纵向坐标映射（以主机像素为虚拟坐标的单位）。"""

    def __init__(self, local_h: int, peer_h: int, mode: str = "stretch"):
        try:
            self.h = max(1, int(local_h))
        except (TypeError, ValueError):
            self.h = 1
        try:
            self.ph = max(1, int(peer_h))
        except (TypeError, ValueError):
            self.ph = 1
        self.mode = parse_align_mode(mode)
        # 1:1 类模式的固定偏移：副机 y = 主机 y + offset
        if self.mode == "center":
            self._offset = (self.ph - self.h) // 2
        elif self.mode == "bottom":
            self._offset = (self.ph - 1) - (self.h - 1)
        else:
            self._offset = 0

    def to_peer(self, y: int) -> int:
        """主机纵坐标 y -> 副机纵坐标。"""
        if self.mode == "stretch":
            y = clamp(int(y), 0, self.h - 1)
            if self.h <= 1 or self.ph <= 1:
                return 0
            py = int(round(y * (self.ph - 1) / (self.h - 1)))
            return clamp(py, 0, self.ph - 1)
        return clamp(int(y) + self._offset, 0, self.ph - 1)

    def to_local(self, py: int) -> int:
        """副机纵坐标 -> 主机纵坐标（stretch 的逆映射，供校验/工具使用）。"""
        if self.mode == "stretch":
            py = clamp(int(py), 0, self.ph - 1)
            if self.h <= 1 or self.ph <= 1:
                return 0
            y = int(round(py * (self.h - 1) / (self.ph - 1)))
            return clamp(y, 0, self.h - 1)
        return clamp(int(py) - self._offset, 0, self.h - 1)

    @property
    def gain(self) -> float:
        """纵向位移放大倍数：stretch 时 = (ph-1)/(h-1)，其余 1:1。"""
        if (self.mode != "stretch" or self.h <= 1 or self.ph <= 1):
            return 1.0
        return (self.ph - 1) / (self.h - 1)

    def describe(self) -> str:
        label = MODE_LABEL.get(self.mode, self.mode)
        if self.mode == "stretch":
            top = f"{self.to_peer(0)}"
            bottom = f"{self.to_peer(self.h - 1)}"
            return (f"屏幕标定：纵向{label}，主机 {self.h}px ↔ 副机 {self.ph}px"
                    f"（0→{top}，{self.h - 1}→{bottom}，纵向增益 {self.gain:.3f}×）")
        if self._offset:
            off = f"偏移 {self._offset:+d}px"
        else:
            off = "无偏移"
        return (f"屏幕标定：{label}（主机 {self.h}px ↔ 副机 {self.ph}px，{off}）")
