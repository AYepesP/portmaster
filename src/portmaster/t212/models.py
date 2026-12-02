"""Helpers for normalizing Trading 212 API payloads."""

from __future__ import annotations

import json
from typing import Any


def dig(data: dict[str, Any] | None, *keys: str, default: Any = None) -> Any:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key, default)
        if cur is default:
            return default
    return cur


def instrument_fields(instrument: dict[str, Any] | None) -> dict[str, Any]:
    instrument = instrument or {}
    return {
        "ticker": instrument.get("ticker"),
        "isin": instrument.get("isin"),
        "name": instrument.get("name"),
        "currency": instrument.get("currency"),
    }


def dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)
