# -*- coding: utf-8 -*-
"""核心链路回归测试（标准库 unittest，零依赖）。

跑法：
    python -m unittest discover -s tests -v

覆盖不依赖真实两台机器的部分：按钮路由、协议编解码、播放器插值、配置与密钥。
真机手感（延迟/跟随）只能在两台电脑上实测。
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest

from skvm import config as cfgmod
from skvm import protocol as proto
from skvm.client import Client
from skvm.pacer import MotionPacer
from skvm.server import Server
from skvm.win32input import (
    MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, MSLLHOOKSTRUCT, WM_MOUSEHWHEEL,
    WM_XBUTTONDOWN, WM_XBUTTONUP, XBUTTON2, WinInput,
)


class FakeConn:
    """只记录发出的消息，避免测试依赖真实网络。"""

    alive = True

    def __init__(self):
        self.sent = []

    def send(self, obj):
        self.sent.append(obj)
        return True


def make_server(**kw):
    cfg = {"role": "server", "port": 9999, "secret": "x"}
    cfg.update(kw)
    return Server(cfg)


class TestButtonRouting(unittest.TestCase):
    def test_side_buttons_and_hwheel(self):
        """主机钩子 → 协议帧：第 5 键应编码成 x2down/x2up + XBUTTON2。"""
        srv = make_server()
        srv.conn = FakeConn()
        srv.active = "peer"
        srv.peer_proto = 2
        srv.pw, srv.ph = WinInput.screen_size()

        info = MSLLHOOKSTRUCT()
        info.mouseData = XBUTTON2 << 16
        srv.on_mouse(WM_XBUTTONDOWN, info, 0)
        srv.on_mouse(WM_XBUTTONUP, info, 0)
        info.mouseData = (-120 << 16) & 0xFFFFFFFF
        srv.on_mouse(WM_MOUSEHWHEEL, info, 0)

        sent = srv.conn.sent
        self.assertEqual([m.get("code") for m in sent[:2]], ["x2down", "x2up"])
        self.assertTrue(all(m.get("data") == XBUTTON2 for m in sent[:2]))
        self.assertEqual(sent[2], {"t": "wheel", "d": -120, "h": True})

    def test_client_injects_xbutton(self):
        """副机注入侧键时必须带 mouseData，否则系统当成空按键。"""
        injected = []
        real = WinInput.button
        WinInput.button = staticmethod(lambda flags, data=0: injected.append((flags, data)))
        try:
            cli = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999})
            cli.pacer = None
            cli._on_msg({"t": "btn", "code": "x2down", "data": 2})
            cli._on_msg({"t": "btn", "code": "x2up", "data": 2})
        finally:
            WinInput.button = real
        self.assertEqual(injected, [(MOUSEEVENTF_XDOWN, XBUTTON2),
                                    (MOUSEEVENTF_XUP, XBUTTON2)])

    def test_media_key_without_scan(self):
        """无扫描码的键（媒体键/驱动宏）要退回虚拟键注入，否则被系统丢弃。"""
        sent = []
        real = WinInput._send
        WinInput._send = staticmethod(lambda *ins: sent.append(ins[0]))
        try:
            WinInput.key(0xB3, 0, True, False)      # VK_MEDIA_PLAY_PAUSE
            media = sent[-1]
            WinInput.key(0x41, 0x1E, False, False)  # 普通字母 A
            letter = sent[-1]
        finally:
            WinInput._send = real
        self.assertEqual(media.ki.wVk, 0xB3)
        self.assertFalse(media.ki.dwFlags & 0x0008, "媒体键不该走扫描码")
        self.assertTrue(letter.ki.dwFlags & 0x0008, "普通键应走扫描码")


class TestProtocol(unittest.TestCase):
    def test_frames_roundtrip(self):
        """多帧连写：粘帧/拆包、中文、float 时间戳都要原样还原。"""
        frames = [
            {"t": "rel", "dx": 5, "dy": -3, "s": "中文"},
            {"t": "mov", "x": 1234, "y": 567, "ts": 12345.6789},
            {"t": "btn", "code": "x2down", "data": 2},
        ]
        a, b = socket.socketpair()
        got = []
        try:
            a.sendall(b"".join(proto.encode(m) for m in frames))
            a.shutdown(socket.SHUT_WR)
            proto.decode_stream(b, got.append)
        finally:
            a.close()
            b.close()
        self.assertEqual(got, frames)

    def test_server_sends_absolute_positions(self):
        """协议 v2：控制对端时主机发的是绝对坐标 + 采样时间戳。"""
        srv = make_server(peer_side="right", peer_width=1600, peer_height=900)
        srv.conn = FakeConn()
        srv.active = "peer"
        srv.peer_proto = 2
        srv.pw, srv.ph = 1600, 900
        srv.vx, srv.vy = srv.w + 5, 300
        for _ in range(20):
            srv.on_raw(3, 0)

        sent = srv.conn.sent
        self.assertEqual(len(sent), 20)
        self.assertTrue(all(m["t"] == "mov" and "ts" in m for m in sent))
        xs = [m["x"] for m in sent]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(xs[0], 8)          # 第 4 个像素就进入对端，映射为 0 起点
        self.assertTrue(all(0 <= m["x"] < 1600 and 0 <= m["y"] < 900 for m in sent))


class TestEndToEnd(unittest.TestCase):
    """主机发帧 → Connection 收发线程 → 副机路由 → SendInput，一条链走完。

    不装钩子、不绑端口，用 socketpair 代替网络，避免测试干扰正在运行的实例。
    """

    def test_server_frames_reach_client(self):
        a, b = socket.socketpair()
        conn = proto.Connection(a, lambda m: False, None, lambda *x: None)
        srv = make_server(peer_side="right", peer_width=1600, peer_height=900)
        srv.conn = conn
        srv.active = "peer"
        srv.peer_proto = 2
        srv.pw, srv.ph = 1600, 900
        srv.vx, srv.vy = srv.w + 5, 300
        conn.start()

        moves = []
        real = WinInput.move_to
        WinInput.move_to = staticmethod(lambda x, y: moves.append((x, y)))
        done = threading.Event()
        seen = []

        cli = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999})
        cli.pacer = None

        def on_msg(m):
            cli._on_msg(m)
            seen.append(m.get("x"))
            if len(seen) >= 20:
                done.set()

        threading.Thread(target=proto.decode_stream, args=(b, on_msg),
                         daemon=True).start()
        try:
            for _ in range(20):
                srv.on_raw(3, 0)
            self.assertTrue(done.wait(3.0), f"只收到 {len(seen)} 帧")
            self.assertEqual(moves[-1], (65, srv.align.to_peer(300)))  # 起点 5 + 20×3
        finally:
            conn.close()
            WinInput.move_to = real
            try:
                b.close()
            except OSError:
                pass


class TestPacer(unittest.TestCase):
    def test_interpolates_and_lands_exactly(self):
        """按时间播放：注入次数明显多于收到的帧数，且最后精确停在目标点。"""
        moves = []
        real = WinInput.move_to
        WinInput.move_to = staticmethod(lambda x, y: moves.append((x, y)))
        pacer = MotionPacer(print, None, False)     # 关预测，只验插值
        try:
            pacer.start()
            t0 = time.perf_counter()
            for k in range(25):                     # 125Hz 采样，但每 4ms 就送一帧
                pacer.push(200 + k * 20, 400, t0 + k * 0.008)
                time.sleep(0.004)
            time.sleep(0.25)
        finally:
            pacer.stop.set()
            pacer.wake.set()
            pacer.join(2)
            WinInput.move_to = real

        self.assertGreater(len(moves), 25, "插值没有产生额外的注入点")
        self.assertEqual(moves[-1], (680, 400))
        xs = [x for x, _ in moves]
        start = next(i for i, x in enumerate(xs) if x <= 201)
        self.assertEqual(xs[start:], sorted(xs[start:]), "轨迹出现回退")


class TestConfig(unittest.TestCase):
    def test_template_and_secret(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config_server.json")
            cfg = cfgmod._load_cfg("server", path)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(len(cfg["secret"]), 16)
            self.assertEqual(cfgmod._load_cfg("server", path)["secret"], cfg["secret"],
                             "重载后密钥不该变")

    def test_legacy_secret_rotated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config_server.json")
            cfg = dict(cfgmod.TEMPLATES["server"],
                       secret=cfgmod.LEGACY_DEFAULT_SECRET)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            cfgmod._load_cfg("server", path)
            with open(path, encoding="utf-8") as f:
                self.assertNotEqual(json.load(f)["secret"],
                                    cfgmod.LEGACY_DEFAULT_SECRET)


if __name__ == "__main__":
    unittest.main(verbosity=2)
