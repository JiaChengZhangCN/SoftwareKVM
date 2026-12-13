# -*- coding: utf-8 -*-
"""自检与诊断命令：selftest / cursortest / buttontest。"""
from __future__ import annotations

import ctypes
import socket
import time

from .buttons import BTN_TO_FLAGS, btn_mouse_data
from .client import Client
from .logutil import log
from .protocol import decode_stream, encode
from .server import Server
from .win32input import (
    INPUT, LLKHF_EXTENDED, LLKHF_UP,
    MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP,
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MOUSEHWHEEL,
    WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_XBUTTONDOWN, WM_XBUTTONUP,
    HookEngine, WinInput, XBUTTON1, XBUTTON2, cursor_showing,
)


def cursor_test(seconds: float = 6.0) -> bool:
    """独立验证「本机光标隐藏」是否生效：运行后 6 秒内指针应消失再出现。"""
    log("=== 光标隐藏自测：接下来 6 秒内本机鼠标指针应该消失 ===")
    eng = HookEngine(lambda *a: False, lambda *a: False, lambda *a: None, log)
    eng.start()
    if not eng.wait_ready(3):
        log("[cursor] 钩子线程未就绪，自测中止")
        return False
    eng.set_cursor_hidden(True)
    log(f"[cursor] 隐藏请求已发出，visible={cursor_showing()}（应为 False）")
    time.sleep(seconds)
    eng.set_cursor_hidden(False)
    log(f"[cursor] 已恢复，visible={cursor_showing()}（应为 True）")
    eng.stop()
    eng.join(2)
    return True


def selftest():
    import ctypes as _ct

    from .win32input import KBDLLHOOKSTRUCT, MSLLHOOKSTRUCT, RAWINPUT, RAWINPUTDEVICE

    log("=== 自测开始 ===")
    log(f"屏幕: {WinInput.screen_size()}")
    log(f"INPUT 结构: {_ct.sizeof(INPUT)} 字节")
    assert _ct.sizeof(INPUT) in (28, 40), "INPUT 结构大小异常"
    assert _ct.sizeof(MSLLHOOKSTRUCT) > 0 and _ct.sizeof(KBDLLHOOKSTRUCT) > 0
    assert _ct.sizeof(RAWINPUTDEVICE) > 0 and _ct.sizeof(RAWINPUT) > 0
    pos = WinInput.cursor_pos()
    log(f"当前光标: {pos}")
    seq = WinInput.clipboard_seq()
    log(f"剪贴板序号: {seq}")

    # 协议回环：一次写入多帧，覆盖粘帧/拆包、中文与 float 时间戳
    frames = [
        {"t": "rel", "dx": 5, "dy": -3, "s": "中文"},
        {"t": "mov", "x": 1234, "y": 567, "ts": 12345.6789},
        {"t": "btn", "code": "x2down", "data": 2},
    ]
    a, b = socket.socketpair()
    got = []
    try:
        a.sendall(b"".join(encode(m) for m in frames))
        a.shutdown(socket.SHUT_WR)
        decode_stream(b, lambda m: got.append(m))
    finally:
        a.close()
        b.close()
    assert got == frames, f"协议回环失败: {got}"
    log(f"协议回环({len(frames)} 帧): OK")

    # 侧键（前进/后退 = 第 4/5 键）映射：主机发 x1down/x2down，
    # 副机必须按 XBUTTON1/XBUTTON2 注入，否则浏览器里点了没反应
    assert BTN_TO_FLAGS["x1down"] == MOUSEEVENTF_XDOWN and BTN_TO_FLAGS["x1up"] == MOUSEEVENTF_XUP
    assert BTN_TO_FLAGS["x2down"] == MOUSEEVENTF_XDOWN and BTN_TO_FLAGS["x2up"] == MOUSEEVENTF_XUP
    assert btn_mouse_data("x1down") == XBUTTON1 and btn_mouse_data("x2up") == XBUTTON2
    assert btn_mouse_data("ldown") == 0 and btn_mouse_data("x1down", 9) == XBUTTON1
    log("侧键映射(前进/后退): OK")

    # 端到端：主机钩子回调 → JSON 消息 → 副机消息处理 → SendInput 参数
    class _FakeConn:
        alive = True

        def __init__(self):
            self.sent = []

        def send(self, obj):
            self.sent.append(obj)
            return True

    srv = Server({"role": "server", "port": 9999, "secret": "x"})
    srv.conn = _FakeConn()
    srv.active = "peer"
    srv.peer_proto = 2
    srv.pw, srv.ph = WinInput.screen_size()
    info = MSLLHOOKSTRUCT()
    info.mouseData = XBUTTON2 << 16          # 高字 = 哪个 X 键
    srv.on_mouse(WM_XBUTTONDOWN, info, 0)
    srv.on_mouse(WM_XBUTTONUP, info, 0)
    info.mouseData = ctypes.c_uint32(-120 << 16).value
    srv.on_mouse(WM_MOUSEHWHEEL, info, 0)
    sent = srv.conn.sent
    assert [m.get("code") for m in sent[:2]] == ["x2down", "x2up"], sent
    assert all(m.get("data") == XBUTTON2 for m in sent[:2]), sent
    assert sent[2]["t"] == "wheel" and sent[2]["h"] is True and sent[2]["d"] == -120, sent

    injected = []
    real_button = WinInput.button
    WinInput.button = staticmethod(lambda flags, data=0: injected.append((flags, data)))
    try:
        cli = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999,
                      "motion_pacing": False})
        cli.pacer = None
        for m in sent:
            cli._on_msg(m)
    finally:
        WinInput.button = real_button
    assert injected[:2] == [(MOUSEEVENTF_XDOWN, XBUTTON2), (MOUSEEVENTF_XUP, XBUTTON2)], injected
    log("端到端 侧键/横向滚轮路由: OK")

    # 剪贴板写入读回（恢复原内容）
    old = WinInput.clipboard_get()
    marker = "KVM_SELFTEST_" + str(int(time.time()))
    WinInput.clipboard_set(marker)
    assert WinInput.clipboard_get() == marker, "剪贴板写入失败"
    if old:
        WinInput.clipboard_set(old)
    log("剪贴板读写: OK")

    # 钩子与 Raw Input 初始化（安装后立即卸载）
    events = {"mouse": 0, "key": 0, "raw": 0}
    eng = HookEngine(lambda *a: events.__setitem__("mouse", events["mouse"] + 1) or False,
                     lambda *a: events.__setitem__("key", events["key"] + 1) or False,
                     lambda *a: events.__setitem__("raw", events["raw"] + 1),
                     log)
    eng.start()
    ok = eng.wait_ready(3)
    log(f"钩子安装: {'OK' if ok else '失败'}")
    eng.stop()
    eng.join(3)
    log("=== 自测通过 ===")
    return ok


