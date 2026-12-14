# -*- coding: utf-8 -*-
"""命令行入口与进程级初始化。"""
from __future__ import annotations

import json
import os
import sys
import threading

from .client import Client
from .config import _load_cfg, _peek_role, _role_from_cfg
from .cursor import heal_cursor_state
from .diagnostics import buttontest, cursor_test, selftest
from .logutil import LOG_PATH, _attach_console, _msgbox, log
from .paths import HERE
from .server import Server
from .win32input import begin_precise_timing

USAGE = """软件KVM —— 一套鼠标键盘控制两台 Windows 电脑

    python kvm.py server [config.json]   主机（持有物理鼠标键盘）
    python kvm.py client [config.json]   副机（被控制）
    python kvm.py selftest               环境自检
    python kvm.py cursortest             验证本机光标隐藏（6 秒）
    python kvm.py buttontest [秒数]      按键诊断：侧键/多功能键真实发出什么
    python kvm.py wired on|off           副机切「有线直通」/「自适应缓冲」
    python kvm.py autostart              查看开机自启状态（任务/权限级别/Run 值）
    python kvm.py autostart on|off       开启/关闭（开启需要管理员权限）
"""


def wired_cmd(action: str, cfg_path: str | None = None) -> int:
    """在「有线直通」与「自适应缓冲」之间切换（只影响副机）。

    有线链路（千兆 / Thunderbolt）的 RTT 抖动常在 0.5ms 以内，这时播放器的
    自适应缓冲反而是负担：它的下限是 0.9 个采样帧，125Hz 鼠标就是 7.2ms，
    比「收到就注入」慢了整整一个采样周期。所以有线场景应当关掉缓冲与预测。
    """
    path = cfg_path or os.path.join(HERE, "config.json")
    if not os.path.isabs(path):
        path = os.path.join(HERE, path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except OSError as e:
        print(f"读不到配置文件：{e}\n{path}")
        return 1
    except json.JSONDecodeError as e:
        print(f"配置文件格式错误：{e}\n{path}")
        return 1
    if not isinstance(cfg, dict):
        print(f"配置文件内容不是对象，请检查：{path}")
        return 1

    key = action.strip().lower()
    if key in ("on", "wired", "直通"):
        cfg["motion_pacing"] = False
        cfg["motion_predict"] = False
        desc = "有线直通：逐帧注入，无缓冲、无预测（延迟最低）"
    elif key in ("off", "auto", "自适应"):
        cfg["motion_pacing"] = "auto"
        cfg["motion_predict"] = "auto"
        desc = "自适应缓冲：抗抖动优先（WiFi / 跨交换机 / 虚拟网卡）"
    else:
        print("用法：kvm.exe wired on|off")
        return 2

    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"写入失败：{e}")
        return 1
    print(f"已切换为{desc}")
    if str(cfg.get("role") or "").lower() != "client":
        print(f"注意：当前配置 role={cfg.get('role')!r}，这两项只在副机（client）端生效")
    print(f"已写入 {path}，重启程序后生效")
    return 0


def autostart_cmd(action: str = "") -> int:
    """查看/切换开机自启。

    自启由「登录时以最高权限运行」的计划任务承担；切换它需要管理员权限
    （普通权限会被系统拒绝，这里如实报出来，不假装成功）。
    """
    from . import autostart as auto

    key = action.strip().lower()
    if key in ("on", "off", "开", "关"):
        exe = sys.executable if getattr(sys, "frozen", False) else \
            os.path.join(HERE, "kvm.py")
        enable = key in ("on", "开")
        ok, msg = (auto.install_task(exe, HERE) if enable else auto.remove_task())
        print(("已开启：" if enable else "已关闭：") + msg if ok else f"失败：{msg}")
        if not ok:
            print("提示：登录任务需要最高权限，请以管理员身份运行本程序后再切换；"
                  "或右键安装包勾选「开机自启」重装一次。")
        return 0 if ok else 2

    if key not in ("", "status", "状态"):
        print("用法：kvm.exe autostart [on|off]")
        return 2
    lvl = auto.task_run_level()
    run = auto.run_value()
    print(f"登录任务 {auto.TASK_NAME}："
          + ("已建立，权限 " + ("最高（可控制管理员窗口）" if lvl == "highest"
                              else f"{lvl}（无法控制管理员窗口）" if lvl
                              else "未知")
             if auto.task_exists() else "未建立"))
    print(f"HKCU Run 值：{run or '无'}")
    if auto.task_exists() and lvl == "highest":
        print("结论：登录时以管理员权限自启，不弹 UAC。")
    elif run:
        print("结论：自启走 Run 值（普通权限），跨屏无法操作管理员窗口。"
              "要补上：右键安装包 → 以管理员身份运行 → 勾选「开机自启」重装。")
    else:
        print("结论：没有开机自启。")
    return 0


def _engine_run(engine):
    try:
        engine.run()
    except Exception as e:
        log(f"运行异常: {e}")
        import traceback
        log(traceback.format_exc())


def main():
    raw = sys.argv[1:]
    relaunch = "--relaunch" in raw
    argv = [a for a in raw if not a.startswith("--")]
    cmd = argv[0].lower() if argv else ""

    # 输入链路对调度延迟敏感：把 GIL 切换间隔从 5ms 压到 0.5ms
    try:
        sys.setswitchinterval(0.0005)
    except Exception:
        pass
    # 系统默认时钟节拍 15.6ms，会把「按毫秒插值/等待」全变成 15.6ms 的大跳
    begin_precise_timing()
    heal_cursor_state()

    if cmd == "selftest":
        _attach_console()
        sys.exit(0 if selftest() else 1)

    if cmd == "cursortest":
        _attach_console()
        sys.exit(0 if cursor_test() else 1)

    if cmd == "buttontest":
        _attach_console()
        secs = 0.0
        if len(argv) > 1:
            try:
                secs = float(argv[1])
            except ValueError:
                secs = 0.0
        sys.exit(0 if buttontest(secs) else 1)

    if cmd == "wired":
        _attach_console()
        sys.exit(wired_cmd(argv[1] if len(argv) > 1 else "on",
                           argv[2] if len(argv) > 2 else None))

    if cmd == "autostart":
        _attach_console()
        sys.exit(autostart_cmd(argv[1] if len(argv) > 1 else ""))

    if cmd not in ("", "tray", "server", "client"):
        _attach_console()
        print(USAGE)
        return

    role_arg = cmd if cmd in ("server", "client") else None
    cfg_path = argv[1] if len(argv) > 1 else os.path.join(HERE, "config.json")
    if not os.path.isabs(cfg_path):
        cfg_path = os.path.join(HERE, cfg_path)

    role_hint = role_arg or _peek_role(cfg_path) or "server"
    try:
        cfg = _load_cfg(role_hint, cfg_path)
    except json.JSONDecodeError as e:
        log(f"配置文件格式错误: {e}")
        _msgbox(f"配置文件格式错误：\n{e}\n\n{cfg_path}")
        return
    except OSError as e:
        log(f"配置文件读写失败: {e}")
        _msgbox(f"配置文件读写失败：\n{e}\n\n{cfg_path}")
        return

    role = role_arg or _role_from_cfg(cfg, role_hint)
    log(f"启动：{'主机（服务端）' if role == 'server' else '副机（客户端）'} · 配置 {cfg_path}")

    engine = Server(cfg) if role == "server" else Client(cfg)
    threading.Thread(target=_engine_run, args=(engine,), daemon=True, name="engine").start()

    from .tray import run_tray
    run_tray(engine, role, cfg, cfg_path, log,
             allow_existing=relaunch, log_path=LOG_PATH)
