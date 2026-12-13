# -*- coding: utf-8 -*-
"""日志：窗口化 exe 没有 stdout，必须同时写 kvm.log 才能事后排查。"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time

from .paths import HERE


def _force_utf8():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_force_utf8()

LOG_PATH = os.path.join(HERE, "kvm.log")
_LOG_LOCK = threading.Lock()


def _attach_console():
    """窗口化 exe 没有控制台；被 cmd/bat 调用时挂到父控制台，让输出可见。"""
    if sys.stdout is not None:
        return
    try:
        k32 = ctypes.WinDLL("kernel32")
        if k32.AttachConsole(ctypes.c_uint(-1).value):
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = sys.stdout
    except Exception:
        pass


def log(*args):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(a) for a in args)
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass
    try:
        with _LOG_LOCK:
            try:
                if os.path.getsize(LOG_PATH) > 1500000:
                    os.replace(LOG_PATH, LOG_PATH + ".1")
            except OSError:
                pass
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def _msgbox(text: str, title: str = "软件KVM"):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        pass