VK_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "CapsLock",
    0x1B: "Esc", 0x20: "Space", 0x21: "PageUp", 0x22: "PageDown", 0x23: "End",
    0x24: "Home", 0x25: "←", 0x26: "↑", 0x27: "→", 0x28: "↓",
    0x2C: "PrintScreen", 0x2D: "Insert", 0x2E: "Delete",
    0x5B: "左Win", 0x5C: "右Win", 0x5D: "Menu",
    0x90: "NumLock", 0x91: "ScrollLock",
    0xA0: "左Shift", 0xA1: "右Shift", 0xA2: "左Ctrl", 0xA3: "右Ctrl",
    0xA4: "左Alt", 0xA5: "右Alt",
    0xA6: "浏览器后退", 0xA7: "浏览器前进", 0xA8: "浏览器刷新",
    0xA9: "浏览器停止", 0xAA: "浏览器搜索", 0xAB: "浏览器收藏",
    0xAC: "浏览器主页",
    0xAD: "静音", 0xAE: "音量-", 0xAF: "音量+",
    0xB0: "下一曲", 0xB1: "上一曲", 0xB2: "停止播放", 0xB3: "播放/暂停",
    0xB4: "启动邮件", 0xB5: "启动媒体", 0xB6: "启动应用1", 0xB7: "启动应用2",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
    0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}


def vk_name(vk: int) -> str:
    if 0x30 <= vk <= 0x39:
        return chr(vk)
    if 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"小键盘{vk - 0x60}"
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    return VK_NAMES.get(vk, f"VK_{vk:#04x}")


