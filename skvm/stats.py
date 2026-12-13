# -*- coding: utf-8 -*-
"""位移帧率与间隔分布统计。"""
from __future__ import annotations

import threading
import time
from collections import deque

from .logutil import log


class RateStat:
    """统计位移事件到达速率与间隔分布，用来判断「刷新率」卡在哪一端。

    中位间隔 ≈ 鼠标实际上报周期（8ms ≈ 125Hz，1ms ≈ 1000Hz），
    p95/最大间隔用来发现卡顿（网络抖动、GIL 抢占）。
    """

    def __init__(self, name: str, every: float = 5.0):
        self.name = name
        self.every = every
        self.count = 0
        self.last = None
        self.gaps = deque(maxlen=5000)
        self.med = 0.0          # 最近一次统计出的中位间隔（秒）＝鼠标实际上报周期
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def hit(self, n: int = 1) -> None:
        now = time.perf_counter()
        with self.lock:
            if self.last is not None:
                self.gaps.append(now - self.last)
            self.last = now
            self.count += n

    def loop(self) -> None:
        while not self.stop.is_set():
            self.stop.wait(self.every)
            with self.lock:
                self.count, count = 0, self.count
                gaps = sorted(self.gaps)
                self.gaps.clear()
            if not count:
                continue
            # 先取中位数当「鼠标上报周期」，只保留 <=3.5 倍中位的间隔算「连续移动」，
            # 否则用户自己停手产生的 30~90ms 空档会被误读成卡顿。
            active = [g for g in gaps if g < 0.2]
            if not active:
                continue
            med = active[len(active) // 2]
            self.med = med
            cont = [g for g in active if g <= med * 3.5]
            p95 = cont[int(len(cont) * 0.95)] if cont else 0.0
            jit = sum(1 for g in cont if g > med * 2.0)   # 抖动：间距超过两倍周期
            pauses = len(active) - len(cont)
            hz = (1.0 / med) if med > 0 else 0.0
            log(f"[stat] {self.name}: {count} 帧/{self.every:g}s"
                f"（{count / self.every:.0f} 帧/s），中位间隔 {med * 1000:.1f}ms"
                f"（≈{hz:.0f}Hz），连续段 p95 {p95 * 1000:.1f}ms，"
                f"抖动 {jit} 次，停顿 {pauses} 次")
