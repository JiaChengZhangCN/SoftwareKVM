# -*- coding: utf-8 -*-
"""登录自启任务：XML 定义、参数拼装、开关状态判定。

这里只测纯逻辑。真正调 schtasks 建任务需要管理员权限，沙箱里也被安全策略拦，
所以「建出来是不是最高权限」由运行时的 task_run_level() 读回校验，不靠单测假装。
"""
import os
import tempfile
import unittest
from unittest import mock

from skvm import autostart

EXE = r"C:\Program Files\Software KVM\kvm.exe"
DIR = r"C:\Program Files\Software KVM"


class TestTaskXml(unittest.TestCase):
    def setUp(self):
        self.xml = autostart.logon_task_xml(EXE, DIR, user=r"PC-01\alice")

    def test_required_settings(self):
        self.assertIn("<RunLevel>HighestAvailable</RunLevel>", self.xml)
        # 不限时：默认 72 小时会把常驻程序直接结束掉
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", self.xml)
        # 笔记本用电池时也要启动，否则默认 true 会静默不跑
        self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", self.xml)
        # 跑在用户会话里，托盘与全局钩子才有效
        self.assertIn("<LogonType>InteractiveToken</LogonType>", self.xml)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", self.xml)
        self.assertIn("<Delay>PT%dS</Delay>" % autostart.LOGON_DELAY_S, self.xml)

    def test_trigger_and_principal_use_same_user(self):
        self.assertEqual(self.xml.count(r"PC-01\alice"), 2)

    def test_paths_are_bare_not_quoted(self):
        # schtasks 的 <Command>/<WorkingDirectory> 不接受带引号的路径，
        # 空格由元素边界处理；加了引号会整个路径找不到。
        self.assertIn(f"<Command>{EXE}</Command>", self.xml)
        self.assertIn(f"<WorkingDirectory>{DIR}</WorkingDirectory>", self.xml)

    def test_xml_escaping(self):
        xml = autostart.logon_task_xml(r"C:\a&b\k<v>.exe", r"C:\a&b", user="u")
        self.assertIn(r"C:\a&amp;b\k&lt;v&gt;.exe", xml)
        self.assertNotIn("k<v>", xml)

    def test_default_user_from_env(self):
        xml = autostart.logon_task_xml(EXE, DIR)
        self.assertIn(autostart.xml_escape(autostart.task_user()), xml)

    def test_written_file_is_utf16_with_bom(self):
        path = autostart.write_task_xml(EXE, DIR)
        try:
            with open(path, "rb") as f:
                head = f.read(2)
            self.assertEqual(head, b"\xff\xfe")      # schtasks /XML 只认 Unicode
            with open(path, "r", encoding="utf-16") as f:
                self.assertIn("HighestAvailable", f.read())
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


class TestArgs(unittest.TestCase):
    def test_create_args(self):
        xml = os.path.join(tempfile.gettempdir(), "kvm_task.xml")
        args = autostart.create_args(xml)
        self.assertEqual(args[:2], ["/Create", "/TN"])
        self.assertIn(autostart.TASK_NAME, args)
        self.assertIn("/XML", args)
        self.assertEqual(args[-1], "/F")             # 重装覆盖旧任务

    def test_delete_args(self):
        args = autostart.delete_args()
        self.assertEqual(args[0], "/Delete")
        self.assertIn(autostart.TASK_NAME, args)


class TestRunValue(unittest.TestCase):
    """降级路径用的 HKCU Run 值；改的是真实注册表，测完原样还原。"""

    def setUp(self):
        self.before = autostart.run_value()

    def tearDown(self):
        if self.before is None:
            autostart.remove_run_value()
        else:
            autostart.set_run_value(self.before.strip('"'))

    def test_set_and_remove(self):
        self.assertTrue(autostart.set_run_value(EXE))
        self.assertEqual(autostart.run_value(), f'"{EXE}"')
        autostart.remove_run_value()
        self.assertIsNone(autostart.run_value())

    def test_enabled_covers_both_paths(self):
        autostart.remove_run_value()
        with mock.patch.object(autostart, "task_exists", return_value=False):
            self.assertFalse(autostart.enabled())
            autostart.set_run_value(EXE)          # Run 值也算「已开启」
            self.assertTrue(autostart.enabled())


if __name__ == "__main__":
    unittest.main()
