# -*- coding: utf-8 -*-
"""零碎工具函数。"""
from __future__ import annotations


def clamp(v, lo, hi):
    return max(lo, min(hi, v))
