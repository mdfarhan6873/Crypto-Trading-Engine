"""Structured JSON logging and sanitized diagnostic ring buffer."""

from __future__ import annotations

import json
import logging
import sys
from collections import deque
from datetime import datetime, timezone
from typing import Any


class JsonFormatter(logging.Formatter):
    """Emit structured single-line JSON logs."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if hasattr(record, "extra_data") and isinstance(record.extra_data, dict):
            payload.update(record.extra_data)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)


class AuditRingBuffer:
    """Thread-safe bounded ring buffer storing sanitized REST/WS audit records for UI JSON inspection."""

    def __init__(self, maxlen: int = 50) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def append(self, entry: dict[str, Any]) -> None:
        sanitized = dict(entry)
        sanitized.setdefault("ts", datetime.now(timezone.utc).isoformat())
        headers = sanitized.get("headers")
        if isinstance(headers, dict):
            sanitized["headers"] = {
                k: ("***MASKED***" if k.lower() in {"api-key", "signature", "authorization"} else v)
                for k, v in headers.items()
            }
        self._items.appendleft(sanitized)

    def list_items(self) -> list[dict[str, Any]]:
        return list(self._items)
