# -*- coding: utf-8 -*-
"""跨模块共享的协议常量。"""
from __future__ import annotations


# 协议版本：2 起主机发「绝对坐标 + 时间戳」的 mov 帧，副机按时间插值播放。
# 没有 proto 字段的老客户端只认 rel（相对位移），主机自动降级。
PROTO = 2
# 播放队列的硬上限：正常情况下缓冲只有 1~3 帧，触到上限说明排期跑偏了
MAX_QUEUE = 12
