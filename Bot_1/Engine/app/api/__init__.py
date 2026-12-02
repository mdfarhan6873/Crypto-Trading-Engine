"""FastAPI router package and JSON-safe Decimal serialization helpers."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from app.utils.decimal_math import decimal_str


def json_safe(obj: Any) -> Any:
    """Recursively serialize Pydantic models, Decimals, Enums, and datetimes cleanly to JSON."""
    if isinstance(obj, Decimal):
        return decimal_str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "model_dump"):
        return json_safe(obj.model_dump())
    if isinstance(obj, list):
        return [json_safe(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    return obj
