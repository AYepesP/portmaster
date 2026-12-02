"""Thin edgartools wrappers: identity + company resolution."""

from __future__ import annotations

from typing import Any

from edgar import Company, set_identity
from edgar.exceptions import CompanyNotFoundError


class EdgarError(RuntimeError):
    """Structured EDGAR failure for CLI JSON error payloads."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        payload = {"error": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


def configure_identity(identity: str) -> None:
    """Set the SEC fair-access User-Agent / identity string."""
    if not identity or not identity.strip():
        raise EdgarError(
            "missing_identity",
            "EDGAR_IDENTITY is empty. Set it in .env (app name + email).",
        )
    set_identity(identity.strip())


def resolve_company(ticker: str):
    """Resolve a US ticker (or CIK) to an edgartools Company."""
    symbol = (ticker or "").strip()
    if not symbol:
        raise EdgarError("invalid_ticker", "Ticker is required")
    try:
        company = Company(symbol)
    except CompanyNotFoundError as exc:
        raise EdgarError(
            "ticker_not_found",
            f"Company not found for ticker/CIK {symbol!r}",
            ticker=symbol.upper(),
        ) from exc
    except Exception as exc:  # noqa: BLE001 — normalize SEC/http failures
        text = str(exc).lower()
        if "429" in text or "rate" in text:
            raise EdgarError(
                "sec_rate_limited",
                f"SEC rate limit hit while resolving {symbol}: {exc}",
                ticker=symbol.upper(),
            ) from exc
        raise EdgarError(
            "sec_http_error",
            f"SEC request failed while resolving {symbol}: {exc}",
            ticker=symbol.upper(),
        ) from exc

    if company is None:
        raise EdgarError(
            "ticker_not_found",
            f"Company not found for ticker/CIK {symbol!r}",
            ticker=symbol.upper(),
        )
    return company


def padded_cik(company: Any) -> str:
    cik = getattr(company, "cik", None)
    if cik is None:
        return ""
    return str(cik).zfill(10)
