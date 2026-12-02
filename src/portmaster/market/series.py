"""Fetch OHLCV (and GBPUSD) time series via yfinance."""

from __future__ import annotations

import math
import warnings
from typing import Any

import pandas as pd
import yfinance as yf

from .client import (
    BAR_KEY,
    MINOR_CURRENCIES,
    MarketError,
    is_isin,
    normalize_ticker,
    parse_fields,
    resolve_window,
)


def fetch_price_series(
    tickers: list[str],
    *,
    interval: str = "1d",
    period: str | None = None,
    since: str | None = None,
    until: str | None = None,
    fields: str = "ohlcv",
    adjusted: bool = True,
) -> dict[str, Any]:
    """Download price bars for one or more symbols.

    Partial ticker failures go in ``errors``; successful series still return.
    Raises ``MarketError`` only for request-level validation / total failure.
    """
    if not tickers:
        raise MarketError("invalid_ticker", "At least one ticker is required")

    field_mode, field_names = parse_fields(fields)
    del field_mode  # used only for validation / future metadata
    window = resolve_window(
        interval=interval, period=period, since=since, until=until
    )

    # Preserve order; de-dupe by display key. Bad tickers become per-ticker errors.
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    series: dict[str, Any] = {}
    errors: dict[str, Any] = {}
    requested: list[str] = []
    for raw in tickers:
        key = (raw or "").strip()
        try:
            if is_isin(key):
                t212 = _ticker_for_isin(key.upper())
                _, yahoo = normalize_ticker(t212)
                display = key.upper()
            else:
                display, yahoo = normalize_ticker(key)
        except MarketError as exc:
            if key not in errors:
                errors[key] = {"error": exc.code, "message": exc.message}
                requested.append(key)
            continue
        if display in seen:
            continue
        seen.add(display)
        requested.append(display)
        pairs.append((display, yahoo))

    if not pairs:
        first = next(iter(errors.values()))
        raise MarketError(first["error"], first["message"], errors=errors)

    yahoo_symbols = [y for _, y in pairs]

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            df = yf.download(
                tickers=yahoo_symbols,
                group_by="ticker",
                auto_adjust=adjusted,
                progress=False,
                threads=True,
                rounding=True,
                **window["download"],
            )
    except MarketError:
        raise
    except Exception as exc:  # noqa: BLE001 — normalize provider failures
        raise MarketError(
            "download_failed",
            f"Yahoo download failed: {exc}",
            tickers=[d for d, _ in pairs],
        ) from exc

    if df is None or getattr(df, "empty", True):
        for display, _yahoo in pairs:
            errors[display] = {
                "error": "no_data",
                "message": f"No price data returned for {display}",
            }
    else:
        for display, yahoo in pairs:
            sub = _extract_ticker_frame(df, yahoo=yahoo, display=display, n=len(pairs))
            if sub is None or sub.empty:
                errors[display] = {
                    "error": "no_data",
                    "message": f"No price data returned for {display}",
                }
                continue
            bars = _frame_to_bars(sub, field_names)
            if not bars:
                errors[display] = {
                    "error": "no_data",
                    "message": f"No price data returned for {display} ({yahoo})",
                }
            else:
                source_ccy = _yahoo_currency(yahoo)
                currency, divisor = MINOR_CURRENCIES.get(source_ccy or "", (source_ccy, 1.0))
                if divisor != 1.0:
                    for bar in bars:
                        for k in ("o", "h", "l", "c"):
                            if bar.get(k) is not None:
                                bar[k] = round(bar[k] / divisor, 6)
                series[display] = {
                    "symbol": yahoo,
                    "currency": currency,
                    "source_currency": source_ccy,
                    "converted_from_minor_unit": divisor != 1.0,
                    "count": len(bars),
                    "bars": bars,
                }

    if not series:
        first = next(iter(errors.values())) if errors else {
            "error": "no_data",
            "message": "No price data returned",
        }
        raise MarketError(
            first.get("error", "no_data"),
            first.get("message", "No price data returned"),
            tickers=[d for d, _ in pairs],
            errors=errors,
        )

    return {
        "provider": "yahoo",
        "interval": window["interval"],
        "period": window["period"],
        "since": window["since"],
        "until": window["until"],
        "adjusted": adjusted,
        "fields": list(field_names),
        "tickers": requested,
        "series": series,
        "errors": errors,
    }


