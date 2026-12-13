# -*- coding: utf-8 -*-
"""链路诊断与「有线直通」开关的测试。

这三样东西决定用户能不能自己判断「该不该换有线」：
  - _link_line 把延迟拆成 采样栅格 / 网络 RTT / 副机注入 三段
  - link_grade 给出可直接读的分级
  - wired_cmd 在有线与自适应之间切换副机配置
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from skvm.cli import wired_cmd
from skvm.client import Client
from skvm.server import Server
from skvm.util import link_grade, local_ipv4


def _srv() -> Server:
    return Server({"role": "server", "port": 9999, "secret": "x"})


class TestLinkLine(unittest.TestCase):
    def test_three_segments_present(self):
        s = _srv()
        for v in (0.0004, 0.0005, 0.0006, 0.0012):
            s.rtts.append(v)
        s.peer_hz = 125
        s.peer_buf = 0.0
        s.raw_stat.med = 0.008
        line = s._link_line()
        self.assertIn("RTT p50", line)
        self.assertIn("p95", line)
        self.assertIn("抖动", line)
        self.assertIn("副机缓冲 0.0ms（直通）", line)
        self.assertIn("副机注入 125 帧/s", line)
        self.assertIn("主机采样 8.0ms（125Hz）", line)
        self.assertIn("有线级", line)

    def test_old_peer_reports_unknown(self):
        s = _srv()
        self.assertIn("RTT 未知", s._link_line())

    def test_jitter_is_measured_in_time_order(self):
        """抖动必须是「相邻两次之差」，排序后再算会得到 0。"""
        s = _srv()
        for v in (0.001, 0.002, 0.003, 0.004):
            s.rtts.append(v)
        self.assertIn("抖动 1.00ms", s._link_line())

    def test_slow_mouse_sampling_shows_up(self):
        s = _srv()
        s.rtts.extend([0.0005] * 5)
        s.raw_stat.med = 0.008
        self.assertIn("125Hz", s._link_line())


class TestGrade(unittest.TestCase):
    def test_grades(self):
        self.assertEqual(link_grade(0.5, 0.1), "有线级")
        self.assertEqual(link_grade(5.0, 1.0), "局域网")
        self.assertEqual(link_grade(15.0, 4.0), "抖动偏大")


class TestLocalIpv4(unittest.TestCase):
    def test_shape(self):
        addrs = local_ipv4()
        self.assertTrue(addrs, "应至少返回一个本机地址")
        for ip, is_default in addrs:
            self.assertIsInstance(ip, str)
            self.assertNotIn(":", ip, "只返回 IPv4")
            self.assertIsInstance(is_default, bool)


class TestPongCarriesBuffer(unittest.TestCase):
    """主机要靠 pong 里的 buf 才能算出「副机缓冲」这一段延迟。"""

    def test_pong_reports_buffer(self):
        c = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999,
                    "motion_pacing": False})
        sent = []

        class _FakeConn:
            def send(self, obj):
                sent.append(obj)
                return True

        c.conn = _FakeConn()
        c._on_msg({"t": "ping", "ts": 123.0})
        self.assertTrue(sent, "收到 ping 必须回 pong")
        self.assertEqual(sent[-1]["t"], "pong")
        self.assertIn("buf", sent[-1])
        self.assertEqual(sent[-1]["buf"], 0.0, "直通模式缓冲应为 0")

    def test_pacer_defaults_to_none(self):
        """run() 之前到达消息不能因为 pacer 未初始化而抛 AttributeError。"""
        c = Client({"role": "client", "server_ip": "127.0.0.1", "port": 9999,
                    "motion_pacing": False})
        self.assertIsNone(c.pacer)
        c._on_msg({"t": "mov", "x": 10, "y": 10, "ts": 1.0})   # 不应抛异常


class TestWiredCmd(unittest.TestCase):
    def test_toggle_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"role": "client", "motion_pacing": "auto",
                           "motion_predict": "auto"}, f)
            self.assertEqual(wired_cmd("on", p), 0)
            with open(p, encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertIs(cfg["motion_pacing"], False)
            self.assertIs(cfg["motion_predict"], False)
            self.assertEqual(cfg["role"], "client", "不应改动其他字段")

            self.assertEqual(wired_cmd("off", p), 0)
            with open(p, encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertEqual(cfg["motion_pacing"], "auto")
            self.assertEqual(cfg["motion_predict"], "auto")

    def test_bad_action(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"role": "client"}, f)
            self.assertEqual(wired_cmd("maybe", p), 2)

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(wired_cmd("on", os.path.join(d, "nope.json")), 1)


if __name__ == "__main__":
    unittest.main()
