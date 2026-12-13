# -*- coding: utf-8 -*-
"""
protocol.py
长度前缀 JSON 帧协议 + 连接管理（发送队列线程 / 接收线程 / 自动重连）。
"""
from __future__ import annotations

import json
import queue
import socket
import struct
import threading
import time

MAX_FRAME = 4 * 1024 * 1024


def encode(obj: dict) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except (ConnectionError, OSError, TimeoutError):
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def decode_stream(sock: socket.socket, on_msg):
    """阻塞读取帧，逐条交给 on_msg(dict)。连接断开时返回。"""
    while True:
        head = recv_exact(sock, 4)
        if head is None:
            return
        length = struct.unpack(">I", head)[0]
        if length > MAX_FRAME or length == 0:
            return
        body = recv_exact(sock, length)
        if body is None:
            return
        try:
            obj = json.loads(body.decode("utf-8"))
        except Exception:
            continue
        if on_msg(obj) is False:
            return


class Connection:
    """带发送队列的 TCP 连接，线程安全。"""

    def __init__(self, sock: socket.socket, on_msg, on_close=None, log=None):
        self.sock = sock
        self.on_msg = on_msg
        self.on_close = on_close
        self.log = log or (lambda *_a: None)
        self.q: queue.Queue = queue.Queue()
        self.alive = True
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._rx = threading.Thread(target=self._recv_loop, daemon=True, name="conn-rx")
        self._tx = threading.Thread(target=self._send_loop, daemon=True, name="conn-tx")
        self._closed = threading.Event()

    def start(self) -> None:
        self._rx.start()
        self._tx.start()

    def send(self, obj: dict) -> bool:
        if not self.alive:
            return False
        self.q.put(obj)
        return True

    def _recv_loop(self) -> None:
        try:
            decode_stream(self.sock, self.on_msg)
        finally:
            self.close()

    def _send_loop(self) -> None:
        while self.alive:
            try:
                obj = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.sock.sendall(encode(obj))
            except (OSError, ConnectionError):
                self.close()
                return

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                pass

    def wait(self, timeout: float | None = None) -> None:
        self._closed.wait(timeout)


def connect_with_retry(host: str, port: int, on_msg, on_close=None,
                       log=None, stop=None, interval: float = 2.0) -> Connection:
    """客户端：不断重连直到成功，返回 Connection。"""
    while True:
        if stop is not None and stop.is_set():
            raise RuntimeError("stopped")
        try:
            s = socket.create_connection((host, port), timeout=3)
            c = Connection(s, on_msg, on_close, log)
            c.start()
            log(f"[net] 已连接 {host}:{port}")
            return c
        except OSError as e:
            log(f"[net] 连接 {host}:{port} 失败: {e}，{interval:g}s 后重试")
            if stop is not None:
                stop.wait(interval)
            else:
                time.sleep(interval)
