# -*- coding: utf-8 -*-
"""
win32input.py
纯 ctypes 实现的 Win32 输入捕获/注入工具集，无第三方依赖。

包含：
  - WinInput：屏幕/光标、SendInput 注入、剪贴板读写
  - HookEngine：低层鼠标/键盘钩子 + Raw Input 相对位移，带消息循环的工作线程
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)

MAGIC = 0x4B564D31  # 我们自己注入的事件标记，避免自激

# ---------------- Win32 常量 ----------------
WH_MOUSE_LL = 14
WH_KEYBOARD_LL = 13
HC_ACTION = 0

WM_INPUT = 0x00FF
WM_APP_STOP = 0x8001
WM_DESTROY = 0x0002

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK = 0x0201, 0x0202, 0x0203
WM_RBUTTONDOWN, WM_RBUTTONUP, WM_RBUTTONDBLCLK = 0x0204, 0x0205, 0x0206
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MBUTTONDBLCLK = 0x0207, 0x0208, 0x0209
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_XBUTTONDBLCLK = 0x020D
WM_MOUSEHWHEEL = 0x020E

WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
LLKHF_EXTENDED = 0x01
LLKHF_UP = 0x80

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP = 0x0080, 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
XBUTTON1, XBUTTON2 = 0x0001, 0x0002

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

SM_CXSCREEN, SM_CYSCREEN = 0, 1
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
RIDEV_INPUTSINK = 0x00000100

# ---- 隐藏/恢复本机光标相关 ----
SM_CXCURSOR, SM_CYCURSOR = 13, 14
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
CURSOR_SHOWING = 0x0001
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0010, 0x0040
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT, WS_EX_NOACTIVATE = 0x00000080, 0x00000020, 0x08000000
WM_APP_CURSOR = 0x8002
SMTO_ABORTIFHUNG = 0x0002
SPI_SETCURSORS = 0x0057
# 指针加速度（「提高指针精确度」）：SPI_GETMOUSE 读三个阈值，全 0 表示 1:1
SPI_GETMOUSE, SPI_SETMOUSE = 0x0003, 0x0004
SPI_GETMOUSESPEED, SPI_SETMOUSESPEED = 0x0070, 0x0071
SPIF_SENDCHANGE = 0x0002
THREAD_PRIORITY_ABOVE_NORMAL = 1

# 需要一起换成透明光标的系统光标 ID（箭头/I 形/忙/十字/缩放手柄…）
CURSOR_IDS = (32512, 32513, 32514, 32515, 32516,
              32642, 32643, 32644, 32645, 32646,
              32648, 32649, 32650, 32651)

VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
VK_END = 0x23


# ---------------- 结构体 ----------------
class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
                ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD),
                ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM)]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [("usFlags", wintypes.USHORT), ("usButtonFlags", wintypes.USHORT),
                ("usButtonData", wintypes.USHORT), ("ulRawButtons", wintypes.ULONG),
                ("lLastX", wintypes.LONG), ("lLastY", wintypes.LONG),
                ("ulExtraInformation", wintypes.ULONG)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("data", RAWMOUSE)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", ctypes.c_void_p), ("ptScreenPos", POINT)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", POINT)]


# ---------------- 函数原型 ----------------
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL
user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
user32.RegisterRawInputDevices.restype = wintypes.BOOL
user32.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p,
                                   ctypes.POINTER(wintypes.UINT), wintypes.UINT]
user32.GetRawInputData.restype = wintypes.UINT
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                   wintypes.HINSTANCE, ctypes.c_void_p]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = LRESULT
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

# 光标可见性 / 抓取 / 窗口位置
user32.ShowCursor.argtypes = [ctypes.c_int]
user32.ShowCursor.restype = ctypes.c_int
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL
user32.CreateCursor.argtypes = [wintypes.HINSTANCE, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
user32.CreateCursor.restype = ctypes.c_void_p
user32.DestroyCursor.argtypes = [ctypes.c_void_p]
user32.DestroyCursor.restype = wintypes.BOOL
user32.SetCursor.argtypes = [ctypes.c_void_p]
user32.SetCursor.restype = ctypes.c_void_p
user32.SetCapture.argtypes = [wintypes.HWND]
user32.SetCapture.restype = wintypes.HWND
user32.ReleaseCapture.argtypes = []
user32.ReleaseCapture.restype = wintypes.BOOL
user32.GetCapture.argtypes = []
user32.GetCapture.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                       wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_size_t)]
user32.SendMessageTimeoutW.restype = LRESULT
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT,
                                         ctypes.c_void_p, wintypes.UINT]
user32.SystemParametersInfoW.restype = wintypes.BOOL
kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
kernel32.SetThreadPriority.restype = wintypes.BOOL
kernel32.GetCurrentThread.argtypes = []
kernel32.GetCurrentThread.restype = wintypes.HANDLE

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.CreateWaitableTimerExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                           wintypes.DWORD, wintypes.DWORD]
kernel32.CreateWaitableTimerExW.restype = wintypes.HANDLE
kernel32.SetWaitableTimer.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong),
                                      wintypes.LONG, ctypes.c_void_p, ctypes.c_void_p,
                                      wintypes.BOOL]
kernel32.SetWaitableTimer.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

winmm = ctypes.WinDLL("winmm", use_last_error=True)
winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
winmm.timeBeginPeriod.restype = wintypes.UINT
winmm.timeEndPeriod.argtypes = [wintypes.UINT]
winmm.timeEndPeriod.restype = wintypes.UINT


def set_show_cursor(visible: bool, attempts: int = 16) -> int:
    """把本线程的光标显示计数器推到目标状态，返回最终计数。

    Windows 用内部计数器管理光标可见性（>=0 显示，<0 隐藏），
    初始值不确定，所以循环调用直到状态符合预期。
    """
    count = 0
    for _ in range(attempts):
        count = int(user32.ShowCursor(1 if visible else 0))
        if (count >= 0) == visible:
            return count
    return count


def cursor_showing() -> bool | None:
    """系统全局光标是否可见；查询失败返回 None。"""
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)):
        return None
    return bool(ci.flags & CURSOR_SHOWING)


def last_input_tick() -> int:
    """最近一次「物理」输入的系统 tick。

    SendInput / SetCursorPos 这类程序注入不会刷新它（否则副机自己播放位移就把
    判定糊掉了），所以「tick 变了」等价于「有人真的在动这台机器」——
    副机藏起指针后用它兜底：用户一旦碰本地鼠标/键盘，立刻把指针放回来。
    """
    li = LASTINPUTINFO()
    li.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(li)):
        return 0
    return int(li.dwTime)


def boost_thread_priority(level: int = THREAD_PRIORITY_ABOVE_NORMAL) -> None:
    """把当前线程提到 ABOVE_NORMAL，降低输入链路的调度抖动。"""
    try:
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(level))
    except Exception:
        pass


# ---------------- 高精度定时 ----------------
# 默认系统时钟节拍是 15.6ms：不调 timeBeginPeriod，Sleep(2ms)/Event.wait(2ms)
# 实际会睡到下一个节拍，「每 2ms 插值一次」就变成 15.6ms 一次大跳，比不插值更卡。
TIMER_ALL_ACCESS = 0x1F0003
CREATE_WAITABLE_TIMER_HIGH_RESOLUTION = 0x0002
_TIMER_LOCK = threading.Lock()
_TIMER_USERS = 0


def begin_precise_timing() -> None:
    """本进程把系统定时器最小分辨率提到 1ms（引用计数，可重入）。"""
    global _TIMER_USERS
    with _TIMER_LOCK:
        if _TIMER_USERS == 0:
            try:
                winmm.timeBeginPeriod(1)
            except Exception:
                pass
        _TIMER_USERS += 1


def end_precise_timing() -> None:
    global _TIMER_USERS
    with _TIMER_LOCK:
        if _TIMER_USERS > 0:
            _TIMER_USERS -= 1
            if _TIMER_USERS == 0:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass


class PreciseTimer:
    """亚毫秒级等待器：Win10 1803+ 的高分辨率可等待定时器，失败退回 sleep。"""

    def __init__(self):
        self.h = None
        try:
            self.h = kernel32.CreateWaitableTimerExW(
                None, None, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS)
        except Exception:
            self.h = None
        if not self.h:
            try:
                self.h = kernel32.CreateWaitableTimerExW(None, None, 0, TIMER_ALL_ACCESS)
            except Exception:
                self.h = None
        self._due = ctypes.c_longlong(0)

    def wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if not self.h:
            time.sleep(seconds)
            return
        # 负值表示相对时间，单位 100ns
        self._due.value = -int(seconds * 1e7)
        try:
            kernel32.SetWaitableTimer(self.h, ctypes.byref(self._due), 0, None, None, False)
            kernel32.WaitForSingleObject(self.h, 0xFFFFFFFF if seconds > 5 else int(seconds * 1000) + 50)
        except Exception:
            time.sleep(seconds)

    def close(self) -> None:
        if self.h:
            try:
                kernel32.CloseHandle(self.h)
            except Exception:
                pass
            self.h = None


def make_blank_cursor():
    """全透明光标：AND 全 1（保留屏幕）、XOR 全 0（不反色）。

    必须用 CreateCursor —— CreateIconIndirect 造的句柄 SetSystemCursor 不认。
    """
    cw = user32.GetSystemMetrics(SM_CXCURSOR) or 32
    ch = user32.GetSystemMetrics(SM_CYCURSOR) or 32
    stride = (cw + 31) >> 2
    size = stride * ch
    and_mask = (ctypes.c_ubyte * size)(*([0xFF] * size))
    xor_mask = (ctypes.c_ubyte * size)(*([0x00] * size))
    return user32.CreateCursor(None, 0, 0, cw, ch,
                               ctypes.cast(and_mask, ctypes.c_void_p),
                               ctypes.cast(xor_mask, ctypes.c_void_p))


def hide_system_cursors() -> int:
    """把常见系统光标换成全透明版本，返回成功替换的个数。

    这是唯一能真正让指针消失的做法：其它线程/窗口画的是系统光标，
    SetSystemCursor 换的是它们共用的那张位图。句柄由系统接管销毁。
    """
    ok = 0
    for cid in CURSOR_IDS:
        h = make_blank_cursor()
        if not h:
            continue
        try:
            if user32.SetSystemCursor(h, cid):
                ok += 1
        except Exception:
            pass
    return ok


def restore_system_cursors() -> bool:
    """从注册表里重载用户的光标方案（含自定义主题）。"""
    try:
        return bool(user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, SPIF_SENDCHANGE))
    except Exception:
        return False


class _NoMouseAccel:
    """临时把指针加速度关成 1:1，退出时原样还原。

    参考 Deskflow 的 deskMouseRelativeMove：SendInput 的相对位移会先过系统
    「提高指针精确度」（加速曲线），小幅慢移被放大、快速甩动被压缩，
    结果是我们算好的 dx/dy 到了屏幕上不再是同一个数。绝对定位不走这条曲线，
    所以这份顾虑只影响相对位移注入（老协议 / 直通 rel）。

    只在加速真的开着时才动系统设置，本来就是 1:1 就直接跳过，避免无谓的
    SystemParametersInfo 往返；异常时静默放行，宁可有一点加速也不要丢输入。
    """

    __slots__ = ("_acc", "_speed", "_on")

    def __init__(self):
        self._acc = None
        self._speed = None
        self._on = False

    def __enter__(self):
        try:
            acc = (ctypes.c_int * 3)()
            if not user32.SystemParametersInfoW(SPI_GETMOUSE, 0, ctypes.byref(acc), 0):
                return self
            if not (acc[0] or acc[1] or acc[2]):
                return self                      # 已经是 1:1
            speed = ctypes.c_int(0)
            got_speed = bool(user32.SystemParametersInfoW(
                SPI_GETMOUSESPEED, 0, ctypes.byref(speed), 0))
            flat = (ctypes.c_int * 3)(0, 0, 0)
            ok = bool(user32.SystemParametersInfoW(SPI_SETMOUSE, 0, ctypes.byref(flat), 0))
            self._acc = acc
            self._speed = speed.value if got_speed else None
            self._on = ok
        except Exception:
            self._on = False
        return self

    def __exit__(self, *_exc):
        if self._on:
            try:
                if self._acc is not None:
                    user32.SystemParametersInfoW(SPI_SETMOUSE, 0, ctypes.byref(self._acc), 0)
                if self._speed is not None:
                    sp = ctypes.c_int(int(self._speed))
                    user32.SystemParametersInfoW(
                        SPI_SETMOUSESPEED, 0, ctypes.byref(sp), 0)
            except Exception:
                pass
        self._on = False
        return False


class WinInput:
    """屏幕/光标、SendInput 注入、剪贴板读写。"""

    @staticmethod
    def screen_size() -> tuple[int, int]:
        return user32.GetSystemMetrics(SM_CXSCREEN), user32.GetSystemMetrics(SM_CYSCREEN)

    @staticmethod
    def cursor_pos() -> tuple[int, int]:
        p = POINT()
        user32.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    @staticmethod
    def _send(*inputs: INPUT) -> int:
        """注入一批事件，返回 SendInput 实际插入的条数（0=被拒，例如 UIPI）。"""
        if not inputs:
            return 0
        arr = (INPUT * len(inputs))(*inputs)
        return int(user32.SendInput(len(arr), ctypes.cast(arr, ctypes.POINTER(INPUT)),
                                    ctypes.sizeof(INPUT)))

    @staticmethod
    def warp_cursor(x: int, y: int, magic: bool = True) -> None:
        w, h = WinInput.screen_size()
        x = max(0, min(w - 1, int(x)))
        y = max(0, min(h - 1, int(y)))
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
        inp.mi.dx = int(x * 65535 / max(1, w - 1))
        inp.mi.dy = int(y * 65535 / max(1, h - 1))
        inp.mi.dwExtraInfo = MAGIC if magic else 0
        WinInput._send(inp)

    @staticmethod
    def move_rel(dx: int, dy: int, magic: bool = False,
                 one_to_one: bool = False) -> None:
        """相对位移注入。one_to_one=True 时临时关掉系统指针加速，保证 1:1。"""
        if not (dx or dy):
            return
        if one_to_one:
            with _NoMouseAccel():
                WinInput._move_rel_raw(dx, dy, magic)
            return
        WinInput._move_rel_raw(dx, dy, magic)

    @staticmethod
    def _move_rel_raw(dx: int, dy: int, magic: bool) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = MOUSEEVENTF_MOVE
        inp.mi.dx, inp.mi.dy = int(dx), int(dy)
        inp.mi.dwExtraInfo = MAGIC if magic else 0
        WinInput._send(inp)

    @staticmethod
    def move_to(x: int, y: int) -> None:
        """绝对定位（SetCursorPos）：不走指针加速度换算，也不产生输入事件。

        插值播放时每次只走 1~2px，用 SendInput 反而贵；SetCursorPos 是直接的
        定位调用（几微秒），落点精确等于主机算出来的坐标。
        """
        try:
            user32.SetCursorPos(int(x), int(y))
        except Exception:
            pass

    @staticmethod
    def move_abs(nx: int, ny: int) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
        inp.mi.dx, inp.mi.dy = int(nx), int(ny)
        WinInput._send(inp)

    @staticmethod
    def button(flags: int, data: int = 0) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = flags
        inp.mi.mouseData = data
        WinInput._send(inp)

    @staticmethod
    def wheel(delta: int, horizontal: bool = False) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
        inp.mi.mouseData = int(delta)
        WinInput._send(inp)

    @staticmethod
    def key(vk: int, scan: int, extended: bool, up: bool, use_scan: bool = True) -> None:
        # 媒体键（音量/播放/浏览器/启动键）以及鼠标驱动（雷蛇、罗技）
        # 宏注入的按键经常没有扫描码：KEYEVENTF_SCANCODE + wScan=0 会被系统丢弃。
        # 这种情况退回虚拟键注入，否则「肯辛顿/侧键宏」在副机完全没反应。
        if use_scan and (scan & 0xFFFF) == 0 and vk:
            use_scan = False
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = 0 if use_scan else vk
        inp.ki.wScan = scan & 0xFFFF
        flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | \
                (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_SCANCODE if use_scan else 0)
        inp.ki.dwFlags = flags
        return WinInput._send(inp)

    @staticmethod
    def key_down(vk: int) -> bool:
        return (user32.GetKeyState(vk) & 0x8000) != 0

    # ---------- 剪贴板 ----------
    @staticmethod
    def clipboard_seq() -> int:
        return int(user32.GetClipboardSequenceNumber())

    @staticmethod
    def clipboard_get() -> str:
        if not user32.OpenClipboard(0):
            return ""
        try:
            h = user32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return ""
            p = kernel32.GlobalLock(h)
            if not p:
                return ""
            try:
                return ctypes.wstring_at(p)
            finally:
                kernel32.GlobalUnlock(h)
        finally:
            user32.CloseClipboard()

    @staticmethod
    def clipboard_set(text: str) -> None:
        if not user32.OpenClipboard(0):
            return
        try:
            user32.EmptyClipboard()
            raw = text.encode("utf-16-le") + b"\x00\x00"
            h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
            if not h:
                return
            p = kernel32.GlobalLock(h)
            if not p:
                return
            ctypes.memmove(p, raw, len(raw))
            kernel32.GlobalUnlock(h)
            user32.SetClipboardData(CF_UNICODETEXT, h)
        finally:
            user32.CloseClipboard()


class HookEngine(threading.Thread):
    """
    在独立线程中安装鼠标/键盘低层钩子并运行消息循环，同时注册 Raw Input 获取相对位移。

    callbacks:
      on_mouse(wparam, MSLLHOOKSTRUCT, extra) -> bool : True 表示拦截该事件
      on_key(wparam, KBDLLHOOKSTRUCT) -> bool : True 表示拦截该事件
      on_raw(dx, dy) : 相对位移
    """

    def __init__(self, on_mouse, on_key, on_raw, log=None, install_hooks: bool = True):
        super().__init__(daemon=True, name="HookEngine")
        self.on_mouse, self.on_key, self.on_raw = on_mouse, on_key, on_raw
        self.log = log or (lambda *_a: None)
        self.install_hooks = install_hooks
        self.hwnd = None
        self.hmouse = None
        self.hkeyboard = None
        self.hider = None          # 盖满虚拟屏幕的「藏光标」窗口
        self.blank = None          # 全透明光标句柄
        self.cursor_hidden = False
        self._rawbuf = ctypes.create_string_buffer(256)
        self._ready = threading.Event()
        self._stop_flag = False
        self._cls_atom = None
        self._hider_atom = None
        # 保持回调引用，防止被 GC
        self._wndproc = WNDPROC(self._wnd_proc)
        self._mouse_proc = HOOKPROC(self._mouse_proc)
        self._key_proc = HOOKPROC(self._key_proc)
        self._err_n = 0
        self._err_t = 0.0

    def run(self) -> None:
        boost_thread_priority()
        hinst = kernel32.GetModuleHandleW(None)
        cls = WNDCLASSW()
        cls.style = 0
        cls.lpfnWndProc = self._wndproc
        cls.hInstance = hinst
        cls.lpszClassName = "WBMiniKVM"
        self._cls_atom = user32.RegisterClassW(ctypes.byref(cls))
        self.hwnd = user32.CreateWindowExW(0, "WBMiniKVM", "kvm-raw", 0,
                                           0, 0, 1, 1, wintypes.HWND(-3),
                                           None, hinst, None)
        if not self.hwnd:
            self.log("[hook] 隐藏窗口创建失败")
            self._ready.set()
            return

        self._create_hider(hinst)

        rid = RAWINPUTDEVICE()
        rid.usUsagePage, rid.usUsage = 1, 2
        rid.dwFlags = RIDEV_INPUTSINK
        rid.hwndTarget = self.hwnd
        ok = user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
        self.log(f"[hook] Raw Input 注册: {'OK' if ok else '失败'}")

        if self.install_hooks:
            self.hmouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, hinst, 0)
            self.hkeyboard = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._key_proc, hinst, 0)
            self.log(f"[hook] 钩子安装: mouse={bool(self.hmouse)} keyboard={bool(self.hkeyboard)}")
        else:
            self.hmouse = self.hkeyboard = None
            self.log("[hook] 只注册 Raw Input（只要物理输入，不拦截任何事件）")
        self._ready.set()

        msg = MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret in (-1, 0):
                break
            if msg.message == WM_APP_STOP:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        self._cleanup()

    # ---------- 藏光标：透明光标 + 满屏透明窗口 + 鼠标抓取 ----------
    def _create_hider(self, hinst) -> None:
        self.blank = make_blank_cursor()
        if not self.blank:
            self.log("[cursor] 透明光标创建失败，将只用系统光标替换尝试隐藏")
            return

        hcls = WNDCLASSW()
        hcls.lpfnWndProc = self._wndproc
        hcls.hInstance = hinst
        hcls.hCursor = self.blank
        hcls.lpszClassName = "WBMiniKVMHider"
        self._hider_atom = user32.RegisterClassW(ctypes.byref(hcls))

        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or user32.GetSystemMetrics(SM_CXSCREEN)
        vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or user32.GetSystemMetrics(SM_CYSCREEN)
        self.hider = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE,
            "WBMiniKVMHider", "kvm-hider", WS_POPUP,
            vx, vy, vw, vh, None, None, hinst, None)
        if not self.hider:
            self.log(f"[cursor] 藏光标窗口创建失败（{ctypes.get_last_error()}）")
        else:
            self.log(f"[cursor] 藏光标窗口就绪 {vw}x{vh}@{vx},{vy}")

    def _apply_cursor(self, hide: bool) -> None:
        if hide == self.cursor_hidden:
            return
        try:
            if hide:
                # 主手段：把系统光标位图换成全透明（对其它进程的窗口同样生效）
                replaced = hide_system_cursors()
                # 备用手段：满屏透明窗口 + 抓取，窗口类光标也是透明的
                if self.hider:
                    user32.SetWindowPos(self.hider, wintypes.HWND(HWND_BOTTOM), 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
                    user32.SetCapture(self.hider)
                    if self.blank:
                        user32.SetCursor(self.blank)
                count = set_show_cursor(False)
                self.cursor_hidden = True
                self._repaint_cursor()
                self.log(f"[cursor] 本机光标已隐藏（透明系统光标 {replaced} 个，"
                         f"ShowCursor={count}，capture={'是' if self.hider and user32.GetCapture() == self.hider else '否'}）")
            else:
                restored = restore_system_cursors()
                count = set_show_cursor(True)
                if self.hider:
                    if user32.GetCapture() == self.hider:
                        user32.ReleaseCapture()
                    user32.ShowWindow(self.hider, SW_HIDE)
                self.cursor_hidden = False
                self._repaint_cursor()
                self.log(f"[cursor] 本机光标已恢复（重载方案={'OK' if restored else '失败'}，ShowCursor={count}）")
        except Exception as e:
            self.log(f"[cursor] 光标切换异常: {e}")

    def _repaint_cursor(self) -> None:
        """换完光标位图后必须让系统重画一次，否则指针形状不会更新。

        注入一个绝对定位的「原地移动」（带 MAGIC，钩子放行、Raw Input 忽略），
        系统处理这次鼠标输入时会重新取光标形状。位置没变时系统有时会跳过重画，
        所以先挪 1px 再挪回来。
        """
        try:
            x, y = WinInput.cursor_pos()
            WinInput.warp_cursor(x + 1, y, magic=True)
            WinInput.warp_cursor(x, y, magic=True)
        except Exception:
            pass

    def set_cursor_hidden(self, hidden: bool, wait: bool = True) -> None:
        """线程安全：切到钩子线程去执行隐藏/恢复。"""
        if not self.hwnd:
            return
        flag = 1 if hidden else 0
        try:
            if wait:
                user32.SendMessageTimeoutW(self.hwnd, WM_APP_CURSOR,
                                           wintypes.WPARAM(flag), 0,
                                           SMTO_ABORTIFHUNG, 300, None)
            else:
                user32.PostMessageW(self.hwnd, WM_APP_CURSOR, wintypes.WPARAM(flag), 0)
        except Exception as e:
            self.log(f"[cursor] 发送光标指令失败: {e}")

    def _cleanup(self) -> None:
        self._apply_cursor(False)
        if self.hmouse:
            user32.UnhookWindowsHookEx(self.hmouse); self.hmouse = None
        if self.hkeyboard:
            user32.UnhookWindowsHookEx(self.hkeyboard); self.hkeyboard = None
        if self.hider:
            user32.DestroyWindow(self.hider); self.hider = None
        if self.blank:
            user32.DestroyCursor(self.blank); self.blank = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd); self.hwnd = None
        if self._hider_atom:
            user32.UnregisterClassW("WBMiniKVMHider", kernel32.GetModuleHandleW(None))
            self._hider_atom = None

    def wait_ready(self, timeout: float = 3.0) -> bool:
        self._ready.wait(timeout)
        if not self.install_hooks:
            return bool(self.hwnd)      # 无钩子模式只看消息窗口是否建好
        return bool(self.hmouse and self.hkeyboard)

    def stop(self) -> None:
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_APP_STOP, 0, 0)

    # ---------- 回调 ----------
    def _hook_exc(self, kind: str, e: BaseException) -> None:
        """钩子回调异常：以前是 except: pass，键盘失灵就再也查不到原因。

        限频：每 5 秒最多记一行，并带累计次数。
        """
        self._err_n += 1
        now = time.perf_counter()
        if now - self._err_t > 5.0:
            self.log(f"[hook] {kind} 钩子回调异常（近 5 秒 {self._err_n} 次）: {e!r}")
            self._err_t = now
            self._err_n = 0

    def _mouse_proc(self, nCode, wParam, lParam):
        if nCode >= HC_ACTION:
            info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            try:
                if self.on_mouse(wParam, info, int(info.dwExtraInfo)):
                    return 1
            except Exception as e:
                self._hook_exc("mouse", e)
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _key_proc(self, nCode, wParam, lParam):
        if nCode >= HC_ACTION:
            info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            try:
                if self.on_key(wParam, info):
                    return 1
            except Exception as e:
                self._hook_exc("key", e)
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _wnd_proc(self, hwnd, msg, wParam, lParam):
        if self.hider and hwnd == self.hider:
            # 藏光标窗口：光标样式固定为全透明，且永不激活
            if msg == WM_SETCURSOR:
                if self.blank:
                    user32.SetCursor(self.blank)
                return 1
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_DESTROY:
                return 0
            return user32.DefWindowProcW(hwnd, msg, wParam, lParam)

        if msg == WM_APP_CURSOR:
            self._apply_cursor(bool(wParam))
            return 0
        if msg == WM_INPUT:
            # 单次调用 + 复用缓冲区：每条位移少一次系统调用和一次分配
            size = wintypes.UINT(256)
            got = user32.GetRawInputData(wintypes.HANDLE(lParam), RID_INPUT,
                                         self._rawbuf, ctypes.byref(size),
                                         ctypes.sizeof(RAWINPUTHEADER))
            if got not in (0, 0xFFFFFFFF) and got >= ctypes.sizeof(RAWINPUT):
                ri = ctypes.cast(self._rawbuf, ctypes.POINTER(RAWINPUT)).contents
                if ri.header.dwType == RIM_TYPEMOUSE and ri.data.usFlags & 1 == 0:
                    try:
                        self.on_raw(ri.data.lLastX, ri.data.lLastY)
                    except Exception:
                        pass
            return 0
        if msg == WM_DESTROY:
            return 0
        return user32.DefWindowProcW(hwnd, msg, wParam, lParam)