def _yahoo_currency(symbol: str) -> str | None:
    """Quote currency as Yahoo reports it (e.g. USD, GBP, GBp for pence)."""
    try:
        info = yf.Ticker(symbol).fast_info
        cur = info.get("currency") if hasattr(info, "get") else getattr(info, "currency", None)
        return str(cur) if cur else None
    except Exception:  # noqa: BLE001
        return None


def _ticker_for_isin(isin: str) -> str:
    """Map an ISIN to its T212 ticker via the local snapshot DB (read-only)."""
    from ..config import load_config
    from ..db import ro_connection

    try:
        with ro_connection(load_config().db_path) as conn:
            row = conn.execute(
                "SELECT ticker FROM positions WHERE isin = ? "
                "UNION ALL SELECT ticker FROM orders WHERE isin = ? LIMIT 1",
                (isin, isin),
            ).fetchone()
    except FileNotFoundError as exc:
        raise MarketError("isin_not_found", f"No snapshot DB to resolve ISIN {isin}") from exc
    if not row or not row[0]:
        raise MarketError(
            "isin_not_found", f"ISIN {isin} not in positions/orders; pass a ticker instead"
        )
    return str(row[0])


def _extract_ticker_frame(
    df: pd.DataFrame,
    *,
    yahoo: str,
    display: str,
    n: int,
) -> pd.DataFrame | None:
    """Pull one ticker's OHLCV columns from a download result."""
    if isinstance(df.columns, pd.MultiIndex):
        level0 = df.columns.get_level_values(0)
        for key in (yahoo, display):
            if key in level0:
                return df[key]
        return None

    # Flat columns: single-ticker download.
    if n == 1:
        return df
    return None


def _frame_to_bars(
    frame: pd.DataFrame, field_names: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Convert an OHLCV DataFrame slice into JSON-safe bar dicts."""
    if frame is None or frame.empty:
        return []

    colmap = {str(c).lower(): c for c in frame.columns}
    needed: list[tuple[str, Any]] = []
    for name in field_names:
        col = colmap.get(name)
        if col is None and name == "close":
            col = colmap.get("adj close")
        if col is None and name != "volume":
            return []
        needed.append((name, col))

    bars: list[dict[str, Any]] = []
    for idx, row in frame.iterrows():
        ohlc_vals = [
            row[col]
            for name, col in needed
            if name != "volume" and col is not None
        ]
        if ohlc_vals and all(_is_na(v) for v in ohlc_vals):
            continue

        bar: dict[str, Any] = {"t": _format_ts(idx)}
        for name, col in needed:
            key = BAR_KEY[name]
            if col is None:
                bar[key] = None
                continue
            val = row[col]
            if _is_na(val):
                bar[key] = None
            elif name == "volume":
                try:
                    bar[key] = int(val)
                except (TypeError, ValueError):
                    bar[key] = None
            else:
                bar[key] = float(val)
        bars.append(bar)
    return bars


def _format_ts(ts: Any) -> str:
    if hasattr(ts, "to_pydatetime"):
        ts = ts.to_pydatetime()
    if hasattr(ts, "hour") and hasattr(ts, "date"):
        if ts.hour == 0 and ts.minute == 0 and getattr(ts, "second", 0) == 0:
            return ts.date().isoformat()
        return ts.isoformat()
    if hasattr(ts, "isoformat"):
        return ts.isoformat()
    return str(ts)


def _is_na(val: Any) -> bool:
    if val is None:
        return True
    try:
        if pd.isna(val):
            return True
    except (TypeError, ValueError):
        pass
    try:
        return isinstance(val, float) and math.isnan(val)
    except (TypeError, ValueError):
        return False
