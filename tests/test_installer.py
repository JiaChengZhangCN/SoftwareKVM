# -*- coding: utf-8 -*-
"""installer 的返回契约：失败路径必须和成功路径一样返回 4 元组。

曾经两条早退路径 return False, msg, [] 只有 3 个值，gui_main 按 4 个解包
直接抛「not enough values to unpack (expected 4, got 3)」—— 副机安装失败时
用户只看到这句解包错误，真正的「无法写入 kvm.exe（占用/拒绝访问）」全被盖掉。
"""
import os
import tempfile
import unittest
from unittest import mock

import installer


class TestInstallReturnContract(unittest.TestCase):
    def test_missing_payload_returns_4_tuple(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(installer, "PAYLOAD", os.path.join(d, "nope")):
            res = installer.install(
                {"dir": os.path.join(d, "inst"), "role": "client",
                 "port": 9999, "ip": "192.168.3.4"},
                log=lambda *a: None)
        self.assertEqual(len(res), 4)
        ok, msg, target, info = res          # 必须可解包
        self.assertFalse(ok)
        self.assertIn("安装包损坏", msg)
        self.assertEqual(target, [])
        self.assertIsInstance(info, dict)

    def test_install_exe_failure_keeps_reason(self):
        d = tempfile.mkdtemp()
        payload = os.path.join(d, "payload")
        os.makedirs(payload)
        with open(os.path.join(payload, "kvm.exe"), "wb") as f:
            f.write(b"MZ")
        reason = "无法写入 kvm.exe（拒绝访问）。请先退出托盘程序"
        with mock.patch.object(installer, "PAYLOAD", payload), \
                mock.patch.object(installer, "_install_exe", return_value=(False, reason)):
            res = installer.install(
                {"dir": os.path.join(d, "inst"), "role": "client",
                 "port": 9999, "ip": "192.168.3.4"},
                log=lambda *a: None)
        ok, msg, target, info = res
        self.assertFalse(ok)
        self.assertIn("无法写入 kvm.exe", msg)
        self.assertEqual(target, [])
        self.assertIsInstance(info, dict)

    def test_gui_main_shows_real_reason_not_unpack_error(self):
        with mock.patch.object(installer, "run_wizard", return_value={"ok": True}), \
                mock.patch.object(installer, "install",
                                  return_value=(False, "真实原因：无法写入 kvm.exe", [], {})), \
                mock.patch.object(installer, "msgbox") as mb:
            rc = installer.gui_main()
        self.assertEqual(rc, 1)
        shown = mb.call_args[0][0]
        self.assertIn("真实原因", shown)
        self.assertNotIn("unpack", shown)

    def test_copy_retry_gives_up_with_last_error(self):
        d = tempfile.mkdtemp()
        src = os.path.join(d, "src.bin")
        with open(src, "wb") as f:
            f.write(b"x")
        # 目标目录不存在 -> 每次都 OSError，返回最后一次异常而不是 None
        err = installer._copy_retry(src, os.path.join(d, "no_dir", "dst.bin"),
                                    tries=2, wait=0.01)
        self.assertIsInstance(err, OSError)
        # 目标可写 -> 重试一次就成功，返回 None
        dst = os.path.join(d, "dst.bin")
        self.assertIsNone(installer._copy_retry(src, dst, tries=2, wait=0.01))
        self.assertTrue(os.path.exists(dst))


if __name__ == "__main__":
    unittest.main()
