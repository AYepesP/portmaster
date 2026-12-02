"""Build compact fundamentals KPI snapshots from edgartools Financials."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pandas as pd

from .client import EdgarError, padded_cik, resolve_company
from .concepts import KPI_CONCEPTS

_KPI_KEYS = (
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "eps_diluted",
    "total_assets",
    "total_liabilities",
    "stockholders_equity",
    "operating_cash_flow",
    "capex",
    "free_cash_flow",
    "shares_diluted",
    "gross_margin",
    "operating_margin",
    "net_margin",
)


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _period_columns(df: pd.DataFrame) -> list[str]:
    cols: list[str] = []
    for col in df.columns:
        name = str(col)
        if not name or not name[0].isdigit():
            continue
        cols.append(name)
    return cols


def _parse_period_col(col: str) -> tuple[str | None, str | None]:
    """Parse '2025-09-27 (FY)' → (period_end, fiscal_period)."""
    text = str(col).strip()
    if " (" in text and text.endswith(")"):
        date_part, rest = text.rsplit(" (", 1)
        return date_part.strip(), rest[:-1].strip()
    return text or None, None


def _extract_period_meta(financials: Any, form: str) -> dict[str, Any]:
    xb = getattr(financials, "xb", None)
    period_end = getattr(xb, "period_of_report", None) if xb is not None else None
    fiscal_year = None
    fiscal_period = "FY" if form == "10-K" else None

    reporting = getattr(xb, "reporting_periods", None) if xb is not None else None
    if reporting:
        # Prefer duration matching period_of_report
        preferred_type = "Annual" if form == "10-K" else "Quarterly"
        match = None
        for item in reporting:
            if item.get("type") != "duration":
                continue
            end = item.get("end_date") or item.get("end_obj")
            end_s = str(end) if end is not None else None
            if period_end and end_s and end_s == str(period_end):
                if item.get("period_type") == preferred_type or match is None:
                    match = item
                    if item.get("period_type") == preferred_type:
                        break
        if match is None:
            for item in reporting:
                if item.get("type") == "duration" and item.get("period_type") == preferred_type:
                    match = item
                    break
        if match:
            period_end = match.get("end_date") or match.get("end_obj") or period_end
            fiscal_year = match.get("fiscal_year")
            fiscal_period = match.get("fiscal_period") or fiscal_period

    if fiscal_year is None and period_end:
        # Fallback: calendar year of period end
        try:
            fiscal_year = int(str(period_end)[:4])
        except ValueError:
            fiscal_year = None

    return {
        "period_end": str(period_end) if period_end is not None else None,
        "form": form,
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
    }


def _value_from_statement(
    financials: Any,
    concept_names: tuple[str, ...],
    *,
    statement: str = "income",
) -> tuple[float | None, str | None]:
    """Pull first-period value + raw XBRL tag for a standard concept."""
    getter = {
        "income": "income_statement",
        "balance": "balance_sheet",
        "cashflow": "cash_flow_statement",
    }.get(statement)
    if not getter or not hasattr(financials, getter):
        return None, None
    try:
        stmt = getattr(financials, getter)()
        df = stmt.to_dataframe(view="summary")
    except Exception:  # noqa: BLE001
        return None, None
    if df is None or df.empty:
        return None, None

    periods = _period_columns(df)
    if not periods:
        return None, None
    period = periods[0]
    wanted = {n.lower() for n in concept_names}

    for _, row in df.iterrows():
        std = str(row.get("standard_concept") or "")
        concept = str(row.get("concept") or "")
        local = concept.split(":")[-1].replace("us-gaap_", "").replace("ifrs-full_", "")
        candidates = {std.lower(), local.lower(), concept.lower()}
        # Also match EPS by concept local-name when standard_concept is NaN
        if not any(c and c in wanted for c in candidates):
            continue
        if bool(row.get("abstract")):
            continue
        # Prefer non-dimensional / non-breakdown rows
        if bool(row.get("is_breakdown")) or (
            row.get("dimension") not in (None, False, "", float("nan"))
            and str(row.get("dimension")) not in ("nan", "None", "")
            and bool(row.get("dimension"))
        ):
            # Still allow if value present and no better row — keep scanning
            val = _safe_float(row.get(period))
            if val is None:
                continue
            tag = local or concept or std or None
            return val, tag
        val = _safe_float(row.get(period))
        if val is None:
            continue
        tag = local or concept or std or None
        return val, tag

    # Second pass: match raw concept contains (e.g. EarningsPerShareDiluted)
    for _, row in df.iterrows():
        if bool(row.get("abstract")):
            continue
        concept = str(row.get("concept") or "")
        local = concept.split(":")[-1].replace("us-gaap_", "")
        if not any(name.lower() in local.lower() for name in concept_names):
            continue
        val = _safe_float(row.get(period))
        if val is None:
            continue
        return val, local or concept

    return None, None


# Multi-period cash-flow frame concept → KPI key (single-quarter values).
_CF_FRAME_CONCEPTS: dict[str, tuple[str, ...]] = {
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivities",
    ),
    "capex": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "CapitalExpendituresIncurredButNotYetPaid",
    ),
}


def _empty_kpi_block(meta: dict[str, Any] | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {
        "period_end": None,
        "form": None,
        "fiscal_year": None,
        "fiscal_period": None,
        # annual | quarter | ytd — cash-flow fields only; income/BS are period-native
        "cash_flow_basis": None,
    }
    if meta:
        block.update(meta)
    for key in _KPI_KEYS:
        block[key] = None
    block["tags_used"] = {}
    return block


def _cf_column_for_period(
    columns: list[str], fiscal_period: str | None, fiscal_year: int | None
) -> str | None:
    """Match MultiPeriodStatement columns like 'Q3 2026' to KPI period meta."""
    if not fiscal_period:
        return None
    fp = str(fiscal_period).upper()
    if fp == "FY":
        return None
    # Exact "Q3 2026"
    if fiscal_year is not None:
        exact = f"{fp} {fiscal_year}"
        for col in columns:
            if str(col).strip().upper() == exact.upper():
                return col
    # Fallback: first column with matching quarter label
    for col in columns:
        text = str(col).strip().upper()
        if text.startswith(f"{fp} "):
            return col
    return None


def _value_from_cf_frame(
    df: pd.DataFrame, concepts: tuple[str, ...], column: str
) -> tuple[float | None, str | None]:
    wanted = {c.lower() for c in concepts}
    work = df
    if "concept" not in work.columns:
        work = work.reset_index()
    for _, row in work.iterrows():
        concept = str(row.get("concept") or "")
        local = concept.split(":")[-1].replace("us-gaap_", "")
        if local.lower() not in wanted and concept.lower() not in wanted:
            continue
        if bool(row.get("is_abstract") or row.get("abstract")):
            continue
        val = _safe_float(row.get(column))
        if val is None:
            continue
        return val, local or concept
    return None, None


def _apply_single_quarter_cash_flows(
    company: Any, block: dict[str, Any]
) -> dict[str, Any]:
    """
    Replace YTD cash-flow KPIs from the 10-Q filing with single-quarter values.

    `Company.get_quarterly_financials()` cash-flow getters are year-to-date as filed.
    The multi-period facts cash-flow statement exposes true quarterly amounts.
    """
    fp = block.get("fiscal_period")
    fy = block.get("fiscal_year")
    if not fp or str(fp).upper() == "FY":
        block["cash_flow_basis"] = "ytd"
        return block

    try:
        stmt = company.cash_flow_statement(periods=8, annual=False)
    except Exception:  # noqa: BLE001
        block["cash_flow_basis"] = "ytd"
        return block
    if stmt is None:
        block["cash_flow_basis"] = "ytd"
        return block

    try:
        df = stmt.to_dataframe()
    except Exception:  # noqa: BLE001
        block["cash_flow_basis"] = "ytd"
        return block
    if df is None or df.empty:
        block["cash_flow_basis"] = "ytd"
        return block

    work = df.reset_index() if "concept" not in getattr(df, "columns", []) else df.copy()
    if "concept" not in work.columns:
        work = df.reset_index()

    period_cols = [
        str(c)
        for c in work.columns
        if str(c).startswith("Q") or str(c).startswith("FY ")
    ]
    column = _cf_column_for_period(period_cols, str(fp), fy if isinstance(fy, int) else None)
    if column is None:
        block["cash_flow_basis"] = "ytd"
        return block

    tags = dict(block.get("tags_used") or {})
    ocf, ocf_tag = _value_from_cf_frame(
        work, _CF_FRAME_CONCEPTS["operating_cash_flow"], column
    )
    capex, capex_tag = _value_from_cf_frame(work, _CF_FRAME_CONCEPTS["capex"], column)

    if ocf is None and capex is None:
        block["cash_flow_basis"] = "ytd"
        return block

    if ocf is not None:
        block["operating_cash_flow"] = ocf
        if ocf_tag:
            tags["operating_cash_flow"] = ocf_tag
    if capex is not None:
        # Capex is a cash outflow; store as positive spend (same convention as annual getters)
        block["capex"] = abs(capex)
        if capex_tag:
            tags["capex"] = capex_tag

    if block.get("operating_cash_flow") is not None and block.get("capex") is not None:
        # FCF = OCF - capex (capex stored positive)
        block["free_cash_flow"] = block["operating_cash_flow"] - block["capex"]
        tags["free_cash_flow"] = "derived:operating_cash_flow-capex"
    elif block.get("operating_cash_flow") is not None and block.get("capex") is None:
        block["free_cash_flow"] = None

    block["tags_used"] = tags
    block["cash_flow_basis"] = "quarter"
    return block


def _apply_facts_cash_flows(company: Any, block: dict[str, Any]) -> dict[str, Any]:
    """10-Q cash-flow facts are year-to-date. Keep YTD values in *_ytd fields and
    replace the headline fields with the discrete quarter (YTD minus prior YTD of the
    same fiscal year, from SEC companyfacts)."""
    from .concepts import series_candidates
    from .facts import build_series, fiscal_anchors, value_at, ytd_at

    def _fcf(ocf: Any, capex: Any) -> float | None:
        if ocf is None or capex is None:
            return None
        return ocf - abs(capex)

    block["operating_cash_flow_ytd"] = block.get("operating_cash_flow")
    block["capex_ytd"] = abs(block["capex"]) if block.get("capex") is not None else None
    block["free_cash_flow_ytd"] = block.get("free_cash_flow")
    block["cash_flow_ytd_period_start"] = None
    block["cash_flow_period_start"] = None
    block["cash_flow_basis"] = "ytd"
    pe = block.get("period_end")
    if not pe:
        return block
    try:
        facts = company.get_facts()
    except Exception:  # noqa: BLE001
        return block
    if facts is None:
        return block

    anchors = fiscal_anchors(facts)
    ocf_c = series_candidates("NetCashProvidedByUsedInOperatingActivities")
    cap_c = series_candidates("PaymentsToAcquirePropertyPlantAndEquipment")

    ocf_ytd = ytd_at(facts, ocf_c, pe)
    cap_ytd = ytd_at(facts, cap_c, pe)
    if ocf_ytd:
        block["operating_cash_flow_ytd"] = ocf_ytd["value"]
        block["cash_flow_ytd_period_start"] = ocf_ytd["period_start"]
    if cap_ytd:
        block["capex_ytd"] = abs(cap_ytd["value"])
    block["free_cash_flow_ytd"] = _fcf(block["operating_cash_flow_ytd"], block["capex_ytd"])

    ocf_rows, ocf_used = build_series(facts, ocf_c, period="quarter", anchors=anchors)
    cap_rows, cap_used = build_series(facts, cap_c, period="quarter", anchors=anchors)
    oq = value_at(ocf_rows, pe, "quarter")
    cq = value_at(cap_rows, pe, "quarter")
    if oq is None:
        return block

    tags = dict(block.get("tags_used") or {})
    block["operating_cash_flow"] = oq["value"]
    block["cash_flow_period_start"] = oq["period_start"]
    tags["operating_cash_flow"] = oq["concept"]
    block["capex"] = abs(cq["value"]) if cq else None
    if cq:
        tags["capex"] = cq["concept"]
    block["free_cash_flow"] = _fcf(block["operating_cash_flow"], block["capex"])
    tags["free_cash_flow"] = "derived:operating_cash_flow-capex"
    block["cash_flow_derived_from_ytd"] = bool(oq.get("derived"))
    block["tags_used"] = tags
    block["cash_flow_basis"] = "quarter"
    return block


def _build_kpi_block(financials: Any, form: str) -> dict[str, Any]:
    if financials is None:
        return _empty_kpi_block({"form": form})

    meta = _extract_period_meta(financials, form)
    block = _empty_kpi_block(meta)
    tags: dict[str, str] = {}

    metrics: dict[str, Any] = {}
    try:
        metrics = financials.get_financial_metrics() or {}
    except Exception:  # noqa: BLE001
        metrics = {}

    getter_map = {
        "revenue": "get_revenue",
        "operating_income": "get_operating_income",
        "net_income": "get_net_income",
        "total_assets": "get_total_assets",
        "total_liabilities": "get_total_liabilities",
        "stockholders_equity": "get_stockholders_equity",
        "operating_cash_flow": "get_operating_cash_flow",
        "capex": "get_capital_expenditures",
        "free_cash_flow": "get_free_cash_flow",
        "shares_diluted": "get_shares_outstanding_diluted",
    }

    for key, method_name in getter_map.items():
        val = _safe_float(metrics.get(key))
        if val is None and hasattr(financials, method_name):
            try:
                val = _safe_float(getattr(financials, method_name)())
            except Exception:  # noqa: BLE001
                val = None
        block[key] = val

    # Capex from metrics may be under capital_expenditures
    if block["capex"] is None:
        block["capex"] = _safe_float(metrics.get("capital_expenditures"))
    if block["shares_diluted"] is None:
        block["shares_diluted"] = _safe_float(metrics.get("shares_outstanding_diluted"))

    # Gross profit + EPS (+ any missing) from statement frames
    for key, concepts in KPI_CONCEPTS.items():
        if block.get(key) is not None and key not in ("gross_profit", "eps_diluted"):
            # Still try to capture tag for provenance when possible
            pass
        statement = "cashflow" if key in ("operating_cash_flow", "capex", "free_cash_flow") else (
            "balance" if key in ("total_assets", "total_liabilities", "stockholders_equity") else "income"
        )
        val, tag = _value_from_statement(financials, concepts, statement=statement)
        if block.get(key) is None and val is not None:
            block[key] = val
        if tag and key in (
            "revenue",
            "gross_profit",
            "operating_income",
            "net_income",
            "eps_diluted",
            "total_assets",
            "total_liabilities",
            "stockholders_equity",
            "operating_cash_flow",
            "capex",
            "shares_diluted",
        ):
            tags[key] = tag

    # Margins (derived)
    rev = block.get("revenue")
    if rev and rev != 0:
        if block.get("gross_profit") is not None:
            block["gross_margin"] = block["gross_profit"] / rev
        if block.get("operating_income") is not None:
            block["operating_margin"] = block["operating_income"] / rev
        if block.get("net_income") is not None:
            block["net_margin"] = block["net_income"] / rev

    block["tags_used"] = tags
    # Default basis before optional single-quarter override
    if form == "10-K":
        block["cash_flow_basis"] = "annual"
    else:
        # 10-Q cash-flow getters are YTD until replaced
        block["cash_flow_basis"] = "ytd"
    return block


def build_fundamentals(ticker: str) -> dict[str, Any]:
    """Live KPI snapshot: latest annual (10-K) + latest quarterly (10-Q)."""
    company = resolve_company(ticker)
    display_ticker = ticker.strip().upper()

    try:
        annual_fin = company.get_financials()
    except Exception as exc:  # noqa: BLE001
        raise EdgarError(
            "sec_http_error",
            f"Failed to load annual financials for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc

    try:
        quarterly_fin = company.get_quarterly_financials()
    except Exception as exc:  # noqa: BLE001
        raise EdgarError(
            "sec_http_error",
            f"Failed to load quarterly financials for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc

    if annual_fin is None and quarterly_fin is None:
        raise EdgarError(
            "no_xbrl",
            f"No XBRL financials available for {display_ticker}",
            ticker=display_ticker,
        )

    currency = "USD"
    for fin in (annual_fin, quarterly_fin):
        if fin is None:
            continue
        try:
            sym = fin.get_currency_symbol()
            if sym and sym not in ("$",):
                currency = str(sym)
            elif sym == "$":
                currency = "USD"
        except Exception:  # noqa: BLE001
            pass
        break

    annual = _build_kpi_block(annual_fin, "10-K")
    quarterly = _build_kpi_block(quarterly_fin, "10-Q")
    if quarterly_fin is not None:
        quarterly = _apply_facts_cash_flows(company, quarterly)

    return {
        "ticker": display_ticker,
        "cik": padded_cik(company),
        "name": getattr(company, "name", None),
        "currency": currency,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "source": "sec_edgar",
        "annual": annual,
        "quarterly": quarterly,
    }
