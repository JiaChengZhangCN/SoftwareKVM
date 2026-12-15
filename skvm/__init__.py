# -*- coding: utf-8 -*-
"""软件KVM 内部模块。

分层（只允许上层 import 下层，避免循环依赖）：

    入口      kvm.py
    编排      cli
    诊断      diagnostics
    业务      server / client
    组件      pacer / clipboard / cursor / edgegate / autostart / stats / config
    基础      buttons / constants / util / logutil / paths
    外部      win32input（Win32 封装）/ protocol（帧协议）/ predict（卡尔曼）
"""

__version__ = "2.2.3"
