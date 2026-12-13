# -*- coding: utf-8 -*-
"""
protocol.py
长度前缀 JSON 帧协议 + 连接管理（合并发送 / 批量接收 / 自动重连）。

两条针对「鼠标刷新率」的优化：
  1. 发送侧：相邻的 rel 帧在队列里合并成一条，一批只做一次 sendall
  2. 接收侧：socket 缓冲区里已经到达的 rel 帧合并后只调一次 SendInput
两者都不增加额外等待：只在「数据已经就绪」时才合并。
"""
from __future__ import annotations

import json
import select
import socket
import struct
import threading
import time
from collections import deque

MAX_FRAME = 4 * 1024 * 1024
RECV_CHUNK = 64 * 1024


def encode(obj: dict) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body


# ---------------- 接收 ----------------
class FrameReader:
    """带内部缓冲的帧读取器：read() 阻塞，poll() 只取已到达的数据。"""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()
        self.eof = False

    def _recv_more(self) -> bool:
        if self.eof:
            return False
        try:
            chunk = self.sock.recv(RECV_CHUNK)
        except (ConnectionError, OSError, TimeoutError):
            self.eof = True
            return False
        if not chunk:
            self.eof = True
            return False
        self.buf.extend(chunk)
        return True

    def _pop(self):
        """缓冲里已有完整帧就解析并返回，否则 None。"""
        if len(self.buf) < 4:
            return None
        length = struct.unpack(">I", self.buf[:4])[0]
        if length == 0 or length > MAX_FRAME:
            self.eof = True
            return None
        if len(self.buf) < 4 + length:
            return None
        body = bytes(self.buf[4:4 + length])
        del self.buf[:4 + length]
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    def read(self):
        while True:
            obj = self._pop()
            if obj is not None:
                return obj
            if self.eof or not self._recv_more():
                return None

    def poll(self):
        """不阻塞：只有在数据已到达时才返回帧。"""
        obj = self._pop()
        if obj is not None:
            return obj
        if self.eof:
            return None
        try:
            if not select.select([self.sock], [], [], 0)[0]:
                return None
        except (OSError, ValueError):
            return None
        if not self._recv_more():
            return None
        return self._pop()


def decode_stream(sock: socket.socket, on_msg, coalesce_rel: bool = False):
    """阻塞读取帧，逐条交给 on_msg(dict)；返回 False 或断开时结束。

    coalesce_rel=True 时，把「已经在 socket 缓冲区里」的后续 rel 帧合并成一条，
    让对端一次 SendInput 完成，减少注入次数与线程切换。
    """
    fr = FrameReader(sock)
    while True:
        obj = fr.read()
        if obj is None:
            return
        if coalesce_rel and obj.get("t") == "rel" and "ts" not in obj:
            deferred = []
            while True:
                nxt = fr.poll()
                if nxt is None:
                    break
                if nxt.get("t") == "rel" and "ts" not in nxt:
                    obj["dx"] = int(obj.get("dx", 0)) + int(nxt.get("dx", 0))
                    obj["dy"] = int(obj.get("dy", 0)) + int(nxt.get("dy", 0))
                else:
                    deferred.append(nxt)
            if on_msg(obj) is False:
                return
            for d in deferred:
                if on_msg(d) is False:
                    return
            continue
        if on_msg(obj) is False:
            return


# ---------------- 发送 ----------------
class _Outbox:
    """待发队列：取一批时把相邻的 rel 帧合并成一条。"""

    def __init__(self):
        self._cv = threading.Condition()
        self._items = deque()
        self._closed = False

    def put(self, obj: dict) -> None:
        with self._cv:
            if self._closed:
                return
            self._items.append(obj)
            self._cv.notify()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def take(self):
        """返回一批待发对象；连接关闭且已清空时返回 None。"""
        with self._cv:
            while not self._items and not self._closed:
                self._cv.wait(0.2)
            if not self._items:
                return None
            batch = [self._items.popleft()]
            while self._items:
                nxt = self._items.popleft()
                # 带时间戳的帧不能合并：副机要靠「帧与帧的时间差」还原匀速播放，
                # 合并成一条就丢了节奏信息。
                if (nxt.get("t") == "rel" and batch[-1].get("t") == "rel"
                        and "ts" not in nxt and "ts" not in batch[-1]):
                    batch[-1]["dx"] = int(batch[-1].get("dx", 0)) + int(nxt.get("dx", 0))
                    batch[-1]["dy"] = int(batch[-1].get("dy", 0)) + int(nxt.get("dy", 0))
                else:
                    batch.append(nxt)
            return batch


class Connection:
    """带合并发送队列的 TCP 连接，线程安全。"""

    def __init__(self, sock: socket.socket, on_msg, on_close=None, log=None):
        self.sock = sock
        self.on_msg = on_msg
        self.on_close = on_close
        self.log = log or (lambda *_a: None)
        self.out = _Outbox()
        self.alive = True
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # 必须回到阻塞模式：create_connection 会留下 3s 超时，
            # 一旦对端静默 3s 就会被当成断开。
            self.sock.settimeout(None)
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
        self.out.put(obj)
        return True

    def _recv_loop(self) -> None:
        from .win32input import boost_thread_priority
        boost_thread_priority()
        try:
            decode_stream(self.sock, self.on_msg, coalesce_rel=True)
        finally:
            self.close()

    def _send_loop(self) -> None:
        from .win32input import boost_thread_priority
        boost_thread_priority()
        while self.alive:
            batch = self.out.take()
            if batch is None:
                return
            try:
                self.sock.sendall(b"".join(encode(o) for o in batch))
            except (OSError, ConnectionError):
                self.close()
                return

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self.alive = False
        self.out.close()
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
            s.settimeout(None)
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
