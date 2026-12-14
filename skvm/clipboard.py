# -*- coding: utf-8 -*-
"""双向剪贴板文本同步，带回环抑制。"""
from __future__ import annotations

import threading

from .logutil import log
from .win32input import WinInput


class ClipSync:
    """双向剪贴板文本同步，带回环抑制。"""

    def __init__(self, send_fn, log_fn=log):
        self.send = send_fn
        self.log = log_fn
        self.lock = threading.Lock()
        self.seq = WinInput.clipboard_seq()
        self.text = WinInput.clipboard_get()
        self.suppress_seq = None
        self.stop = threading.Event()

    def apply_remote(self, text: str):
        if not isinstance(text, str) or len(text) > 2_000_000:
            return
        with self.lock:
            WinInput.clipboard_set(text)
            self.seq = WinInput.clipboard_seq()
            self.suppress_seq = self.seq
            self.text = text

    def loop(self):
        while not self.stop.is_set():
            try:
                self._sync()
            except Exception as e:
                self.log(f"[clip] 读取剪贴板异常: {e}")
            self.stop.wait(0.35)

    def sync_now(self) -> None:
        """立刻比对并推送一次，用于切屏瞬间。

        轮询周期是 0.35s：在主机复制完马上过屏，很可能还没轮到下一次轮询，
        到副机粘贴出来的是旧内容。切屏时补一次，顺序上先于 focus 到达。
        """
        try:
            self._sync()
        except Exception as e:
            self.log(f"[clip] 立即同步异常: {e}")

    def _sync(self) -> None:
        seq = WinInput.clipboard_seq()
        with self.lock:
            if seq == self.seq:
                return
            self.seq = seq
            if self.suppress_seq is not None and seq == self.suppress_seq:
                self.suppress_seq = None      # 这是刚被对端写进来的，别再发回去
                return
            text = WinInput.clipboard_get()
            if not text or text == self.text:
                return
            self.text = text
        self.send({"t": "clip", "text": text})
