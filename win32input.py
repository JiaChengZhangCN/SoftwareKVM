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

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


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
    def _send(*inputs: INPUT) -> None:
        if not inputs:
            return
        arr = (INPUT * len(inputs))(*inputs)
        user32.SendInput(len(arr), ctypes.cast(arr, ctypes.POINTER(INPUT)), ctypes.sizeof(INPUT))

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
    def move_rel(dx: int, dy: int, magic: bool = False) -> None:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dwFlags = MOUSEEVENTF_MOVE
        inp.mi.dx, inp.mi.dy = int(dx), int(dy)
        inp.mi.dwExtraInfo = MAGIC if magic else 0
        WinInput._send(inp)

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
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = 0 if use_scan else vk
        inp.ki.wScan = scan & 0xFFFF
        flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | \
                (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_SCANCODE if use_scan else 0)
        inp.ki.dwFlags = flags
        WinInput._send(inp)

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

    def __init__(self, on_mouse, on_key, on_raw, log=None):
        super().__init__(daemon=True, name="HookEngine")
        self.on_mouse, self.on_key, self.on_raw = on_mouse, on_key, on_raw
        self.log = log or (lambda *_a: None)
        self.hwnd = None
        self.hmouse = None
        self.hkeyboard = None
        self._ready = threading.Event()
        self._stop_flag = False
        self._cls_atom = None
        # 保持回调引用，防止被 GC
        self._wndproc = WNDPROC(self._wnd_proc)
        self._mouse_proc = HOOKPROC(self._mouse_proc)
        self._key_proc = HOOKPROC(self._key_proc)

    def run(self) -> None:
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

        rid = RAWINPUTDEVICE()
        rid.usUsagePage, rid.usUsage = 1, 2
        rid.dwFlags = RIDEV_INPUTSINK
        rid.hwndTarget = self.hwnd
        ok = user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
        self.log(f"[hook] Raw Input 注册: {'OK' if ok else '失败'}")

        self.hmouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, hinst, 0)
        self.hkeyboard = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._key_proc, hinst, 0)
        self.log(f"[hook] 钩子安装: mouse={bool(self.hmouse)} keyboard={bool(self.hkeyboard)}")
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

    def _cleanup(self) -> None:
        if self.hmouse:
            user32.UnhookWindowsHookEx(self.hmouse); self.hmouse = None
        if self.hkeyboard:
            user32.UnhookWindowsHookEx(self.hkeyboard); self.hkeyboard = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd); self.hwnd = None

    def wait_ready(self, timeout: float = 3.0) -> bool:
        self._ready.wait(timeout)
        return bool(self.hmouse and self.hkeyboard)

    def stop(self) -> None:
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_APP_STOP, 0, 0)

    # ---------- 回调 ----------
    def _mouse_proc(self, nCode, wParam, lParam):
        if nCode >= HC_ACTION:
            info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            try:
                if self.on_mouse(wParam, info, int(info.dwExtraInfo)):
                    return 1
            except Exception:
                pass
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _key_proc(self, nCode, wParam, lParam):
        if nCode >= HC_ACTION:
            info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            try:
                if self.on_key(wParam, info):
                    return 1
            except Exception:
                pass
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _wnd_proc(self, hwnd, msg, wParam, lParam):
        if msg == WM_INPUT:
            size = wintypes.UINT(0)
            user32.GetRawInputData(wintypes.HANDLE(lParam), RID_INPUT, None,
                                   ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
            if size.value:
                buf = ctypes.create_string_buffer(size.value)
                got = user32.GetRawInputData(wintypes.HANDLE(lParam), RID_INPUT, buf,
                                             ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
                if got == size.value:
                    ri = ctypes.cast(buf, ctypes.POINTER(RAWINPUT)).contents
                    if ri.header.dwType == RIM_TYPEMOUSE and ri.data.usFlags & 1 == 0:
                        try:
                            self.on_raw(ri.data.lLastX, ri.data.lLastY)
                        except Exception:
                            pass
            return 0
        if msg == WM_DESTROY:
            return 0
        return user32.DefWindowProcW(hwnd, msg, wParam, lParam)
