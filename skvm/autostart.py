# -*- coding: utf-8 -*-
"""开机自启：登录时以最高权限运行的计划任务。

为什么不用 `HKCU\\Run`：Run 项只能以当前（普通）完整性级别启动，低级键鼠钩子与
SendInput 都够不到「以管理员身份运行」的窗口 —— 表现为跨屏进得去、点不动那个窗口。
计划任务设 `RunLevel=HighestAvailable` 后，登录时由任务计划程序直接以完整令牌拉起，
**全程不弹 UAC**；卸载/重装时用一次提权即可。

Deskflow（Synergy/Barrier 后继）用「SYSTEM 服务 + 会话内守护」达到同一目的：
它要服务化是因为 GUI 与守护进程分离。我们是单进程，`LogonType=InteractiveToken`
的登录任务就等价 —— 托盘图标和全局钩子都在用户会话里，且不需要装服务。

安装器、托盘菜单、卸载脚本共用这里，别再各写一份（三处不一致比没有功能更糟）。
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import winreg

TASK_NAME = "SoftwareKVM"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 登录后延迟几秒再拉起：让 explorer（托盘区）与网络先就绪，避免图标抢不到托盘位
LOGON_DELAY_S = 8
CREATE_NO_WINDOW = 0x08000000


def task_user() -> str:
    dom = os.environ.get("USERDOMAIN", "").strip()
    usr = os.environ.get("USERNAME", "").strip()
    return f"{dom}\\{usr}" if dom else usr


def xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def logon_task_xml(exe: str, instdir: str, user: str | None = None) -> str:
    """登录任务定义。几个非默认值都是必要的：

    - `ExecutionTimeLimit=PT0S`：不限时。默认 72 小时会把常驻程序直接结束掉
    - `DisallowStartIfOnBatteries=false`：笔记本用电池时也启动（默认 true 会静默不跑）
    - `MultipleInstancesPolicy=IgnoreNew`：重复登录/手动启动不会起第二个
    - `LogonType=InteractiveToken`：跑在用户会话里，托盘图标与全局钩子才有效
    """
    user = xml_escape(user or task_user())
    exe = xml_escape(os.path.normpath(exe))
    wd = xml_escape(os.path.normpath(instdir))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>软件KVM：登录时以最高权限启动（可控制管理员窗口）</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
      <Delay>PT{LOGON_DELAY_S}S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <WorkingDirectory>{wd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def write_task_xml(exe: str, instdir: str) -> str:
    """写到临时文件返回路径。schtasks /XML 只认 Unicode，必须 UTF-16 + BOM。"""
    path = os.path.join(tempfile.gettempdir(), "kvm_task.xml")
    with open(path, "w", encoding="utf-16") as f:
        f.write(logon_task_xml(exe, instdir))
    return path


def decode_console(raw: bytes) -> str:
    """schtasks/netsh 的输出是 OEM(GBK) 代码页。"""
    for enc in ("mbcs", "gbk", "utf-8"):
        try:
            return raw.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace").strip()


def schtasks(args: list, timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(["schtasks"] + args, capture_output=True,
                           creationflags=CREATE_NO_WINDOW, timeout=timeout)
    except Exception as e:
        return -1, str(e)
    return r.returncode, decode_console((r.stdout or b"") + (r.stderr or b""))


def create_args(xml_path: str) -> list:
    return ["/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"]


def delete_args() -> list:
    return ["/Delete", "/TN", TASK_NAME, "/F"]


def task_exists(name: str = TASK_NAME) -> bool:
    return schtasks(["/Query", "/TN", name])[0] == 0


def task_run_level(name: str = TASK_NAME) -> str | None:
    """读回任务权限级别：highest / limited / None（查不到）。

    只看「任务建出来了」是不够的：非管理员组用户建出来的任务会是最小权限，
    那时用户以为已经能操作管理员窗口，实际还是不能。
    """
    rc, out = schtasks(["/Query", "/TN", name, "/XML"])
    if rc != 0:
        return None
    if "HighestAvailable" in out:
        return "highest"
    if "LeastPrivilege" in out:
        return "limited"
    return None


# ---------- HKCU Run（普通权限的降级路径） ----------
def run_value() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            v, _ = winreg.QueryValueEx(k, TASK_NAME)
            return str(v)
    except OSError:
        return None


def remove_run_value() -> None:
    """任务接管自启后必须清掉 Run，否则登录时两个入口各起一次。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, TASK_NAME)
    except OSError:
        pass


def set_run_value(exe: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, TASK_NAME, 0, winreg.REG_SZ, f'"{exe}"')
        return True
    except OSError:
        return False


def enabled() -> bool:
    """任务或 Run 任一存在即视为已开启自启。"""
    return task_exists() or run_value() is not None


def install_task(exe: str, instdir: str) -> tuple[bool, str]:
    """直接建任务（调用方须已有管理员权限）。成功时清掉 Run 值。"""
    try:
        xml_path = write_task_xml(exe, instdir)
    except OSError as e:
        return False, f"写入任务定义失败：{e}"
    rc, out = schtasks(create_args(xml_path))
    if rc == 0 and task_exists():
        remove_run_value()
        return True, f"登录时以管理员权限自启（延迟 {LOGON_DELAY_S}s，不弹 UAC）"
    return False, (out or f"schtasks 退出码 {rc}（需要管理员权限）")


def remove_task() -> tuple[bool, str]:
    if not task_exists():
        remove_run_value()
        return True, "已关闭开机自启"
    rc, out = schtasks(delete_args())
    if rc == 0 and not task_exists():
        remove_run_value()
        return True, "已关闭开机自启"
    return False, (out or f"schtasks 退出码 {rc}（需要管理员权限）")
