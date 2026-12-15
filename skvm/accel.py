# -*- coding: utf-8 -*-
"""Windows 指针加速复刻（"提高指针精确度" / Enhance Pointer Precision）。

为什么需要
----------
主机本地光标由 Windows 的鼠标弹道处理：raw 位移 → 光标位移要过
MouseSensitivity 档位 + EPP 曲线（每包 8 边形速度 → 5 点曲线分段增益 →
段过渡增益平均 → 16.16 余数滚存）。副机走的是绝对坐标注入，不经过任何
系统加速，结果同一只鼠标在两块屏上的速度明显不同（尤其快速甩动）。

这里按 win32kbase.sys 的 5 个例程做 16.16 定点复刻（参考 mfayaadh/winmouse，
MIT；该项目用 Unicorn 跑原生代码逐位比对过 60 万包），在主机 on_raw 里把
raw 位移变换成"已加速的像素位移"再累加进虚拟坐标，副屏与主屏同速。

参数从本机读取（注册表 / SPI），读不到就用 Windows 默认值：
MouseSensitivity=10、MouseSpeed=1（EPP 开）、默认 5 点 SmoothMouse 曲线、96 DPI。
"""
from __future__ import annotations

NPOINTS = 5
DEFAULT_CURVE_X = (0, 0x6E15, 0x14000, 0x3DC29, 0x280000)
DEFAULT_CURVE_Y = (0, 0x111FD, 0x42400, 0x12FC00, 0x1BBC000)

_MASK = 0xFFFFFFFFFFFFFFFF


def _div_trunc(a: int, b: int) -> int:
    """C 风格整数除法：向零截断（Python 的 // 是向下取整）。"""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _i64(v: int) -> int:
    """模拟 C int64 溢出回绕（正常输入不会触发，防极端曲线值）。"""
    v &= _MASK
    return v - (1 << 64) if v >= (1 << 63) else v


