# -*- coding: utf-8 -*-
"""键盘转发：主机 on_key → key 消息；副机 key 消息 → WinInput.key 注入 + 失败统计。"""
import unittest
from unittest import mock

from skvm.server import Server
from skvm.win32input import KBDLLHOOKSTRUCT, LLKHF_EXTENDED, LLKHF_UP, WinInput


def _kinfo(vk, scan, up=False, ext=False):
    i = KBDLLHOOKSTRUCT()
    i.vkCode, i.scanCode = vk, scan
    i.flags = (LLKHF_UP if up else 0) | (LLKHF_EXTENDED if ext else 0)
    return i


class _Conn:
    alive = True

    def __init__(self):
        self.sent = []

    def send(self, o):
        self.sent.append(o)
        return True


class TestServerOnKey(unittest.TestCase):
    def setUp(self):
        self.srv = Server({"peer_side": "right", "hide_local_cursor": False})
        self.srv.conn = _Conn()
        self.srv.active = "peer"

    def test_combo_ctrl_c_forwarded_in_order(self):
        seq = [(0xA2, 0x1D, False), (0x43, 0x2E, False),
               (0x43, 0x2E, True), (0xA2, 0x1D, True)]
        for vk, sc, up in seq:
            self.assertTrue(self.srv.on_key(0x100, _kinfo(vk, sc, up)))
        got = [(m["vk"], m["scan"], m["up"]) for m in self.srv.conn.sent if m["t"] == "key"]
        self.assertEqual(got, seq)
        self.assertEqual(self.srv._key_n, 4)

    def test_local_does_not_forward(self):
        self.srv.active = "local"
        self.assertFalse(self.srv.on_key(0x100, _kinfo(0x41, 0x1E)))
        self.assertEqual(self.srv.conn.sent, [])
        self.assertEqual(self.srv._key_n, 0)

    def test_extended_flag_is_preserved(self):
        # 方向键/右 Ctrl 等扩展键：ext 必须原样带上，否则副机按成小键盘/普通键
        self.srv.on_key(0x100, _kinfo(0x26, 0x48, up=False, ext=True))
        m = self.srv.conn.sent[0]
        self.assertTrue(m["ext"])
        self.assertFalse(m["up"])

    def test_key_up_flag(self):
        self.srv.on_key(0x101, _kinfo(0x43, 0x2E, up=True))
        self.assertTrue(self.srv.conn.sent[0]["up"])


class TestClientOnKey(unittest.TestCase):
    def _client(self):
        from skvm.client import Client

        c = object.__new__(Client)          # 只补 _on_msg 的 key 分支用到的字段
        c.w, c.h = 1920, 1080
        c.pacer = None
        c._unknown_btns = set()
        c._key_n = 0
        c._key_bad = 0
        c.conn = None
        return c

    def test_key_message_calls_wininput_key(self):
        c = self._client()
        with mock.patch.object(WinInput, "key", return_value=1) as k:
            c._on_msg({"t": "key", "vk": 0x43, "scan": 0x2E, "ext": False, "up": False})
        k.assert_called_once_with(0x43, 0x2E, False, False)
        self.assertEqual((c._key_n, c._key_bad), (1, 0))

    def test_injection_failure_is_counted(self):
        c = self._client()
        with mock.patch.object(WinInput, "key", return_value=0):
            c._on_msg({"t": "key", "vk": 0x43, "scan": 0x2E, "ext": False, "up": True})
        self.assertEqual((c._key_n, c._key_bad), (1, 1))

    def test_extended_and_up_flags_reach_wininput(self):
        c = self._client()
        with mock.patch.object(WinInput, "key", return_value=1) as k:
            c._on_msg({"t": "key", "vk": 0x26, "scan": 0x48, "ext": True, "up": True})
        k.assert_called_once_with(0x26, 0x48, True, True)


if __name__ == "__main__":
    unittest.main()
