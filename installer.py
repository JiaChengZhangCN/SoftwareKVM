# -*- coding: utf-8 -*-
"""
installer.py —— 软件KVM 安装器
双击运行显示向导（PowerShell WinForms），也可用 --cli 静默安装做自动化测试。

安装内容：
  - kvm.exe、config.json、使用说明.txt
  - 桌面/开始菜单快捷方式、开始菜单卸载入口
  - 可选：开机自启（登录时以最高权限运行的计划任务）、防火墙入站规则
  - 注册 HKCU 卸载信息（设置-应用 里可见）

防火墙与登录任务合并成**一次 UAC 提权**；提权被取消时自启退回 HKCU Run 并说明代价。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import winreg
from ctypes import wintypes

from skvm.autostart import (
    LOGON_DELAY_S, create_args, delete_args, remove_run_value, set_run_value,
    task_exists, task_run_level, write_task_xml,
)

APP_NAME = "软件KVM"
APP_ID = "SoftwareKVM"
VERSION = "2.2.3"
# 不再内置固定默认密钥：公开仓库里的固定密钥等于没有密钥。
# 留空时安装器随机生成 16 位十六进制密钥，并在安装结果里显示给用户。
SECRET_DEFAULT = ""

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

MB_OK, MB_YESNO, MB_ICONINFO, MB_ICONERROR, MB_ICONQUESTION = 0x0, 0x4, 0x40, 0x10, 0x20
IDYES = 6

user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
user32.MessageBoxW.restype = ctypes.c_int
shell32.SHGetFolderPathW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE,
                                     wintypes.DWORD, wintypes.LPWSTR]


def msgbox(text: str, title: str = APP_NAME, flags: int = MB_OK | MB_ICONINFO) -> int:
    return user32.MessageBoxW(None, text, title, flags)


def known_folder(csidl: int) -> str:
    buf = ctypes.create_unicode_buffer(260)
    shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
    return buf.value


DESKTOP = 0x0010
PROGRAMS = 0x0002


def base_dir() -> str:
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


PAYLOAD = os.path.join(base_dir(), "payload")


# ---------------- UAC 提权执行 ----------------
class _HOTKEYICON(ctypes.Union):
    _fields_ = [("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE)]


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("u", _HOTKEYICON), ("hProcess", wintypes.HANDLE),
    ]


shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
shell32.ShellExecuteExW.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SW_HIDE = 0
INFINITE = 0xFFFFFFFF


def run_elevated(file: str, params: str, workdir: str | None = None) -> tuple[bool, int, int]:
    """以管理员身份运行，返回 (是否成功, 退出码, 错误码)。用户取消 UAC 时错误码 1223。"""
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = file
    sei.lpParameters = params
    sei.lpDirectory = workdir
    sei.nShow = SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        return False, -1, ctypes.get_last_error()
    try:
        kernel32.WaitForSingleObject(sei.hProcess, INFINITE)
        code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return True, code.value, 0
    finally:
        kernel32.CloseHandle(sei.hProcess)


# ---------------- 小工具 ----------------
def write_bat(path: str, content: str) -> None:
    """bat 用 ANSI/GBK + CRLF 写入；cmd 不接受 LF 换行，会整行解析错乱。"""
    content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    try:
        data = content.encode("mbcs")
    except UnicodeEncodeError:
        data = content.encode("gbk", "replace")
    with open(path, "wb") as f:
        f.write(data)


def write_text(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def run_ps(script: str) -> tuple[int, str]:
    """把 PowerShell 脚本写成带 BOM 的临时文件再执行，避免引号转义问题。"""
    fd, path = tempfile.mkstemp(suffix=".ps1", prefix="kvm_ps_")
    os.close(fd)
    try:
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(script)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=0x08000000,
        )
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _psq(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def make_shortcuts(items: list[dict]) -> None:
    """items: [{lnk, target, args, workdir, desc}]"""
    if not items:
        return
    lines = ["$ws = New-Object -ComObject WScript.Shell"]
    for it in items:
        lines.append(f"$s = $ws.CreateShortcut({_psq(it['lnk'])})")
        lines.append(f"$s.TargetPath = {_psq(it['target'])}")
        lines.append(f"$s.Arguments = {_psq(it.get('args', ''))}")
        lines.append(f"$s.WorkingDirectory = {_psq(it.get('workdir', ''))}")
        lines.append(f"$s.IconLocation = {_psq(it['target'] + ',0')}")
        lines.append(f"$s.Description = {_psq(it.get('desc', APP_NAME))}")
        lines.append("$s.Save()")
    rc, out = run_ps("\n".join(lines))
    if rc != 0:
        raise RuntimeError(f"创建快捷方式失败: {out[:300]}")


# ---------------- 防火墙 ----------------
FW_RULE_PROG = "SoftwareKVM-In"
FW_RULE_PORT = "SoftwareKVM-TCP"

ERR_ELEVATION_MAP = {
    2: "找不到要提权运行的程序（错误码 2）",
    3: "找不到要提权运行的程序路径（错误码 3）",
    5: "提权被系统拒绝（错误码 5）：当前进程令牌没有管理员权限，无法创建提权子进程",
    31: "无法连接到提权服务（错误码 31）",
    1223: "已取消管理员授权（错误码 1223）",
}


def is_admin() -> bool:
    """当前令牌是否已提权。未提权时提权请求可能直接失败，需先分流。"""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run_netsh(args: list) -> tuple:
    """执行 netsh，返回 (退出码, 合并输出)。中文系统输出为 ANSI(GBK)。"""
    try:
        r = subprocess.run(["netsh"] + args, capture_output=True,
                           creationflags=0x08000000, timeout=30)
    except Exception as e:
        return -1, str(e)
    raw = (r.stdout or b"") + (r.stderr or b"")
    for enc in ("mbcs", "gbk", "utf-8"):
        try:
            return r.returncode, raw.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return r.returncode, raw.decode("utf-8", "replace").strip()


def rule_exists(name: str) -> bool:
    """show 子命令不需要管理员，用它校验规则是否真的生效，而不是只看"执行过"。"""
    rc, _ = _run_netsh(["advfirewall", "firewall", "show", "rule", f"name={name}"])
    return rc == 0


def fw_commands(exe_path: str, port: int) -> list:
    """要添加的规则：[(规则名, netsh 参数)]。
    profile=any 适配专用/公用网络；remoteip=localsubnet 只允许内网访问，避免暴露到公网。"""
    exe_path = os.path.normpath(exe_path)
    return [
        (FW_RULE_PROG, ["advfirewall", "firewall", "add", "rule", f"name={FW_RULE_PROG}",
                        "dir=in", "action=allow", f"program={exe_path}",
                        "enable=yes", "profile=any", "remoteip=localsubnet"]),
        (FW_RULE_PORT, ["advfirewall", "firewall", "add", "rule", f"name={FW_RULE_PORT}",
                        "dir=in", "action=allow", "protocol=TCP", f"localport={port}",
                        "enable=yes", "profile=any", "remoteip=localsubnet"]),
    ]


def _bat_netsh(args: list) -> str:
    """拼成 bat 可用的命令行；含空格的取值（如程序路径）加引号。"""
    out = []
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            if " " in v or '"' in v:
                out.append(f'{k}="{v}"')
                continue
        out.append(a)
    return "netsh " + " ".join(out)


def write_fw_bat(path: str, exe_path: str, port: int) -> None:
    """生成一键脚本：自提权 → 删旧规则 → 加新规则 → 校验并停住显示结果。"""
    lines = [
        "@echo off",
        "chcp 936 >nul",
        "setlocal",
        "title 软件KVM - 添加防火墙规则",
        "net session >nul 2>&1",
        'if not "%errorlevel%"=="0" (',
        "    echo 正在请求管理员权限...",
        '    powershell -NoProfile -Command "Start-Process -FilePath \'%~f0\' -Verb RunAs"',
        "    if errorlevel 1 (",
        "        echo.",
        "        echo 提权失败：请右键本文件 - 以管理员身份运行。",
        "        pause",
        "    )",
        "    exit /b",
        ")",
    ]
    for name, args in fw_commands(exe_path, port):
        lines.append(f'netsh advfirewall firewall delete rule name="{name}" >nul 2>&1')
        lines.append(_bat_netsh(args))
    lines += [
        "echo.",
        'netsh advfirewall firewall show rule name="SoftwareKVM-In" >"%TEMP%\\kvm_fw_check.txt" 2>&1',
        'if "%errorlevel%"=="0" (',
        "    echo 完成：防火墙规则已生效（仅限本地子网访问）。",
        ") else (",
        "    echo 失败：规则未生效，请确认以管理员身份运行。",
        ")",
        "echo.",
        "pause",
    ]
    write_bat(path, "\r\n".join(lines))


def add_firewall(exe_path: str, port: int) -> tuple:
    """只补防火墙（--fw-only 用）。返回 (状态, 说明)。"""
    return provision(exe_path, os.path.dirname(exe_path), port,
                     autostart=None, firewall=True)["fw"]


def provision(exe: str, instdir: str, port: int,
              autostart: bool | None, firewall: bool) -> dict:
    """一次提权办完防火墙 + 登录任务。

    autostart: True=建任务并清 Run；False=删任务与 Run；None=不动。
    分成两次 run_elevated 会让用户连看两个 UAC 弹窗，所以合到一个 bat。
    返回 {"fw": (status, msg), "task": (status, msg)}，status ∈ ok/need_admin/failed/skip。
    """
    out = {"fw": ("skip", "未请求"), "task": ("skip", "未请求")}
    fw_steps = fw_commands(exe, port) if firewall else []

    cmds: list[str] = []
    for name, args in fw_steps:
        cmds.append(f'netsh advfirewall firewall delete rule name="{name}"')
        cmds.append(_bat_netsh(args))
    xml_path = ""
    if autostart:
        try:
            xml_path = write_task_xml(exe, instdir)
            cmds.append(_bat_cmd(["schtasks"] + create_args(xml_path)))
        except OSError as e:
            out["task"] = ("failed", f"写入任务定义失败：{e}")
    elif autostart is False and task_exists():
        # 没装过任务就别为「删除」弹 UAC：schtasks 删不存在的任务也会失败
        cmds.append(_bat_cmd(["schtasks"] + delete_args()))

    ok, code, err, log = True, 0, 0, ""
    if cmds:
        bat = os.path.join(tempfile.gettempdir(), "kvm_provision.bat")
        log = os.path.join(tempfile.gettempdir(), "kvm_provision.log")
        try:
            os.remove(log)
        except OSError:
            pass
        lines = ["@echo off", "setlocal", f'set "LOG={log}"',
                 'echo [SoftwareKVM] %DATE% %TIME% >>"%LOG%"']
        lines += [c + ' >>"%LOG%" 2>&1' for c in cmds]
        lines.append("exit /b 0")
        write_bat(bat, "\r\n".join(lines))
        if is_admin():
            subprocess.run(["cmd.exe", "/c", bat], capture_output=True,
                           creationflags=0x08000000, timeout=120)
        else:
            ok, code, err = run_elevated("cmd.exe", f'/c "{bat}"')
        try:
            os.remove(bat)
        except OSError:
            pass

    detail = ""
    try:
        with open(log, "r", encoding="mbcs", errors="replace") as f:
            tail = [ln.strip() for ln in f if ln.strip()]
        detail = "；".join(tail[-3:])
    except OSError:
        pass

    if fw_steps:
        if all(rule_exists(n) for n, _ in fw_steps):
            out["fw"] = ("ok", "防火墙规则已添加（仅限本地子网）")
        elif not ok:
            out["fw"] = ("need_admin", ERR_ELEVATION_MAP.get(
                err, f"无法请求管理员权限（错误码 {err}）"))
        else:
            out["fw"] = ("failed", "防火墙规则添加失败" + (
                f"：{detail}" if detail else f"（管理员执行返回码 {code}）"))

    if autostart is not None:
        if autostart:
            level = task_run_level()
            if level == "highest":
                remove_run_value()
                out["task"] = ("ok", f"登录时以管理员权限自启（延迟 {LOGON_DELAY_S}s，不弹 UAC）")
            elif level is not None:
                remove_run_value()
                out["task"] = ("failed", "任务已建立但权限级别不是最高："
                                         f"当前用户可能不在管理员组（{level}）")
            elif not ok:
                out["task"] = ("need_admin", ERR_ELEVATION_MAP.get(
                    err, f"无法请求管理员权限（错误码 {err}）"))
            else:
                out["task"] = ("failed", "计划任务创建失败" + (
                    f"：{detail}" if detail else f"（管理员执行返回码 {code}）"))
        else:
            if task_exists():
                out["task"] = ("failed", "旧的开机自启任务没能删除（需要管理员权限）")
            else:
                remove_run_value()
                out["task"] = ("ok", "已关闭开机自启")
    return out

def _copy_retry(src: str, dst: str, tries: int = 5, wait: float = 0.25):
    """杀进程后文件句柄不会立刻释放，copy 失败重试几次；返回最后一次异常或 None。"""
    last = None
    for i in range(tries):
        try:
            shutil.copy2(src, dst)
            return None
        except OSError as e:
            last = e
            if i + 1 < tries:
                time.sleep(wait)
    return last


def _install_exe(src: str, dst: str) -> tuple[bool, str]:
    """替换 kvm.exe，返回 (成功, 失败说明)。

    自启任务以管理员权限运行后，普通安装器**杀不掉也覆盖不了**它（错误 5 / 占用）。
    先常规 taskkill，失败就提权再杀一次——一次额外的 UAC 好过装不上。
    """
    subprocess.run(["taskkill", "/F", "/IM", "kvm.exe"], capture_output=True,
                   creationflags=0x08000000)
    first = _copy_retry(src, dst)
    if first is None:
        return True, ""
    ok, _code, cerr = run_elevated("cmd.exe", "/c taskkill /F /IM kvm.exe")
    time.sleep(0.6)
    again = _copy_retry(src, dst)
    if again is None:
        return True, ""
    why = "已取消管理员授权" if cerr == 1223 else (
        f"提权结束进程失败，错误码 {cerr}" if not ok else "进程仍未退出")
    detail = getattr(again, "strerror", "") or str(again)
    return False, (f"无法写入 {dst}（{detail}）。{why}。\n"
                   "请先右键托盘图标选「退出」，或右键安装包→以管理员身份运行")




def registry_uninstall(instdir: str, uninst: str, exe: str) -> None:
    key = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                           rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID}")
    with key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "SoftwareKVM")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, instdir)
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, exe)
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{uninst}"')
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
        size_kb = 0
        for name in os.listdir(instdir):
            p = os.path.join(instdir, name)
            if os.path.isfile(p):
                size_kb += os.path.getsize(p) // 1024
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, max(1, size_kb))


def _bat_cmd(argv: list) -> str:
    """把 argv 拼成 bat 里能直接跑的一行：含空格的参数加引号。"""
    return " ".join(f'"{a}"' if (" " in a or '"' in a) else a for a in argv)


def set_autostart(exe: str, role: str) -> bool:
    """降级路径：任务建不成时退回 HKCU Run（自启但拿不到管理员权限）。"""
    return set_run_value(exe)


# ---------------- 安装 ----------------
def install(opts: dict, log=print) -> tuple:
    """返回 (成功, 消息, 启动参数列表, 附加信息)。"""
    instdir = os.path.abspath(opts["dir"])
    role = opts["role"]
    port = int(opts["port"])
    exe = os.path.join(instdir, "kvm.exe")
    cfg_path = os.path.join(instdir, "config.json")

    os.makedirs(instdir, exist_ok=True)

    src_exe = os.path.join(PAYLOAD, "kvm.exe")
    if not os.path.exists(src_exe):
        return False, f"安装包损坏：缺少 {src_exe}", [], {}
    ok_exe, why = _install_exe(src_exe, exe)
    if not ok_exe:
        # 返回值必须和成功路径一样是 4 元组：这里少一个空字典，调用方
        # （gui_main 的 ok, message, target, info = install(...)）会抛
        # 「not enough values to unpack」，把真正的失败原因整个盖掉。
        return False, why, [], {}

    # 重装/升级时沿用已有密钥，避免副机突然连不上
    old_secret = ""
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                old_secret = str(json.load(f).get("secret") or "").strip()
        except (OSError, ValueError):
            old_secret = ""
    secret = (opts.get("secret") or "").strip()
    if not secret and old_secret and old_secret != "wb-kvm-2026":
        secret = old_secret
    if not secret:
        secret = secrets.token_hex(8)
    cfg = {"role": role, "port": port, "secret": secret}
    if role == "server":
        cfg["peer_side"] = opts.get("side", "right")
        try:
            cfg["sensitivity"] = float(opts.get("sens") or 1.0)
        except ValueError:
            cfg["sensitivity"] = 1.0
        cfg["peer_width"] = 0
        cfg["peer_height"] = 0
        cfg["vertical_align"] = str(opts.get("align") or "stretch").strip().lower() or "stretch"
    else:
        cfg["server_ip"] = opts.get("ip", "").strip()
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    readme_src = os.path.join(PAYLOAD, "使用说明.txt")
    if os.path.exists(readme_src):
        shutil.copy2(readme_src, os.path.join(instdir, "使用说明.txt"))

    uninst = os.path.join(instdir, "uninstall.bat")
    start_menu = os.path.join(known_folder(PROGRAMS), APP_NAME)
    os.makedirs(start_menu, exist_ok=True)
    desktop_lnk = os.path.join(known_folder(DESKTOP), f"{APP_NAME} {('服务端' if role == 'server' else '客户端')}.lnk")
    start_lnk = os.path.join(start_menu, f"{APP_NAME} {('服务端' if role == 'server' else '客户端')}.lnk")
    uninst_lnk = os.path.join(start_menu, "卸载 软件KVM.lnk")

    write_bat(uninst, "\r\n".join([
        "@echo off",
        "title 卸载 软件KVM",
        'cd /d "%TEMP%"',
        # 防火墙规则、登录任务、管理员权限运行的实例，都需要提权才清得掉；
        # 三件事任一存在就自我提权一次，避免删一半留下残渣。
        "set NEED_ADMIN=0",
        'netsh advfirewall firewall show rule name="SoftwareKVM-In" >nul 2>&1',
        "if %errorlevel%==0 set NEED_ADMIN=1",
        'schtasks /query /tn "SoftwareKVM" >nul 2>&1',
        "if %errorlevel%==0 set NEED_ADMIN=1",
        'if "%NEED_ADMIN%"=="1" (',
        "    net session >nul 2>&1",
        "    if %errorlevel% neq 0 (",
        '        powershell -NoProfile -Command "Start-Process -FilePath \'%~f0\' -Verb RunAs"',
        "        exit /b",
        "    )",
        ")",
        "taskkill /F /IM kvm.exe >nul 2>&1",
        'schtasks /delete /tn "SoftwareKVM" /f >nul 2>&1',
        'netsh advfirewall firewall delete rule name="SoftwareKVM-In" >nul 2>&1',
        'netsh advfirewall firewall delete rule name="SoftwareKVM-TCP" >nul 2>&1',
        'powershell -NoProfile -Command "Remove-ItemProperty -Path \'HKCU:\\Software\\'
        'Microsoft\\Windows\\CurrentVersion\\Run\' -Name \'SoftwareKVM\' -ErrorAction SilentlyContinue; '
        'Remove-Item -Path \'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\'
        'SoftwareKVM\' -Recurse -Force -ErrorAction SilentlyContinue" >nul 2>&1',
        f'if exist "{desktop_lnk}" del /f /q "{desktop_lnk}" >nul 2>&1',
        f'if exist "{start_menu}" rmdir /s /q "{start_menu}" >nul 2>&1',
        "echo 已卸载 软件KVM，正在清理文件...",
        f'start "" cmd /c "ping -n 3 127.0.0.1 >nul & rmdir /s /q ""{instdir}"""',
        "exit /b",
    ]))

    shortcuts = [{
        "lnk": start_lnk, "target": exe,
        "args": "", "workdir": instdir,
        "desc": f"{APP_NAME} {'服务端' if role == 'server' else '客户端'}",
    }]
    if opts.get("desktop", True):
        shortcuts.append({
            "lnk": desktop_lnk, "target": exe,
            "args": "", "workdir": instdir,
            "desc": f"{APP_NAME} {'服务端' if role == 'server' else '客户端'}",
        })
    shortcuts.append({
        "lnk": uninst_lnk, "target": uninst, "args": "",
        "workdir": instdir, "desc": f"卸载 {APP_NAME}",
    })
    make_shortcuts(shortcuts)
    registry_uninstall(instdir, uninst, exe)

    notes = []
    info = {"fw": "skip", "fw_bat": "", "task": "skip"}
    if role == "server":
        # 无论防火墙是否添加成功，都把一键脚本放到安装目录，方便事后补或换端口后重跑
        fw_bat = os.path.join(instdir, "添加防火墙规则.bat")
        write_fw_bat(fw_bat, exe, port)
        info["fw_bat"] = fw_bat

    # 防火墙 + 登录任务一次提权办完：分两次会让用户连看两个 UAC 弹窗
    want_fw = role == "server" and bool(opts.get("firewall"))
    want_task = bool(opts.get("autostart"))
    res = provision(exe, instdir, port, autostart=want_task, firewall=want_fw)

    fw_status, fw_msg = res["fw"]
    info["fw"] = fw_status
    if role == "server":
        if want_fw:
            log(f"[fw] {fw_status} {fw_msg}")
        notes.append("防火墙：" + fw_msg)
        if fw_status != "ok":
            notes.append("请右键安装目录里的「添加防火墙规则.bat」→ 以管理员身份运行"
                         "（不放行则副机连不上）")
    elif opts.get("firewall"):
        notes.append("客户端为主动外连，一般无需放行入站")

    task_status, task_msg = res["task"]
    info["task"] = task_status
    if want_task:
        log(f"[task] {task_status} {task_msg}")
        if task_status == "ok":
            notes.append("开机自启：" + task_msg)
            notes.append("（两台都勾选，跨屏才能控制对方的「以管理员身份运行」窗口）")
        else:
            # 任务拿不到管理员权限时退回 HKCU Run：先保住「开机自启」这个承诺，
            # 但要说清代价，别让用户以为管理员窗口已经能点了。
            if set_autostart(exe, role):
                notes.append("开机自启：已按普通权限自启（" + task_msg + "）")
            notes.append("代价：跨屏无法操作管理员窗口。要补上，右键安装包→以管理员身份运行，"
                         "勾选「开机自启」重装一次即可")

    summary = (f"安装完成\n\n位置：{instdir}\n角色："
               f"{'主机（服务端）' if role == 'server' else '副机（客户端）'}\n"
               f"端口：{port}\n连接密钥：{secret}")
    if notes:
        summary += "\n" + "\n".join(notes)
    if role == "server":
        summary += "\n\n副机安装时请填写上面这个「连接密钥」和端口。"
    if role == "client" and not opts.get("ip"):
        summary += "\n\n注意：未填写主机 IP，请编辑 config.json 后再启动。"
    return True, summary, [exe], info


