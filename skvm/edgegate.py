# -*- coding: utf-8 -*-
"""跨屏切换的「边缘闸门」。

参考 Deskflow（Synergy 一脉）的 jump zone / switchDelay / dead corners。

为什么需要：鼠标一碰屏幕边就立刻跳到另一台，会被这些日常动作误触发——
贴右边缘拉滚动条、点右上角关闭按钮、把窗口拖到边上、游戏里转身撞墙。
使用者感受到的是「鼠标自己跑了」，而不是「我切屏了」。

Deskflow 用三件事解决，这里取其中两件最有效的：

1. 角落死区（dead corners）：出口边上下两端各 N 像素内不切屏，
   正好盖住「关闭按钮」和「任务栏角落」；
2. 切换延迟（switch delay）：必须在边缘停住 ms 毫秒才真的走，
   退回安全区立刻撤销（Deskflow 的 clearWait 语义）。

第三件是双击切换（two tap），需要额外的 arm/消抖状态机，
延迟模式已经能覆盖同样的误触，先不做。

纯逻辑、不碰 Win32：可以脱离显示器直接单测。
"""
from __future__ import annotations

CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")

# 默认死区：48px 足够盖住标题栏关闭按钮（约 45x30）和任务栏两端
DEFAULT_MARGIN = 48
# 默认延迟：0 = 不延迟，碰边即走（和旧行为一致）；填 120~250 更稳
DEFAULT_DELAY_MS = 0


def _corner_list(raw) -> list[str]:
    if raw is None or raw is False:
        return []
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("", "none", "off", "0", "false"):
            return []
        return [p.strip() for p in text.replace(";", ",").split(",") if p.strip()]
    if isinstance(raw, (list, tuple, set, frozenset)):
        return [str(p).strip().lower() for p in raw if str(p).strip()]
    return []


class EdgeGate:
    """决定「这次顶到边上，到底要不要切屏」。

    使用方（server.on_raw）在鼠标已经顶到出口边时调用 step()：
    返回 True 才真的切屏，返回 False 就把虚拟坐标夹在边上继续等。
    """

    def __init__(self, delay_ms=DEFAULT_DELAY_MS, margin: int = DEFAULT_MARGIN,
                 corners="auto", side: str = "right"):
        try:
            self.delay = max(0.0, float(delay_ms or 0.0)) / 1000.0
        except (TypeError, ValueError):
            self.delay = 0.0
        try:
            self.margin = max(0, int(margin or 0))
        except (TypeError, ValueError):
            self.margin = DEFAULT_MARGIN
        self.side = "left" if str(side).strip().lower() == "left" else "right"
        self.corners = self._resolve(corners)
        self._armed_at = 0.0

    def _resolve(self, corners) -> frozenset[str]:
        """auto = 锁住出口边那一侧的两个角（鼠标是从这边出去的）。"""
        if isinstance(corners, str) and corners.strip().lower() in ("auto", "default", ""):
            return frozenset({f"top-{self.side}", f"bottom-{self.side}"})
        if corners is None:
            # 显式写 None 表示 auto，与「不配置」等价
            return frozenset({f"top-{self.side}", f"bottom-{self.side}"})
        return frozenset(c for c in _corner_list(corners) if c in CORNERS)

    # ---------- 查询 ----------
    def corner_at(self, y: int, h: int) -> str | None:
        """当前 y 是否落在出口边的死区角落里。"""
        if self.margin <= 0 or h <= 0:
            return None
        if y < self.margin:
            return "top-" + self.side
        if y >= h - self.margin:
            return "bottom-" + self.side
        return None

    @property
    def armed(self) -> bool:
        return self._armed_at > 0.0

    def step(self, now: float, y: int, h: int) -> bool:
        """鼠标顶到出口边时调用；True = 允许切屏。"""
        corner = self.corner_at(y, h)
        if corner is not None and corner in self.corners:
            self._armed_at = 0.0
            return False
        if self.delay <= 0.0:
            return True
        if self._armed_at <= 0.0:
            self._armed_at = now      # 第一次碰到边：开始计时，这帧不走
            return False
        return (now - self._armed_at) >= self.delay

    def reset(self) -> None:
        """鼠标退回安全区（或已经切走）：撤销等待。"""
        self._armed_at = 0.0

    def block_reason(self, y: int, h: int) -> str:
        """给人看的一句话：这次为什么没切。"""
        corner = self.corner_at(y, h)
        if corner is not None and corner in self.corners:
            return f"落在{corner}死区（防误触）"
        if self.delay > 0:
            return f"边缘停留不足 {self.delay * 1000:.0f}ms"
        return "被闸门拦住"

    def describe(self) -> str:
        lock = "、".join(sorted(self.corners)) if self.corners else "无"
        if not self.margin:
            lock = "无（死区关闭）"
        delay = f"{self.delay * 1000:.0f}ms" if self.delay > 0 else "关（碰边即切）"
        return f"切换延迟 {delay} · 角落死区 {lock}（{self.margin}px）"
