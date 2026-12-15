"""内存日志环形缓冲，供 WebUI 面板 /panel/logs 查看。"""
from __future__ import annotations

import logging
import threading
from collections import deque


class RingLogHandler(logging.Handler):
    def __init__(self, maxlen: int = 300, prefix: str = "[QQGroupGuard]"):
        super().__init__(level=logging.DEBUG)
        self._buffer: deque[str] = deque(maxlen=max(10, int(maxlen)))
        self._prefix = prefix
        self._lock = threading.Lock()
        self.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if self._prefix and self._prefix not in message:
                return
            line = self.format(record)
        except Exception:
            return
        with self._lock:
            self._buffer.append(line)

    def get_logs(self, limit: int = 200) -> list[str]:
        count = max(1, min(500, int(limit or 200)))
        with self._lock:
            return list(self._buffer)[-count:]

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


def attach_ring_handler(loggers, handler: RingLogHandler) -> None:
    seen: set[int] = set()
    for lg in loggers:
        if lg is None or id(lg) in seen:
            continue
        seen.add(id(lg))
        try:
            lg.addHandler(handler)
        except Exception:
            pass


def detach_ring_handler(loggers, handler: RingLogHandler) -> None:
    seen: set[int] = set()
    for lg in loggers:
        if lg is None or id(lg) in seen:
            continue
        seen.add(id(lg))
        try:
            lg.removeHandler(handler)
        except Exception:
            pass