# ---------------- 向导 ----------------
def run_wizard(auto: bool = False, prefill: str = "") -> dict | None:
    script = os.path.join(base_dir(), "wizard.ps1")
    if not os.path.exists(script):
        return None
    fd, out = tempfile.mkstemp(suffix=".json", prefix="kvm_wiz_")
    os.close(fd)
    try:
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-WindowStyle", "Hidden", "-File", script, "-Out", out]
        if prefill and os.path.exists(prefill):
            args += ["-Prefill", prefill]  # 升级安装时带出原配置，避免每次重填
        if auto:
            args.append("-AutoTest")
        subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=0x08000000)
        if not os.path.exists(out):
            return None
        with open(out, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if data.get("ok") else None
    except Exception:
        return None
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


def launch(argv: list) -> None:
    try:
        exe = argv[0]
        cwd = os.path.dirname(exe)
        subprocess.Popen([exe] + list(argv[1:]), cwd=cwd, creationflags=0x00000008)
    except Exception as e:
        msgbox(f"启动失败：{e}", APP_NAME, MB_OK | MB_ICONERROR)


def gui_main() -> int:
    existing = os.path.join(os.environ.get("LOCALAPPDATA", "."), "SoftwareKVM", "config.json")
    res = run_wizard(prefill=existing)
    if not res:
        return 0
    try:
        ok, message, target, info = install(res, log=lambda *a: None)
    except Exception as e:
        msgbox(f"安装失败：\n{e}", APP_NAME, MB_OK | MB_ICONERROR)
        return 1
    if not ok:
        msgbox(message, APP_NAME, MB_OK | MB_ICONERROR)
        return 1
    if msgbox(message + "\n\n现在启动吗？", APP_NAME, MB_YESNO | MB_ICONQUESTION) == IDYES:
        launch(target)
    # 防火墙没加上时，直接把一键脚本抛给用户，让它自己弹 UAC
    if info.get("fw") == "need_admin" and info.get("fw_bat") and os.path.exists(info["fw_bat"]):
        if msgbox("是否现在以管理员身份添加防火墙规则？\n\n"
                  "不放行入站，副机将无法连接主机。",
                  APP_NAME, MB_YESNO | MB_ICONQUESTION) == IDYES:
            try:
                os.startfile(info["fw_bat"])
            except Exception as e:
                msgbox(f"启动失败，请手动运行：\n{info['fw_bat']}\n\n{e}",
                       APP_NAME, MB_OK | MB_ICONERROR)
    return 0


def cli_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="KVM-Setup")
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--role", choices=["server", "client"], default="server")
    ap.add_argument("--dir", default=os.path.join(os.environ.get("LOCALAPPDATA", "."), "SoftwareKVM"))
    ap.add_argument("--ip", default="")
    ap.add_argument("--side", choices=["right", "left"], default="right")
    ap.add_argument("--sens", default="1.0")
    ap.add_argument("--align", choices=["stretch", "center", "top", "bottom"],
                    default="stretch", help="屏幕标定（纵向对齐）方式")
    ap.add_argument("--port", type=int, default=9999)
    ap.add_argument("--secret", default=SECRET_DEFAULT, help="留空自动生成随机密钥")
    ap.add_argument("--desktop", dest="desktop", action="store_true", default=True)
    ap.add_argument("--no-desktop", dest="desktop", action="store_false")
    ap.add_argument("--autostart", dest="autostart", action="store_true", default=False,
                    help="开机自启：建立「登录时以最高权限运行」的计划任务")
    ap.add_argument("--no-autostart", dest="autostart", action="store_false")
    ap.add_argument("--firewall", dest="firewall", action="store_true", default=True)
    ap.add_argument("--no-firewall", dest="firewall", action="store_false")
    ap.add_argument("--wizard-test", action="store_true")
    ap.add_argument("--fw-only", dest="fw_only", action="store_true",
                    help="只补防火墙规则（读 --dir 下的 kvm.exe 与 --port）")
    args = ap.parse_args(argv)
    if args.wizard_test:
        res = run_wizard(auto=True)
        print(json.dumps(res, ensure_ascii=False) if res else "WIZARD_FAILED")
        return 0 if res else 1
    if args.fw_only:
        exe = os.path.join(os.path.abspath(args.dir), "kvm.exe")
        if not os.path.exists(exe):
            print(f"找不到 {exe}，请用 --dir 指定安装目录")
            return 1
        print(f"ADMIN={is_admin()}")
        status, msg = add_firewall(exe, args.port)
        print(f"{status}: {msg}")
        return 0 if status == "ok" else 2
    opts = vars(args)
    ok, message, _, info = install(opts)
    print(message)
    print(f"FW_STATUS={info.get('fw')}")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--cli" in sys.argv[1:]:
        sys.exit(cli_main(sys.argv[1:]))
    sys.exit(gui_main())
