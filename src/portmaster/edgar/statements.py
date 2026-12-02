"""Full standardized statements + single-metric time series."""

from __future__ import annotations

import re
from typing import Any, Literal

import pandas as pd

from .client import EdgarError, padded_cik, resolve_company
from .concepts import normalize_metric_name

StatementKind = Literal["income", "balance", "cashflow"]

_STMT_METHODS = {
    "income": "income_statement",
    "balance": "balance_sheet",
    "cashflow": "cash_flow_statement",
}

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
    meta = {
        "label",
        "depth",
        "level",
        "is_abstract",
        "abstract",
        "is_total",
        "section",
        "confidence",
        "concept",
        "standard_concept",
        "dimension",
        "is_breakdown",
        "dimension_axis",
        "dimension_member",
        "dimension_member_label",
        "dimension_label",
        "balance",
        "weight",
        "preferred_sign",
        "parent_concept",
        "parent_abstract_concept",
    }
    cols: list[str] = []
    for col in df.columns:
        name = str(col)
        if name in meta or name.startswith("Unnamed"):
            continue
        # FY 2025 / Q3 2026 / 2025-09-27 (FY)
        if (
            name.startswith("FY ")
            or re.match(r"^Q[1-4] ", name)
            or (name and name[0].isdigit())
        ):
            cols.append(name)
    return cols


def _cash_flow_basis_from_fp(fp: str | None, *, annual: bool) -> str:
    text = str(fp or "").upper()
    if annual or text == "FY":
        return "annual"
    if "YTD" in text:
        return "ytd"
    if re.fullmatch(r"Q[1-4]", text):
        return "quarter"
    return "ytd" if not annual else "annual"


def _parse_period_header(col: str, *, annual: bool) -> dict[str, Any]:
    text = str(col).strip()
    # FY 2025 / Q3 2026
    m = re.fullmatch(r"(FY|Q[1-4])\s+(\d{4})", text)
    if m:
        fp, year = m.group(1), int(m.group(2))
        return {
            "period_end": None,
            "fiscal_year": year,
            "fiscal_period": fp,
            "form": "10-K" if fp == "FY" else "10-Q",
            "cash_flow_basis": _cash_flow_basis_from_fp(fp, annual=annual),
            "column": text,
        }
    # 2025-09-27 (FY) / 2026-06-27 (YTD) / 2026-06-27 (Q3)
    if " (" in text and text.endswith(")"):
        date_part, rest = text.rsplit(" (", 1)
        fp = rest[:-1].strip()
        year = None
        try:
            year = int(date_part[:4])
        except ValueError:
            year = None
        return {
            "period_end": date_part.strip(),
            "fiscal_year": year,
            "fiscal_period": fp,
            "form": "10-K" if fp == "FY" or annual else "10-Q",
            "cash_flow_basis": _cash_flow_basis_from_fp(fp, annual=annual),
            "column": text,
        }
    return {
        "period_end": None,
        "fiscal_year": None,
        "fiscal_period": text,
        "form": "10-K" if annual else "10-Q",
        "cash_flow_basis": _cash_flow_basis_from_fp(text, annual=annual),
        "column": text,
    }


def _fetch_statement_frame(company: Any, kind: StatementKind, *, annual: bool, limit: int):
    method_name = _STMT_METHODS[kind]
    # Prefer company-level multi-period facts API
    if hasattr(company, method_name):
        method = getattr(company, method_name)
        try:
            result = method(periods=limit, annual=annual)
            if result is not None:
                return result
        except TypeError:
            try:
                result = method(periods=limit, period="annual" if annual else "quarterly")
                if result is not None:
                    return result
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    # Fallback: latest filing financials only (10-Q cash flow is YTD as filed)
    fin = company.get_financials() if annual else company.get_quarterly_financials()
    if fin is None:
        return None
    return getattr(fin, method_name)()


