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
"""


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
