# -*- coding: utf-8 -*-
"""零碎工具函数。"""
from __future__ import annotations


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def local_ipv4() -> list[tuple[str, bool]]:
    """本机 IPv4 地址列表，第二项表示它是不是「默认出口」。

    副机要填的是「能路由到副机」的那一个。机器上同时有蓝牙虚拟网卡
    （169.254.x.x）时非常容易填错，所以必须把默认出口标出来。
    """
    import socket

    default = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # 不实际发包：connect 只让系统选一次出口路由
            s.connect(("10.255.255.255", 1))
            default = s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        pass

    out: list[tuple[str, bool]] = []
    seen: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("127.") or ip in seen:
                continue
            seen.add(ip)
            out.append((ip, ip == default))
    except OSError:
        pass
    if default and default not in seen:
        out.append((default, True))
    out.sort(key=lambda t: (not t[1], t[0]))
    return out


def link_grade(p95_ms: float, jitter_ms: float) -> str:
    """按 RTT 分位数与抖动给链路分个档，供日志直接读。"""
    if p95_ms <= 2.0 and jitter_ms <= 0.5:
        return "有线级"
    if p95_ms <= 8.0 and jitter_ms <= 2.0:
        return "局域网"
    return "抖动偏大"
