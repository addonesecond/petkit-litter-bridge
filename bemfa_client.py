"""巴法云 TCP 客户端（标准库实现）。

文档：https://cloud.bemfa.com/docs/src/tcp.html
- 服务器 bemfa.com:8344，指令以 \\r\\n 结尾，65 秒无心跳会掉线。
- 订阅普通主题接收小爱指令；状态上报到 `主题/set`，这样不会回环到自己。
- 主题后三位为 003 时，米家识别为风扇，小爱支持「打开/关闭/调到 N 档」。
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable
from urllib.parse import parse_qs

HOST = "bemfa.com"
PORT = 8344
HEARTBEAT_SECONDS = 30

LOG = logging.getLogger("bemfa")


class BemfaClient:
    def __init__(self, uid: str, topic: str, on_command: Callable[[str], None]):
        self.uid = uid.strip()
        self.topic = topic.strip()
        self.on_command = on_command
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._heartbeat: threading.Thread | None = None
        self._connected = threading.Event()
        self.last_command = ""
        self.last_command_at = 0.0

    @property
    def connected(self) -> bool:
        return self._connected.is_set() and self._sock is not None

    def start(self) -> None:
        self._stop.clear()
        self._reader = threading.Thread(target=self._run, name="bemfa-reader", daemon=True)
        self._reader.start()
        self._heartbeat = threading.Thread(
            target=self._heartbeat_loop, name="bemfa-heartbeat", daemon=True)
        self._heartbeat.start()

    def stop(self) -> None:
        self._stop.set()
        self._connected.clear()
        self._close_socket()

    def _close_socket(self) -> None:
        with self._send_lock:
            if self._sock:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _send(self, text: str) -> bool:
        if not text.endswith("\r\n"):
            text += "\r\n"
        with self._send_lock:
            if not self._sock:
                return False
            try:
                self._sock.sendall(text.encode("utf-8"))
                return True
            except OSError as exc:
                LOG.warning("巴法云发送失败: %s", exc)
                self._connected.clear()
                self._close_socket()
                return False

    def publish_state(self, message: str) -> bool:
        """上报设备状态；/set 后缀保证服务器不回推给订阅者自己。"""
        ok = self._send(
            f"cmd=2&uid={self.uid}&topic={self.topic}/set&msg={message}")
        if ok:
            LOG.debug("状态上报 -> %s", message)
        return ok

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            if not self._connected.is_set():
                continue
            self._send("ping")

    def _run(self) -> None:
        backoff = 2
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((HOST, PORT), timeout=10)
                sock.settimeout(5)
                with self._send_lock:
                    self._sock = sock
                self._buffer = b""
                if not self._send(
                        f"cmd=1&uid={self.uid}&topic={self.topic}"):
                    raise OSError("订阅指令发送失败")
                self._connected.set()
                backoff = 2
                LOG.info("已连接巴法云，订阅主题 %s", self.topic)
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        raise OSError("连接被服务器关闭")
                    self._buffer += chunk
                    while b"\n" in self._buffer:
                        line, self._buffer = self._buffer.split(b"\n", 1)
                        self._handle_line(line.decode("utf-8", "replace").strip())
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    LOG.warning("巴法云连接中断: %s；%s 秒后重连", exc, backoff)
            finally:
                self._connected.clear()
                self._close_socket()
            if not self._stop.wait(backoff):
                backoff = min(backoff * 2, 30)

    def _handle_line(self, line: str) -> None:
        if not line:
            return
        if line.startswith("cmd=") and "res=" in line:
            return  # 服务器对订阅/发布/心跳的确认，忽略
        message = line
        if "msg=" in line:
            # 形如 cmd=2&uid=xxx&topic=xxx&msg=on#2
            parts = parse_qs(line, keep_blank_values=True)
            messages = parts.get("msg")
            if messages:
                message = messages[0]
        message = message.strip()
        if not message:
            return
        LOG.info("收到小爱指令: %s", message)
        self.last_command = message
        self.last_command_at = time.time()
        worker = threading.Thread(
            target=self._safe_callback, args=(message,), daemon=True,
            name="bemfa-command")
        worker.start()

    def _safe_callback(self, message: str) -> None:
        try:
            self.on_command(message)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("处理指令 %s 失败: %s", message, exc)