def _statement_to_periods(
    stmt: Any, *, annual: bool, limit: int, kind: StatementKind | None = None
) -> list[dict[str, Any]]:
    if stmt is None:
        return []
    if hasattr(stmt, "to_dataframe"):
        try:
            df = stmt.to_dataframe()
        except TypeError:
            df = stmt.to_dataframe(view="summary")
    elif isinstance(stmt, pd.DataFrame):
        df = stmt
    else:
        return []

    if df is None or df.empty:
        return []

    work = df.copy()
    if work.index.name == "concept" or (
        work.index.dtype == object and "label" in work.columns and "concept" not in work.columns
    ):
        work = work.reset_index()

    period_cols = _period_columns(work)[:limit]
    periods: list[dict[str, Any]] = []

    for col in period_cols:
        meta = _parse_period_header(col, annual=annual)
        lines: list[dict[str, Any]] = []
        for _, row in work.iterrows():
            is_abstract = bool(row.get("is_abstract") or row.get("abstract"))
            concept = row.get("concept") or row.get("standard_concept")
            if concept is not None and pd.isna(concept):
                concept = None
            label = row.get("label")
            if label is not None and pd.isna(label):
                label = None
            value = _safe_float(row.get(col))
            if value is None and is_abstract:
                # keep abstract headers for structure
                pass
            elif value is None and not is_abstract:
                continue

            level = row.get("depth", row.get("level", 0))
            try:
                level_i = int(level) if level is not None and not pd.isna(level) else 0
            except (TypeError, ValueError):
                level_i = 0

            std = row.get("standard_concept")
            if std is not None and pd.isna(std):
                std = None

            xbrl_tag = str(concept) if concept is not None else None
            if xbrl_tag and xbrl_tag.startswith("us-gaap_"):
                xbrl_tag = xbrl_tag[len("us-gaap_") :]

            display_concept = str(std) if std else (xbrl_tag or str(label or ""))
            line: dict[str, Any] = {
                "concept": display_concept,
                "label": str(label) if label is not None else display_concept,
                "value": value,
                "unit": "USD",
                "level": level_i,
                "abstract": is_abstract,
                "xbrl_tag": xbrl_tag,
            }
            if kind == "cashflow" and value is not None and not is_abstract:
                line["cash_flow_basis"] = meta["cash_flow_basis"]
            lines.append(line)

        period: dict[str, Any] = {
            "period_end": meta["period_end"],
            "fiscal_year": meta["fiscal_year"],
            "fiscal_period": meta["fiscal_period"],
            "form": meta["form"],
            "lines": lines,
        }
        if kind == "cashflow":
            period["cash_flow_basis"] = meta["cash_flow_basis"]
        periods.append(period)
    return periods


def _local_tag(tag: str | None) -> str | None:
    if not tag:
        return None
    text = str(tag)
    if text.startswith("us-gaap_"):
        text = text[len("us-gaap_") :]
    return text.split(":")[-1] or None


