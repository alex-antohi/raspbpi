"""In-memory ring buffer of recent log records, served to the dashboard."""

from __future__ import annotations

import logging
import traceback
from collections import deque
from typing import Any


class LogBuffer(logging.Handler):
    def __init__(self, capacity: int = 1000):
        super().__init__(level=logging.DEBUG)
        self.records: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._next_id = 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[0] is not None:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()[-4000:]
        except Exception:  # noqa: BLE001 - never let logging break the app
            message = str(record.msg)
        # Handler.handle() holds self.lock while calling emit()
        self.records.append(
            {
                "id": self._next_id,
                "time": round(record.created, 3),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            }
        )
        self._next_id += 1

    def get(
        self,
        after: int = 0,
        limit: int = 200,
        min_level: int = logging.NOTSET,
        logger_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.lock:  # type: ignore[union-attr]
            snapshot = list(self.records)
        out = [
            r
            for r in snapshot
            if r["id"] > after
            and logging.getLevelName(r["level"]) >= min_level
            and (logger_prefix is None or r["logger"] == logger_prefix or r["logger"].startswith(logger_prefix + "."))
        ]
        return out[-limit:]

    @property
    def last_id(self) -> int:
        return self._next_id - 1


#: The process-wide buffer (installed on the root logger by setup_logging).
LOG_BUFFER = LogBuffer()