def buttontest(seconds: float = 0.0):
    """逐条打印物理鼠标键 / 键盘键的「真实形态」，用来确认多功能键到底发的是什么。

    按一下鼠标侧键或雷蛇/罗技的宏键，看输出：
      XBUTTON1/XBUTTON2      → 标准第 4/5 键，跨屏会转发成前进/后退
      键盘事件 + injected=1  → 驱动把按键映射成了键盘宏，走键盘转发
      什么都没有             → 固件级按键（DPI/灯效/板载配置）或被厂商软件独占，转发不了
    """
    mouse_names = {
        WM_LBUTTONDOWN: "左键按下", WM_LBUTTONUP: "左键抬起",
        WM_RBUTTONDOWN: "右键按下", WM_RBUTTONUP: "右键抬起",
        WM_MBUTTONDOWN: "中键按下", WM_MBUTTONUP: "中键抬起",
        WM_MOUSEWHEEL: "滚轮", WM_MOUSEHWHEEL: "横向滚轮",
    }
    stat = {"x": 0, "key": 0, "macro": 0, "other": 0, "move": 0}

    def on_mouse(wparam, info, extra):
        data = int(info.mouseData)
        if wparam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            hi = (data >> 16) & 0xFFFF
            idx = hi if hi else 0
            what = f"XBUTTON{idx}" if idx else "XBUTTON?"
            hint = "（后退/第4键）" if idx == 1 else ("（前进/第5键）" if idx == 2 else "")
            stat["x"] += 1
            log(f"[btn] {what}{hint} {'按下' if wparam == WM_XBUTTONDOWN else '抬起'}"
                f"  mouseData=0x{data:08X}  屏幕坐标=({info.pt.x},{info.pt.y})")
            return False
        if wparam in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
            delta = ctypes.c_short((data >> 16) & 0xFFFF).value
            log(f"[btn] {mouse_names[wparam]} {delta:+d}"
                f"（{'横向' if wparam == WM_MOUSEHWHEEL else '纵向'}）")
            stat["other"] += 1
            return False
        if wparam in mouse_names:
            log(f"[btn] {mouse_names[wparam]}  ({info.pt.x},{info.pt.y})")
            stat["other"] += 1
            return False
        if wparam == WM_MOUSEMOVE:      # 只计数，不刷屏
            stat["move"] += 1
        return False

    def on_key(wparam, info):
        vk = int(info.vkCode)
        flags = int(info.flags)
        up = bool(flags & LLKHF_UP)
        injected = bool(flags & 0x10)          # LLKHF_INJECTED
        scan = int(info.scanCode)
        if injected:
            stat["macro"] += 1
        stat["key"] += 1
        log(f"[key] {vk_name(vk):<12} vk=0x{vk:02X} scan=0x{scan:02X}"
            f" {'抬起' if up else '按下'}"
            f"{' 扩展' if flags & LLKHF_EXTENDED else ''}"
            f"{' [injected 驱动宏]' if injected else ''}"
            f"{'  ← 无扫描码，注入时走虚拟键' if scan == 0 else ''}")
        return False

    eng = HookEngine(on_mouse, on_key, lambda dx, dy: None, log)
    eng.start()
    if not eng.wait_ready(3):
        log("[btn] 钩子安装失败，无法测试")
        return False
    log("=== 按键测试开始 ===")
    log("请依次按：鼠标左/右/中键、滚轮、侧键（前进/后退），以及鼠标上的多功能键")
    log("雷蛇/罗技的宏键如果输出 [key] 且带 injected 标记，说明它走键盘转发，跨屏同样有效")
    if seconds > 0:
        log(f"{seconds:g} 秒后自动结束")
    else:
        log("按 Ctrl+C 结束（窗口版可加秒数参数：kvm.exe buttontest 20）")
    t0 = time.time()
    try:
        while True:
            time.sleep(0.1)
            if seconds > 0 and time.time() - t0 >= seconds:
                break
    except KeyboardInterrupt:
        pass
    eng.stop()
    eng.join(2)
    log(f"=== 按键测试结束 === 收到 X 键 {stat['x']} 次、键盘 {stat['key']} 次"
        f"（其中驱动注入 {stat['macro']} 次）、其它鼠标键 {stat['other']} 次")
    if stat["x"]:
        log("[btn] 结论：侧键走标准 XBUTTON，跨屏会转发成前进/后退（副机需 1.7.0+）")
    elif stat["macro"]:
        log("[btn] 结论：多功能键被驱动映射成了键盘事件，走键盘转发（同样能跨屏用）")
    elif stat["key"]:
        log("[btn] 结论：只收到普通键盘事件，没有 X 键。若侧键毫无输出，说明该键被厂商软件独占")
    else:
        log("[btn] 结论：本次没有收到任何按键。若你确实按了侧键/宏键却毫无输出，"
            "说明它由鼠标固件处理或被厂商软件独占，无法转发")
    return True
