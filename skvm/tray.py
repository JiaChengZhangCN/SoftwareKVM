# -*- coding: utf-8 -*-
"""
tray.py —— 托盘宿主

- 常驻系统托盘，不占桌面、不显示终端窗口
- 左键单击 / 右键菜单「打开设置」→ 弹出设置向导（预填当前配置）
- 保存后自动重启生效（换端口/密钥/角色都靠重启，避免半途改状态）
- 重复启动不会开第二个进程，而是把已有实例的设置窗口唤起来
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes

from . import autostart as autostart_mod
from .paths import HERE
from .win32input import POINT, WNDCLASSW, WNDPROC

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
LRESULT_PTR = ctypes.POINTER(LRESULT)

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_NULL = 0x0000
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_WAKE = WM_APP + 2  # 第二个实例唤起设置

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_STATE, NIF_INFO = 0x1, 0x2, 0x4, 0x8, 0x10
NIIF_INFO, NIIF_NONE = 0x1, 0x0
MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_GRAYED = 0x0, 0x800, 0x8, 0x1
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x10, 0x40

ID_SETTINGS, ID_LOG, ID_AUTOSTART, ID_STATUS, ID_QUIT = 1, 2, 3, 4, 5
MENU_STATE_CMD = 100  # 菜单「状态」项专用：只读展示，点了不处理

# 第二个实例请已有实例「打开设置」的请求文件：跨完整性级别时窗口消息会被 UIPI 拦掉，
# 而文件没有完整性标签，普通权限写的请求，管理员权限的实例照样能读到。
WAKE_FLAG = os.path.join(HERE, "wake.request")


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON), ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON),
    ]


user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                               wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.SetTimer.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.LPVOID]
user32.SetTimer.restype = wintypes.UINT
user32.KillTimer.argtypes = [wintypes.HWND, wintypes.UINT]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wintypes.HWND, wintypes.LPVOID]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.CheckMenuItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON
user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
user32.MessageBoxW.restype = ctypes.c_int

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
shell32.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                   ctypes.POINTER(wintypes.HICON),
                                   ctypes.POINTER(wintypes.HICON), wintypes.UINT]
shell32.ExtractIconExW.restype = wintypes.UINT

CLASS_NAME = "WBKVMTrayWnd"
APP_NAME = "软件KVM"


def _res(name: str) -> str:
    """打包后资源在 _MEIPASS，源码运行时在当前目录。"""
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), name)


def app_icon():
    """优先取 exe 自带图标，源码运行时用 icon.ico。"""
    try:
        if getattr(sys, "frozen", False):
            large = wintypes.HICON()
            small = wintypes.HICON()
            shell32.ExtractIconExW(sys.executable, 0, ctypes.byref(large),
                                   ctypes.byref(small), 1)
            return small.value or large.value
        ico = _res("icon.ico")
        if os.path.exists(ico):
            h = user32.LoadImageW(None, ico, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h:
                return h
    except Exception:
        pass
    return user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))  # IDI_APPLICATION


def request_wake(hwnd: int) -> str:
    """请已有实例打开设置；返回 message / file / none。

    自启任务以管理员权限运行时，本进程（普通权限）的 PostMessage 会被 UIPI 拒绝
    （窗口找得到、消息进不去）。此时退回落一个请求文件，由高权限实例的消息循环
    轮询取走 —— 用户点桌面图标不该为此再见一次 UAC。
    """
    if hwnd and user32.PostMessageW(hwnd, WM_WAKE, 0, 0):
        return "message"
    try:
        with open(WAKE_FLAG, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return "file"
    except OSError:
        return "none"


class TrayHost:
    """托盘窗口与菜单。run() 阻塞在消息循环，返回 'quit' 或 'restart'。"""

    def __init__(self, engine, role: str, cfg: dict, cfg_path: str, log=print,
                 log_path: str | None = None):
        self.engine = engine
        self.role = role
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.log = log
        self.log_path = log_path or os.path.join(
            os.path.dirname(os.path.abspath(cfg_path)), "kvm.log")
        self.hwnd = None
        self.hicon = app_icon()
        self.nid = None
        self.action = "quit"
        self._last_state = None
        self._settings_busy = False
        self._wndproc = WNDPROC(self._on_message)

    # ---------- 托盘图标 ----------
    def _nid_flags(self):
        return NIF_MESSAGE | NIF_ICON | NIF_TIP

    def _add_icon(self):
        self.nid = NOTIFYICONDATAW()
        self.nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        self.nid.hWnd = self.hwnd
        self.nid.uID = 1
        self.nid.uFlags = self._nid_flags()
        self.nid.uCallbackMessage = WM_TRAY
        self.nid.hIcon = self.hicon
        self.nid.szTip = self._tooltip()
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self.nid))
        if not ok:
            self.log(f"[tray] 托盘图标创建失败（错误码 {ctypes.get_last_error()}）")
        return bool(ok)

    def _update_icon(self):
        if not self.nid:
            return
        self.nid.uFlags = self._nid_flags()
        self.nid.szTip = self._tooltip()
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self.nid))

    def _balloon(self, title: str, text: str):
        if not self.nid:
            return
        self.nid.uFlags = NIF_INFO
        self.nid.szInfoTitle = title[:63]
        self.nid.szInfo = text[:255]
        self.nid.dwInfoFlags = NIIF_INFO
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self.nid))
        self.nid.uFlags = self._nid_flags()

    # ---------- 状态 ----------
    def _state(self):
        eng = self.engine
        conn = getattr(eng, "conn", None)
        alive = bool(conn and getattr(conn, "alive", False))
        if self.role == "server":
            side = {"left": "左侧", "right": "右侧"}.get(str(self.cfg.get("peer_side", "right")), "右侧")
            text = f"已连接 · 副机在{side}" if alive else "等待副机连接"
        else:
            host = self.cfg.get("server_ip", "")
            port = self.cfg.get("port", 9999)
            text = "已连接主机" if alive else f"正在连接 {host}:{port}"
        return ("conn" if alive else "wait"), text

    def _tooltip(self) -> str:
        role_cn = "主机" if self.role == "server" else "副机"
        _, text = self._state()
        return f"{APP_NAME} · {role_cn}\n{text}"[:127]

    # ---------- 菜单 ----------
    def _menu(self):
        h = user32.CreatePopupMenu()
        state, text = self._state()
        role_cn = "主机" if self.role == "server" else "副机"
        user32.AppendMenuW(h, MF_STRING | MF_GRAYED, MENU_STATE_CMD, f"{role_cn} · {text}")
        user32.AppendMenuW(h, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(h, MF_STRING, ID_SETTINGS, "打开设置…")
        user32.AppendMenuW(h, MF_STRING, ID_LOG, "查看日志")
        auto = MF_STRING | (MF_CHECKED if autostart_mod.enabled() else 0)
        user32.AppendMenuW(h, auto, ID_AUTOSTART, "开机自动启动")
        user32.AppendMenuW(h, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(h, MF_STRING, ID_QUIT, "退出")
        return h

    def _show_menu(self):
        user32.SetForegroundWindow(self.hwnd)
        h = self._menu()
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        cmd = user32.TrackPopupMenu(
            h, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x, pt.y, 0, self.hwnd, None)
        user32.DestroyMenu(h)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)  # 让菜单能正常消失
        if cmd:
            self._on_command(int(cmd))

    def _on_command(self, cmd: int):
        if cmd == ID_SETTINGS:
            self.open_settings()
        elif cmd == ID_LOG:
            self.open_log()
        elif cmd == ID_AUTOSTART:
            exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
            enable = not autostart_mod.enabled()
            ok, msg = (autostart_mod.install_task(exe, HERE) if enable
                       else autostart_mod.remove_task())
            if ok:
                self.log(f"[tray] 开机自启={'开' if enable else '关'}：{msg}")
            else:
                user32.MessageBoxW(
                    None, f"修改开机自启失败：\n{msg}\n\n"
                          "登录任务需要最高权限，请以管理员身份运行本程序后再切换，"
                          "或右键安装包勾选「开机自启」重装一次。", APP_NAME, 0x10)
        elif cmd == ID_QUIT:
            self.quit()

    # ---------- 动作 ----------
    def open_log(self):
        path = self.log_path
        if not os.path.exists(path):
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("日志为空：程序刚启动或还没有事件。\n")
            except OSError:
                pass
        try:
            os.startfile(path)
        except Exception as e:
            user32.MessageBoxW(None, f"打不开日志：{e}\n{path}", APP_NAME, 0x10)

    def open_settings(self):
        """弹设置向导；保存则写回配置并重启进程。"""
        if self._settings_busy:
            return
        self._settings_busy = True
        try:
            script = _res("wizard.ps1")
            if not os.path.exists(script):
                user32.MessageBoxW(None, f"缺少设置界面脚本：\n{script}", APP_NAME, 0x10)
                return
            fd, out = tempfile.mkstemp(suffix=".json", prefix="kvm_cfg_")
            os.close(fd)
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-WindowStyle", "Hidden", "-File", script,
                     "-Out", out, "-Prefill", self.cfg_path, "-Reconfig"],
                    creationflags=0x08000000, timeout=600)
                if not os.path.exists(out):
                    return
                with open(out, "r", encoding="utf-8") as f:
                    res = json.load(f)
                if not res.get("ok"):
                    return
                self._apply(res)
            finally:
                try:
                    os.remove(out)
                except OSError:
                    pass
        except subprocess.TimeoutExpired:
            self.log("[tray] 设置界面超时未返回")
        except Exception as e:
            self.log(f"[tray] 打开设置失败: {e}")
            user32.MessageBoxW(None, f"打开设置失败：\n{e}", APP_NAME, 0x10)
        finally:
            self._settings_busy = False

    def _apply(self, res: dict):
        role = res.get("role") or self.role
        cfg = dict(self.cfg)
        cfg["role"] = role
        try:
            cfg["port"] = int(res.get("port") or cfg.get("port", 9999))
        except (TypeError, ValueError):
            pass
        if res.get("secret"):
            cfg["secret"] = str(res["secret"])
        if role == "server":
            cfg["peer_side"] = res.get("side", "right")
            cfg["vertical_align"] = str(res.get("align") or cfg.get("vertical_align") or "stretch")
            try:
                cfg["sensitivity"] = float(res.get("sens") or 1.0)
            except (TypeError, ValueError):
                cfg["sensitivity"] = 1.0
            cfg.pop("server_ip", None)
        else:
            cfg["server_ip"] = str(res.get("ip", "")).strip()
            cfg.pop("peer_side", None)
        tmp = self.cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.cfg_path)
        self.log(f"[tray] 配置已更新，配置如下：{cfg}")
        self.action = "restart"
        self.quit()

    def quit(self):
        try:
            if self.nid:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self.nid))
        except Exception:
            pass
        try:
            self.engine.stop.set()
        except Exception:
            pass
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        user32.PostQuitMessage(0)

    # ---------- 消息 ----------
    def _on_message(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            ev = int(lparam) & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                threading.Thread(target=self.open_settings, daemon=True).start()
            elif ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_menu()
            return 0
        if msg == WM_TIMER:
            self._tick()
            return 0
        if msg == WM_WAKE:
            threading.Thread(target=self.open_settings, daemon=True).start()
            return 0
        if msg == WM_COMMAND:
            self._on_command(int(wparam) & 0xFFFF)
            return 0
        if msg == WM_CLOSE:
            self.quit()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _tick(self):
        if os.path.exists(WAKE_FLAG):
            try:
                os.remove(WAKE_FLAG)
            except OSError:
                pass
            self.log("[tray] 收到另一个实例的设置请求")
            threading.Thread(target=self.open_settings, daemon=True).start()
        state, _ = self._state()
        if state != self._last_state:
            if self._last_state is not None:
                if state == "conn":
                    self._balloon(APP_NAME, "副机已连接，可以跨屏操作了。" if self.role == "server"
                                  else "已连上主机，等待控制。")
                elif self._last_state == "conn":
                    self._balloon(APP_NAME, "连接已断开，正在重试…")
            self._last_state = state
        self._update_icon()

    # ---------- 运行 ----------
    def run(self) -> str:
        hinst = kernel32.GetModuleHandleW(None)
        cls = WNDCLASSW()
        cls.style = 0
        cls.lpfnWndProc = self._wndproc
        cls.hInstance = hinst
        cls.lpszClassName = CLASS_NAME
        atom = user32.RegisterClassW(ctypes.byref(cls))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:  # 类已注册（重复运行）
                self.log(f"[tray] 注册窗口类失败：{err}")
        self.hwnd = user32.CreateWindowExW(
            0, CLASS_NAME, "软件KVM", 0, 0, 0, 1, 1, None, None, hinst, None)
        if not self.hwnd:
            self.log(f"[tray] 创建窗口失败：{ctypes.get_last_error()}")
            return "quit"
        self._add_icon()
        self._last_state = self._state()[0]
        user32.SetTimer(self.hwnd, 1, 1200, None)
        self.log("[tray] 托盘已就绪：单击图标打开设置，右键更多")

        msg = wintypes.MSG()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.KillTimer(self.hwnd, 1)
        return self.action


def _relaunch_args() -> list:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--relaunch"]
    script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if not script.endswith(".py") or not os.path.exists(script):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kvm.py")
    return [sys.executable, script, "--relaunch"]


def relaunch(cfg_path: str, log=print) -> bool:
    """用新进程接管（配置已落盘）。失败时退化为直接启动 exe。"""
    time.sleep(0.2)
    cwd = os.path.dirname(os.path.abspath(cfg_path))
    args = _relaunch_args()
    try:
        subprocess.Popen(args, cwd=cwd, creationflags=0x00000008)  # DETACHED_PROCESS
        log("[tray] 配置已保存，正在重启")
        return True
    except Exception as e:
        log(f"[tray] 重启失败：{e}")
    try:
        if getattr(sys, "frozen", False):
            os.startfile(sys.executable)
        else:
            os.startfile(args[0], arguments=f'"{args[1]}"')
        return True
    except Exception as e:
        log(f"[tray] 兜底启动也失败：{e}")
        return False


def find_existing() -> int:
    hwnd = user32.FindWindowW(CLASS_NAME, None)
    return int(hwnd or 0)


def run_tray(engine, role: str, cfg: dict, cfg_path: str, log=print,
             allow_existing: bool = False, log_path: str | None = None) -> None:
    """单实例 + 消息循环。allow_existing=True 供重启后的新进程跳过检查。"""
    if not allow_existing:
        old = find_existing()
        if old:
            # 已有实例：唤起它的设置窗口，自己退出
            how = request_wake(old)
            if how == "message":
                log("[tray] 已在运行，唤起已有实例的设置窗口")
            elif how == "file":
                log("[tray] 已在运行（权限更高），已通过请求文件唤起设置")
            else:
                log("[tray] 已在运行；无法唤起设置，请右键托盘图标选「打开设置」")
            return
    host = TrayHost(engine, role, cfg, cfg_path, log, log_path)
    action = host.run()
    try:
        engine.stop.set()
    except Exception:
        pass
    if action == "restart":
        relaunch(cfg_path, log)
