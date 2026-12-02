"""Pull earnings-related text from SEC 8-K Item 2.02 filings."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .client import EdgarError, padded_cik, resolve_company

_DEFAULT_LIMIT = 1
_DEFAULT_MAX_CHARS = 40_000
_DEFAULT_SCAN = 40

_NOTE = (
    "EX-99.1 is the earnings press release; full call Q&A only when EX-99.2 is filed."
)


def _as_text(value: Any) -> str | None:
    """Normalize edgartools text accessors (property or zero-arg method)."""
    if value is None:
        return None
    if callable(value):
        try:
            value = value()
        except Exception:  # noqa: BLE001 — fall through to None
            return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0:
        return "", True
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars].rstrip() + "\n…[truncated]", True


def _text_block(
    *,
    exhibit: str | None,
    text: str | None,
    max_chars: int,
) -> dict[str, Any] | None:
    if not text:
        return None
    clipped, truncated = _truncate(text, max_chars)
    return {
        "exhibit": exhibit,
        "text": clipped,
        "chars": len(text),
        "truncated": truncated,
    }


def _normalize_items(items: Any) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s:
            out.append(s)
    return out


def _has_item_202(items: list[str]) -> bool:
    for item in items:
        compact = item.lower().replace(" ", "")
        if "2.02" in compact:
            return True
    return False


def _is_earnings_8k(eightk: Any) -> bool:
    if getattr(eightk, "has_earnings", False):
        return True
    return _has_item_202(_normalize_items(getattr(eightk, "items", None)))


def _exhibit_label(ex: Any) -> str:
    dtype = str(getattr(ex, "document_type", None) or "").strip()
    if dtype:
        return dtype
    desc = str(getattr(ex, "description", None) or "").strip()
    return desc or "exhibit"


def _looks_like_call_transcript(ex: Any) -> bool:
    dtype = str(getattr(ex, "document_type", None) or "").upper()
    desc = str(getattr(ex, "description", None) or "").lower()
    purpose = str(getattr(ex, "purpose", None) or "").lower()
    blob = f"{desc} {purpose}"
    if "99.2" in dtype.replace(" ", ""):
        return True
    if "transcript" in blob:
        return True
    if "earnings call" in blob or "conference call" in blob:
        return True
    return False


def _extract_press_release(eightk: Any, max_chars: int) -> dict[str, Any] | None:
    if not getattr(eightk, "has_press_release", False):
        return None
    releases = getattr(eightk, "press_releases", None)
    if releases is None:
        return None
    try:
        if len(releases) < 1:
            return None
        pr = releases[0]
    except Exception:  # noqa: BLE001
        return None

    text = _as_text(getattr(pr, "text", None))
    exhibit = str(getattr(pr, "description", None) or "EX-99.1").strip() or "EX-99.1"
    return _text_block(exhibit=exhibit, text=text, max_chars=max_chars)


def _extract_call_transcript(filing: Any, max_chars: int) -> dict[str, Any] | None:
    exhibits = getattr(filing, "exhibits", None)
    if exhibits is None:
        return None
    try:
        items = list(exhibits)
    except Exception:  # noqa: BLE001
        return None

    for ex in items:
        if not _looks_like_call_transcript(ex):
            continue
        text = _as_text(getattr(ex, "text", None))
        if not text:
            text = _as_text(getattr(ex, "download", None))
        block = _text_block(
            exhibit=_exhibit_label(ex),
            text=text,
            max_chars=max_chars,
        )
        if block is not None:
            return block
    return None


def _filing_url(filing: Any) -> str | None:
    for attr in ("url", "homepage_url", "filing_url"):
        value = getattr(filing, attr, None)
        if value:
            return str(value)
    return None


def _accession(filing: Any) -> str | None:
    for attr in ("accession_number", "accession_no", "accession"):
        value = getattr(filing, attr, None)
        if value:
            return str(value)
    return None


def _period_of_report(filing: Any, eightk: Any) -> str | None:
    for obj, attr in (
        (eightk, "period_of_report"),
        (filing, "period_of_report"),
        (eightk, "date_of_report"),
    ):
        value = getattr(obj, attr, None)
        if value is not None and str(value).strip():
            return str(value)
    return None


def _event_from_filing(filing: Any, *, max_chars: int) -> dict[str, Any] | None:
    try:
        eightk = filing.obj()
    except Exception as exc:  # noqa: BLE001
        text = str(exc).lower()
        if "429" in text or "rate" in text:
            raise EdgarError(
                "sec_rate_limited",
                f"SEC rate limit hit while reading 8-K: {exc}",
            ) from exc
        return None

    if not _is_earnings_8k(eightk):
        return None

    press_release = _extract_press_release(eightk, max_chars)
    call_transcript = _extract_call_transcript(filing, max_chars)

    # Prefer filings that actually carry exhibit text we can feed to Grok.
    if press_release is None and call_transcript is None:
        # Still useful as a pointer: Item 2.02 narrative only.
        item_text = None
        try:
            item_text = _as_text(eightk["2.02"]) if hasattr(eightk, "__getitem__") else None
        except Exception:  # noqa: BLE001
            item_text = None
        if item_text:
            press_release = _text_block(
                exhibit="Item 2.02",
                text=item_text,
                max_chars=max_chars,
            )
        else:
            return None

    return {
        "filing_date": str(getattr(filing, "filing_date", None) or ""),
        "period_of_report": _period_of_report(filing, eightk),
        "accession": _accession(filing),
        "items": _normalize_items(getattr(eightk, "items", None)),
        "url": _filing_url(filing),
        "has_press_release": press_release is not None,
        "has_call_transcript": call_transcript is not None,
        "press_release": press_release,
        "call_transcript": call_transcript,
    }


def build_transcript(
    ticker: str,
    *,
    limit: int = _DEFAULT_LIMIT,
    max_chars: int = _DEFAULT_MAX_CHARS,
    scan: int = _DEFAULT_SCAN,
) -> dict[str, Any]:
    """Live SEC EDGAR earnings 8-K text (EX-99.1 press release + optional EX-99.2)."""
    if limit < 1:
        raise EdgarError("invalid_limit", "limit must be >= 1", limit=limit)
    if max_chars < 1:
        raise EdgarError(
            "invalid_max_chars",
            "max_chars must be >= 1",
            max_chars=max_chars,
        )
    if scan < 1:
        raise EdgarError("invalid_scan", "scan must be >= 1", scan=scan)

    company = resolve_company(ticker)
    display_ticker = (ticker or "").strip().upper()

    try:
        filings = company.get_filings(form="8-K")
    except Exception as exc:  # noqa: BLE001
        text = str(exc).lower()
        if "429" in text or "rate" in text:
            raise EdgarError(
                "sec_rate_limited",
                f"SEC rate limit hit while listing 8-Ks for {display_ticker}: {exc}",
                ticker=display_ticker,
            ) from exc
        raise EdgarError(
            "sec_http_error",
            f"SEC request failed while listing 8-Ks for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc

    events: list[dict[str, Any]] = []
    scanned = 0
    try:
        for filing in filings:
            if scanned >= scan:
                break
            scanned += 1
            event = _event_from_filing(filing, max_chars=max_chars)
            if event is None:
                continue
            events.append(event)
            if len(events) >= limit:
                break
    except EdgarError:
        raise
    except Exception as exc:  # noqa: BLE001
        text = str(exc).lower()
        if "429" in text or "rate" in text:
            raise EdgarError(
                "sec_rate_limited",
                f"SEC rate limit hit while scanning 8-Ks for {display_ticker}: {exc}",
                ticker=display_ticker,
            ) from exc
        raise EdgarError(
            "sec_http_error",
            f"SEC request failed while scanning 8-Ks for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc

    if not events:
        raise EdgarError(
            "no_earnings_8k",
            (
                f"No Item 2.02 earnings 8-K with extractable text found for "
                f"{display_ticker} in the last {scanned} 8-K filings"
            ),
            ticker=display_ticker,
            scanned=scanned,
        )

    return {
        "ticker": display_ticker,
        "cik": padded_cik(company),
        "name": getattr(company, "name", None),
        "as_of": datetime.now(timezone.utc).isoformat(),
        "source": "sec_edgar",
        "kind": "earnings_8k",
        "note": _NOTE,
        "scanned_filings": scanned,
        "events": events,
    }
