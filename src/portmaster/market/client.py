"""Market data helpers: errors, ticker normalize, lookback validation."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

# Yahoo-supported intervals we expose.
INTERVALS = frozenset(
    {
        "1m",
        "2m",
        "5m",
        "15m",
        "30m",
        "60m",
        "90m",
        "1h",
        "1d",
        "5d",
        "1wk",
        "1mo",
        "3mo",
    }
)

# Relative periods (hard max 5y — no 10y/max).
PERIODS = frozenset({"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y"})

PERIOD_MAX_DAYS = {
    "1d": 1,
    "5d": 5,
    "1mo": 31,
    "3mo": 93,
    "6mo": 186,
    "1y": 366,
    "2y": 732,
    "5y": 5 * 365 + 2,
}

# Yahoo intraday retention caps (days).
INTRADAY_MAX_DAYS = {
    "1m": 30,
    "2m": 60,
    "5m": 60,
    "15m": 60,
    "30m": 60,
    "90m": 60,
    "60m": 730,
    "1h": 730,
}

MAX_LOOKBACK_DAYS = 5 * 365 + 2  # ~5y

# Friendly display key -> Yahoo download symbol (GBPUSD only).
_FX_ALIASES = {
    "GBPUSD": "GBPUSD=X",
    "GBP/USD": "GBPUSD=X",
    "GBPUSD=X": "GBPUSD=X",
}

_T212_SUFFIXES = ("_US_EQ", "_US")

_FIELDS_OHLCV = ("open", "high", "low", "close", "volume")
_FIELDS_CLOSE = ("close",)

FIELD_KEYS = {
    "ohlcv": _FIELDS_OHLCV,
    "close": _FIELDS_CLOSE,
}

# Compact bar keys for JSON.
BAR_KEY = {
    "open": "o",
    "high": "h",
    "low": "l",
    "close": "c",
    "volume": "v",
}


class MarketError(RuntimeError):
    """Structured market-data failure for CLI JSON error payloads."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        payload = {"error": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
# T212 LSE instruments end in a lowercase "l" before _EQ, e.g. VUAGl_EQ -> VUAG.L
_T212_LSE_RE = re.compile(r"^([A-Za-z0-9.]+?)l_EQ$")
_SYMBOL_RE = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,14}")

# Yahoo minor-unit currencies -> (major currency, divisor)
MINOR_CURRENCIES = {"GBp": ("GBP", 100.0), "GBX": ("GBP", 100.0), "ZAc": ("ZAR", 100.0), "ILA": ("ILS", 100.0)}


def is_isin(raw: str) -> bool:
    return bool(ISIN_RE.fullmatch((raw or "").strip().upper()))


def normalize_ticker(raw: str) -> tuple[str, str]:
    """Return (display_key, yahoo_symbol).

    - GBPUSD aliases -> GBPUSD=X (key GBPUSD)
    - T212 US: NOW_US_EQ / NOW_US -> NOW
    - T212 LSE: VUAGl_EQ -> VUAG.L (case-sensitive lowercase l)
    - Plain Yahoo symbols (AAPL, VUAG.L) pass through.
    The display key echoes the caller's T212 ticker so results map back 1:1.
    """
    text = (raw or "").strip()
    if not text:
        raise MarketError("invalid_ticker", "Ticker is required")
    upper = text.upper()

    fx = _FX_ALIASES.get(upper) or _FX_ALIASES.get(upper.replace(" ", ""))
    if fx:
        return "GBPUSD", fx

    m = _T212_LSE_RE.fullmatch(text)
    if m:
        return text, f"{m.group(1).upper()}.L"

    for suffix in _T212_SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            symbol = upper[: -len(suffix)]
            if _SYMBOL_RE.fullmatch(symbol):
                return text, symbol
            break

    if _SYMBOL_RE.fullmatch(upper) and not upper.endswith("_EQ"):
        return upper, upper
    raise MarketError(
        "invalid_ticker",
        f"Unsupported ticker {raw!r}. Use US/LSE symbols, T212 tickers, held ISINs, or GBPUSD.",
        ticker=raw,
    )


def parse_fields(fields: str) -> tuple[str, tuple[str, ...]]:
    key = (fields or "ohlcv").strip().lower()
    if key not in FIELD_KEYS:
        raise MarketError(
            "invalid_fields",
            f"fields must be one of {sorted(FIELD_KEYS)}, got {fields!r}",
        )
    return key, FIELD_KEYS[key]


def _parse_iso_date(value: str, *, label: str) -> date:
    text = (value or "").strip()
    if not text:
        raise MarketError("invalid_date", f"{label} is empty")
    try:
        if "T" in text:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise MarketError(
            "invalid_date",
            f"{label} must be ISO date (YYYY-MM-DD), got {value!r}",
        ) from exc


def resolve_window(
    *,
    interval: str,
    period: str | None,
    since: str | None,
    until: str | None,
) -> dict[str, Any]:
    """Validate interval/period/since/until and return download kwargs + metadata."""
    iv = (interval or "1d").strip().lower()
    if iv not in INTERVALS:
        raise MarketError(
            "invalid_interval",
            f"interval must be one of {sorted(INTERVALS)}, got {interval!r}",
        )

    has_abs = bool(since or until)
    has_period = period is not None and str(period).strip() != ""

    if has_abs and has_period:
        raise MarketError(
            "invalid_range",
            "Use either --period or --since/--until, not both",
        )

    today = datetime.now(timezone.utc).date()

    if has_abs:
        start_d = _parse_iso_date(since, label="since") if since else today - timedelta(
            days=MAX_LOOKBACK_DAYS
        )
        end_d = _parse_iso_date(until, label="until") if until else today
        if end_d < start_d:
            raise MarketError(
                "invalid_range",
                f"until ({end_d}) is before since ({start_d})",
            )
        span = (end_d - start_d).days
        if span > MAX_LOOKBACK_DAYS:
            raise MarketError(
                "lookback_too_long",
                f"Lookback is {span} days; max is 5y (~{MAX_LOOKBACK_DAYS} days)",
                days=span,
                max_days=MAX_LOOKBACK_DAYS,
            )
        _check_intraday(iv, span)
        # yfinance end is exclusive; bump one day so until is inclusive.
        end_exclusive = end_d + timedelta(days=1)
        return {
            "interval": iv,
            "period": None,
            "since": start_d.isoformat(),
            "until": end_d.isoformat(),
            "download": {
                "interval": iv,
                "start": start_d.isoformat(),
                "end": end_exclusive.isoformat(),
            },
        }

    # Default period when neither absolute nor period given.
    per = (period or "1y").strip().lower()
    if per not in PERIODS:
        raise MarketError(
            "invalid_period",
            f"period must be one of {sorted(PERIODS)}, got {period!r}",
        )
    span = PERIOD_MAX_DAYS[per]
    _check_intraday(iv, span)
    return {
        "interval": iv,
        "period": per,
        "since": None,
        "until": None,
        "download": {"interval": iv, "period": per},
    }


def _check_intraday(interval: str, span_days: int) -> None:
    max_days = INTRADAY_MAX_DAYS.get(interval)
    if max_days is None:
        return
    if span_days > max_days:
        raise MarketError(
            "interval_lookback_exceeded",
            f"interval {interval!r} supports at most {max_days} days of history "
            f"(requested ~{span_days} days)",
            interval=interval,
            max_days=max_days,
            requested_days=span_days,
        )