def _rebase_cashflow_periods_to_quarters(
    company: Any, periods: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Replace YTD cash-flow line values with discrete quarters (same math as pm metric).

    Uses SEC companyfacts durations: Q2 = 6M YTD - Q1, Q3 = 9M - 6M, etc.
    Lines that cannot be converted keep their filed value and stay labeled ytd.
    """
    from .concepts import series_candidates
    from .facts import build_series, fiscal_anchors, value_at, ytd_at

    if not periods:
        return periods
    try:
        facts = company.get_facts()
    except Exception:  # noqa: BLE001
        return periods
    if facts is None:
        return periods

    anchors = fiscal_anchors(facts)
    ocf_rows, _ = build_series(
        facts,
        series_candidates("NetCashProvidedByUsedInOperatingActivities"),
        period="quarter",
        anchors=anchors,
    )
    # (fiscal_year, Qn) → period_end from OCF quarter series
    pe_by_fq: dict[tuple[int, str], str] = {}
    for row in ocf_rows:
        fy = row.get("fiscal_year")
        fp = str(row.get("fiscal_period") or "").upper()
        if fy is None or not re.fullmatch(r"Q[1-4]", fp):
            continue
        pe_by_fq[(int(fy), fp)] = row["period_end"]

    series_cache: dict[str, list[dict[str, Any]]] = {}

    def quarter_rows_for(tag: str) -> list[dict[str, Any]]:
        key = tag.lower()
        if key not in series_cache:
            series_cache[key], _ = build_series(
                facts, series_candidates(tag), period="quarter", anchors=anchors
            )
        return series_cache[key]

    out: list[dict[str, Any]] = []
    for period in periods:
        p = dict(period)
        lines = [dict(line) for line in (p.get("lines") or [])]
        basis = str(p.get("cash_flow_basis") or "")
        fp = str(p.get("fiscal_period") or "").upper()
        fy = p.get("fiscal_year")
        pe = p.get("period_end")

        # Resolve period_end for multi-period columns like "Q3 2026"
        if not pe and isinstance(fy, int):
            fq = fp.split()[0] if fp else ""
            if re.fullmatch(r"Q[1-4]", fq):
                pe = pe_by_fq.get((fy, fq))
                if pe:
                    p["period_end"] = pe
                    p["fiscal_period"] = fq

        # Multi-period API already exposes discrete quarters under Q1..Q4 columns.
        # Keep those values; only YTD-labeled columns need companyfacts differencing.
        if basis == "quarter":
            for line in lines:
                if line.get("abstract") or line.get("value") is None:
                    continue
                line["cash_flow_basis"] = "quarter"
            p["lines"] = lines
            p["cash_flow_basis"] = "quarter"
            out.append(p)
            continue

        if not pe:
            # Cannot convert without an end date — leave labeled as filed (usually ytd)
            p["cash_flow_basis"] = basis or "ytd"
            for line in lines:
                if line.get("abstract") or line.get("value") is None:
                    continue
                line.setdefault("cash_flow_basis", p["cash_flow_basis"])
            p["lines"] = lines
            out.append(p)
            continue

        converted = 0
        still_ytd = 0
        for line in lines:
            if line.get("abstract") or line.get("value") is None:
                continue
            tag = _local_tag(line.get("xbrl_tag") or line.get("concept"))
            if not tag:
                line["cash_flow_basis"] = "ytd"
                still_ytd += 1
                continue
            q = value_at(quarter_rows_for(tag), pe, "quarter")
            if q is None:
                line["cash_flow_basis"] = "ytd"
                still_ytd += 1
                continue
            ytd = ytd_at(facts, series_candidates(tag), pe)
            if ytd is not None:
                line["value_ytd"] = ytd["value"]
            line["value"] = q["value"]
            line["derived"] = q.get("derived")
            line["cash_flow_basis"] = "quarter"
            line["period_start"] = q.get("period_start")
            converted += 1

        # Normalize fiscal_period label away from "YTD" once we have quarters
        if converted and "YTD" in str(p.get("fiscal_period") or "").upper():
            # Prefer label from OCF quarter row at this period_end
            for row in ocf_rows:
                if row.get("period_end") == pe:
                    p["fiscal_year"] = row.get("fiscal_year")
                    p["fiscal_period"] = row.get("fiscal_period")
                    break
            else:
                p["fiscal_period"] = str(p.get("fiscal_period") or "").replace(" YTD", "").replace(
                    "YTD", ""
                ).strip() or p.get("fiscal_period")

        if converted and still_ytd == 0:
            p["cash_flow_basis"] = "quarter"
        elif converted:
            p["cash_flow_basis"] = "quarter"  # headline is quarter; some lines remain ytd
        else:
            p["cash_flow_basis"] = "ytd"
        p["lines"] = lines
        out.append(p)
    return out


def _build_cashflow_periods(
    company: Any, *, annual: bool, limit: int
) -> list[dict[str, Any]]:
    """Cash flow periods with single-quarter values for 10-Q (not filed YTD)."""
    fetch_limit = max(limit, 8) if not annual else limit
    stmt = _fetch_statement_frame(
        company, "cashflow", annual=annual, limit=fetch_limit
    )
    periods = _statement_to_periods(
        stmt, annual=annual, limit=fetch_limit, kind="cashflow"
    )
    if annual:
        for p in periods:
            p["cash_flow_basis"] = "annual"
            for line in p.get("lines") or []:
                if line.get("value") is not None and not line.get("abstract"):
                    line["cash_flow_basis"] = "annual"
        return periods[:limit]

    return _rebase_cashflow_periods_to_quarters(company, periods)[:limit]


def _filter_periods(
    periods: list[dict[str, Any]],
    *,
    fy: int | None,
    fq: str | None,
) -> list[dict[str, Any]]:
    if fy is None and fq is None:
        return periods
    fq_norm = fq.upper().lstrip("0") if fq else None
    if fq_norm and not fq_norm.startswith("Q") and fq_norm != "FY":
        fq_norm = f"Q{fq_norm}"
    out: list[dict[str, Any]] = []
    for p in periods:
        if fy is not None and p.get("fiscal_year") != fy:
            continue
        if fq_norm is not None and str(p.get("fiscal_period") or "").upper() != fq_norm:
            continue
        out.append(p)
    return out


def build_statement(
    ticker: str,
    kind: StatementKind,
    *,
    form: str = "10-K",
    limit: int = 4,
    fy: int | None = None,
    fq: str | None = None,
) -> dict[str, Any]:
    """Return standardized income / balance / cashflow JSON for a ticker."""
    if kind not in _STMT_METHODS:
        raise EdgarError("invalid_statement", f"Unknown statement kind {kind!r}")
    form_u = (form or "10-K").upper()
    if form_u not in {"10-K", "10-Q", "ALL"}:
        raise EdgarError(
            "invalid_form",
            "form must be one of: 10-K, 10-Q, all",
            form=form,
        )
    if limit < 1:
        raise EdgarError("invalid_limit", "limit must be >= 1", limit=limit)

    company = resolve_company(ticker)
    display_ticker = ticker.strip().upper()

    try:
        if kind == "cashflow":
            if form_u == "ALL":
                periods = _build_cashflow_periods(
                    company, annual=True, limit=limit
                ) + _build_cashflow_periods(company, annual=False, limit=limit)
            else:
                periods = _build_cashflow_periods(
                    company, annual=(form_u == "10-K"), limit=limit
                )
        elif form_u == "ALL":
            annual_periods = _statement_to_periods(
                _fetch_statement_frame(company, kind, annual=True, limit=limit),
                annual=True,
                limit=limit,
                kind=kind,
            )
            quarterly_periods = _statement_to_periods(
                _fetch_statement_frame(company, kind, annual=False, limit=limit),
                annual=False,
                limit=limit,
                kind=kind,
            )
            periods = annual_periods + quarterly_periods
        else:
            annual = form_u == "10-K"
            periods = _statement_to_periods(
                _fetch_statement_frame(company, kind, annual=annual, limit=limit),
                annual=annual,
                limit=limit,
                kind=kind,
            )
    except EdgarError:
        raise
    except Exception as exc:  # noqa: BLE001
        text = str(exc).lower()
        code = "sec_rate_limited" if "429" in text or "rate" in text else "sec_http_error"
        raise EdgarError(
            code,
            f"Failed to load {kind} statement for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc

    periods = _filter_periods(periods, fy=fy, fq=fq)
    if not periods:
        raise EdgarError(
            "no_xbrl",
            f"No {kind} statement periods found for {display_ticker}",
            ticker=display_ticker,
            form=form_u,
        )

    return {
        "ticker": display_ticker,
        "cik": padded_cik(company),
        "name": getattr(company, "name", None),
        "statement": kind,
        "form": form_u,
        "periods": periods,
        "source": "sec_edgar",
    }


def build_metric_series(
    ticker: str,
    concept: str,
    *,
    limit: int = 20,
    fy: int | None = None,
    fq: str | None = None,
    period: str = "quarter",
) -> dict[str, Any]:
    """Time series for one XBRL concept: one point per distinct period.

    period: quarter (discrete ~3-month, derived from YTD differences where the
    filing only reports YTD), annual (~12-month), ytd (raw cumulative facts), all
    (quarter + annual). Fiscal labels come from the period dates, not the filing.
    """
    from .concepts import series_candidates
    from .facts import build_series, fiscal_anchors

    company = resolve_company(ticker)
    display_ticker = ticker.strip().upper()
    resolved = normalize_metric_name(concept)

    per = (period or "quarter").strip().lower()
    fq_norm = None
    if fq:
        fq_norm = fq.strip().upper().lstrip("0")
        if not fq_norm.startswith("Q") and fq_norm != "FY":
            fq_norm = f"Q{fq_norm}"
        if fq_norm == "FY":
            per = "annual"
    if per not in {"quarter", "annual", "ytd", "all"}:
        raise EdgarError(
            "invalid_period", "period must be one of: quarter, annual, ytd, all", period=period
        )

    try:
        facts = company.get_facts()
    except Exception as exc:  # noqa: BLE001
        raise EdgarError(
            "sec_http_error",
            f"Failed to load company facts for {display_ticker}: {exc}",
            ticker=display_ticker,
        ) from exc
    if facts is None:
        raise EdgarError("no_xbrl", f"No XBRL facts for {display_ticker}", ticker=display_ticker)

    anchors = fiscal_anchors(facts)
    if resolved == "FreeCashFlow":
        ocf_rows, used_o = build_series(
            facts, series_candidates("NetCashProvidedByUsedInOperatingActivities"),
            period=per, anchors=anchors,
        )
        cap_rows, used_c = build_series(
            facts, series_candidates("PaymentsToAcquirePropertyPlantAndEquipment"),
            period=per, anchors=anchors,
        )
        cap = {(r["period_start"], r["period_end"]): r for r in cap_rows}
        rows = []
        for r in ocf_rows:
            c = cap.get((r["period_start"], r["period_end"]))
            if c is None:
                continue
            nr = dict(r)
            nr["value"] = r["value"] - abs(c["value"])
            nr["concept"] = "derived:operating_cash_flow-capex"
            nr["components"] = {"operating_cash_flow": r["value"], "capex": abs(c["value"])}
            nr["derived"] = "; ".join(x for x in (r["derived"], c["derived"]) if x) or "ocf-capex"
            rows.append(nr)
        used = used_o + used_c
    else:
        rows, used = build_series(
            facts, series_candidates(resolved, concept), period=per, anchors=anchors
        )

    if not rows:
        raise EdgarError(
            "no_xbrl",
            f"No non-dimensional 10-K/10-Q facts for concept {concept!r} ({resolved})",
            ticker=display_ticker,
            concept=resolved,
        )

    points: list[dict[str, Any]] = []
    for r in rows:
        if fy is not None and r.get("fiscal_year") != fy:
            continue
        if fq_norm is not None and fq_norm != "FY":
            if not str(r.get("fiscal_period") or "").upper().startswith(fq_norm):
                continue
        points.append(r)
        if len(points) >= limit:
            break

    if not points:
        raise EdgarError(
            "no_xbrl",
            f"No points for concept {resolved!r} after filters",
            ticker=display_ticker,
            concept=resolved,
        )

    return {
        "ticker": display_ticker,
        "cik": padded_cik(company),
        "name": getattr(company, "name", None),
        "concept": resolved,
        "requested_concept": concept,
        "xbrl_tags_used": used,
        "period": per,
        "count": len(points),
        "points": points,
        "source": "sec_edgar_companyfacts",
    }
