# -*- coding: utf-8 -*-
"""应用根目录。

PyInstaller onefile 下 __file__ 指向临时解包目录（退出即删），配置和日志必须落在
exe 旁边，所以冻结态取 sys.executable 的目录；源码运行时取包目录的上一级。
"""
from __future__ import annotations

import os
import sys

if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