class PointerAccel:
    """一次 Windows 指针弹道计算：apply(dx, dy) -> 加速后的像素位移。

    有状态：段过渡的上一段索引与每轴 16 位余数在包之间滚存，必须按到达顺序
    对每个 Raw Input 包恰好调用一次（和 Windows 处理鼠标报告的粒度一致）。
    """

    def __init__(self, sensitivity: int = 10, epp: bool = True, dpi: int = 96,
                 curve_x=None, curve_y=None):
        self.sensitivity = max(1, min(20, int(sensitivity)))
        self.epp = bool(epp)
        self.dpi = int(dpi)
        self.curve_x = tuple(curve_x or DEFAULT_CURVE_X)
        self.curve_y = tuple(curve_y or DEFAULT_CURVE_Y)
        if len(self.curve_x) != NPOINTS or len(self.curve_y) != NPOINTS:
            self.curve_x, self.curve_y = DEFAULT_CURVE_X, DEFAULT_CURVE_Y
        # 曲线与整定点斜率
        self.x = [0] * NPOINTS
        self.y = [0] * NPOINTS
        self.slope = [0] * (NPOINTS - 1)
        self.intercept = [0] * (NPOINTS - 1)
        self.factor = 256
        # 滚存状态（C 里引擎零初始化）
        self.last_segment = 0
        self.rem_x = 0
        self.rem_y = 0
        self.lin_rem_x = 0
        self.lin_rem_y = 0
        self._build()

    # ---------- 参数 ----------
    def _build(self) -> None:
        s = self.sensitivity
        # UpdateMouseSensitivity：滑块档位 → 1/256 增益（EPP 关时用）
        if s <= 2:
            factor = (s << 8) >> 5
        elif s <= 10:
            factor = ((s << 8) - 0x200) >> 3
        else:
            factor = ((s << 8) - 0x600) >> 2
        # GetNormalizedMouseSensitivityFactor：>96 DPI 的显示器按 DPI 放大
        if self.dpi > 96:
            v = (abs(factor) * self.dpi + 48) // 96
            factor = v if factor >= 0 else -v
        self.factor = factor

        # _BuildAccelerationCurve（EPP 开）：sens 线性映射为 s/10
        sens = (s << 16) // 10
        dpi = self.dpi if self.dpi > 96 else 96
        dpi_scale = (dpi << 16) // 120
        for i in range(NPOINTS):
            self.y[i] = (((dpi_scale * self.curve_y[i]) >> 16) * sens) >> 16
            self.x[i] = (self.curve_x[i] * 0x38000) >> 16
        for i in range(1, NPOINTS):
            run = self.x[i] - self.x[i - 1]
            if run:
                slope = _div_trunc((self.y[i] - self.y[i - 1]) * 65536, run)
                intercept = self.y[i - 1] - ((slope * self.x[i - 1]) >> 16)
            else:
                slope = intercept = 0
            self.slope[i - 1] = slope
            self.intercept[i - 1] = intercept

    @classmethod
    def from_system(cls) -> "PointerAccel":
        """按本机实际设置构造；任何一项读不到就用 Windows 默认。"""
        sensitivity, epp, dpi = 10, True, 96
        cx, cy = DEFAULT_CURVE_X, DEFAULT_CURVE_Y
        try:
            import struct
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Mouse") as k:
                def _get(name):
                    try:
                        return winreg.QueryValueEx(k, name)[0]
                    except OSError:
                        return None

                v = _get("MouseSensitivity")
                if v is not None:
                    try:
                        sensitivity = max(1, min(20, int(str(v).strip())))
                    except (TypeError, ValueError):
                        pass
                v = _get("MouseSpeed")
                if v is not None:
                    try:
                        epp = int(str(v).strip()) != 0
                    except (TypeError, ValueError):
                        pass
                raw = _get("SmoothMouseXCurve")
                if isinstance(raw, (bytes, bytearray)) and len(raw) == NPOINTS * 8:
                    cx = struct.unpack("<5Q", bytes(raw))
                raw = _get("SmoothMouseYCurve")
                if isinstance(raw, (bytes, bytearray)) and len(raw) == NPOINTS * 8:
                    cy = struct.unpack("<5Q", bytes(raw))
        except (ImportError, OSError):
            pass
        # 显示器 DPI（系统值；100% 缩放 → 96；DPI 不感知进程 GetDpiForSystem 返回 96）
        try:
            import ctypes

            u = ctypes.windll.user32
            fn = getattr(u, "GetDpiForSystem", None)
            if fn is not None:
                fn.restype = ctypes.c_uint
                d = int(fn())
                if 48 <= d <= 480:
                    dpi = d
        except Exception:
            pass
        return cls(sensitivity, epp, dpi, cx, cy)

    def describe(self) -> str:
        if self.epp:
            return (f"Windows 指针加速已复刻：档位 {self.sensitivity}、EPP 开、"
                    f"DPI {self.dpi}（副屏与主屏同速）")
        return (f"Windows 直线增益：档位 {self.sensitivity}、EPP 关、"
                f"factor={self.factor}/256、DPI {self.dpi}")

    # ---------- 变换 ----------
    def apply(self, dx: int, dy: int) -> tuple[int, int]:
        if dx == 0 and dy == 0:
            return 0, 0
        if self.epp:
            return self._apply_epp(dx, dy)
        return self._apply_linear(dx, dy)

    def _apply_epp(self, dx: int, dy: int) -> tuple[int, int]:
        mx = dx * 65536
        my = dy * 65536
        ax, ay = abs(mx), abs(my)
        if ax >= ay:
            minor, major = my, mx
        else:
            minor, major = mx, my
        speed = abs(minor) // 2 + abs(major)      # 8 边形速度近似（16.16）
        if speed == 0:
            return dx, dy
        seg = 0
        while speed > self.x[seg]:
            seg += 1
            if seg >= NPOINTS - 1:
                break
        seg -= 1
        gain = _div_trunc(self.intercept[seg] * 65536, speed) + self.slope[seg]
        if self.last_segment < seg:
            # 从较低段进入更高段时与上一段增益取平均（平滑加速段过渡）
            prev = (_div_trunc(self.intercept[self.last_segment] * 65536, speed)
                    + self.slope[self.last_segment])
            gain = (gain + prev) >> 1
        self.last_segment = seg
        out_x, self.rem_x = self._split(((mx * gain) >> 16) + self.rem_x)
        out_y, self.rem_y = self._split(((my * gain) >> 16) + self.rem_y)
        return _i64(out_x), _i64(out_y)

    def _apply_linear(self, dx: int, dy: int) -> tuple[int, int]:
        f = self.factor
        if f == 256:
            return dx, dy
        if dx:
            n = f * dx + self.lin_rem_x
            q = _div_trunc(n, 256)
            self.lin_rem_x = n - q * 256
            dx = q
        if dy:
            n = f * dy + self.lin_rem_y
            q = _div_trunc(n, 256)
            self.lin_rem_y = n - q * 256
            dy = q
        return dx, dy

    @staticmethod
    def _split(v: int) -> tuple[int, int]:
        """16.16 拆成（整数部分向零截断, 16 位余数）。"""
        if v >= 0:
            whole = v & ~0xFFFF
        else:
            whole = -((-v) & ~0xFFFF)
        return _div_trunc(whole, 65536), v - whole
