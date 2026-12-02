"""Period-correct XBRL fact series built from SEC companyfacts (edgartools EntityFacts).

Why this exists: `EntityFacts.time_series()` labels every fact with the *filing's*
fiscal_year / fiscal_period, so comparative prior-year facts get the current
filing's labels, and 3-month, year-to-date and annual durations are mixed under
one label. Here every point is one distinct (period_start, period_end) with its
real duration, de-duplicated across filings (latest filing wins), and fiscal
labels are derived from the period dates against the company's fiscal calendar.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Iterable

_FORM_PREFIXES = ("10-K", "10-Q", "20-F", "40-F")
QUARTER_DAYS = (80, 100)
ANNUAL_DAYS = (350, 380)
_TOL = timedelta(days=3)


@dataclass(frozen=True)
class Point:
    concept: str
    start: date | None
    end: date
    value: float
    unit: str
    form: str | None
    filed: date | None
    accession: str | None
    derived: str | None = None

    @property
    def days(self) -> int | None:
        if self.start is None:
            return None
        return (self.end - self.start).days + 1

    @property
    def kind(self) -> str:
        d = self.days
        if d is None:
            return "instant"
        if QUARTER_DAYS[0] <= d <= QUARTER_DAYS[1]:
            return "quarter"
        if ANNUAL_DAYS[0] <= d <= ANNUAL_DAYS[1]:
            return "annual"
        return "ytd"


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _local(concept: Any) -> str:
    return str(concept or "").split(":")[-1]


def _raw_facts(facts_obj: Any) -> list[Any]:
    raw = getattr(facts_obj, "_facts", None)
    if raw is None and hasattr(facts_obj, "get_all_facts"):
        raw = facts_obj.get_all_facts()
    return list(raw or [])


def _form_ok(form: str) -> bool:
    return form.upper().startswith(_FORM_PREFIXES)


def _to_point(f: Any) -> Point | None:
    if getattr(f, "is_dimensioned", False) or getattr(f, "dimensions", None):
        return None
    form = str(getattr(f, "form_type", "") or "")
    if not _form_ok(form):
        return None
    val = getattr(f, "numeric_value", None)
    if val is None:
        try:
            val = float(getattr(f, "value", None))
        except (TypeError, ValueError):
            return None
    end = _as_date(getattr(f, "period_end", None))
    if end is None:
        return None
    start = None
    if str(getattr(f, "period_type", "") or "") == "duration":
        start = _as_date(getattr(f, "period_start", None))
    return Point(
        concept=_local(getattr(f, "concept", "")),
        start=start,
        end=end,
        value=float(val),
        unit=str(getattr(f, "unit", "") or ""),
        form=form or None,
        filed=_as_date(getattr(f, "filing_date", None)),
        accession=getattr(f, "accession", None),
    )


def fiscal_anchors(facts_obj: Any) -> list[tuple[date, date]]:
    """Known fiscal years (start, end) from ~12-month 10-K/20-F duration facts."""
    seen: dict[date, date] = {}
    for f in _raw_facts(facts_obj):
        form = str(getattr(f, "form_type", "") or "").upper()
        if not form.startswith(("10-K", "20-F", "40-F")):
            continue
        if str(getattr(f, "period_type", "") or "") != "duration":
            continue
        if getattr(f, "is_dimensioned", False):
            continue
        s = _as_date(getattr(f, "period_start", None))
        e = _as_date(getattr(f, "period_end", None))
        if s is None or e is None:
            continue
        if not (ANNUAL_DAYS[0] <= (e - s).days + 1 <= ANNUAL_DAYS[1]):
            continue
        if any(abs((e - k).days) <= 3 for k in seen):
            continue
        seen[e] = s
    return sorted(((s, e) for e, s in seen.items()), key=lambda x: x[1])


def _add_years(d: date, n: int) -> date:
    try:
        return d.replace(year=d.year + n)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + n, day=28)


def fiscal_label(end: date, anchors: list[tuple[date, date]]) -> tuple[int | None, str | None, date | None]:
    """(fiscal_year, 'Q1'..'Q4', fiscal_year_start) for a period ending on `end`."""
    window: tuple[date, date] | None = None
    for s, e in anchors:
        if s - _TOL <= end <= e + _TOL:
            window = (s, e)
            break
    if window is None and anchors:
        first_s, first_e = anchors[0]
        last_s, last_e = anchors[-1]
        if end > last_e:
            k = 1
            while end > _add_years(last_e, k) + _TOL and k < 50:
                k += 1
            window = (_add_years(last_e, k - 1) + timedelta(days=1), _add_years(last_e, k))
        elif end < first_s:
            k = 1
            while end < _add_years(first_s, -k) - _TOL and k < 50:
                k += 1
            window = (_add_years(first_s, -k), _add_years(first_s, -k + 1) - timedelta(days=1))
    if window is None:
        return end.year, None, None
    s, e = window
    if abs((e - end).days) <= 7:
        q = 4
    else:
        q = min(4, max(1, round(((end - s).days + 1) / 91.31)))
    return e.year, f"Q{q}", s


def collect(facts_obj: Any, candidates: Iterable[str]) -> tuple[list[Point], list[str]]:
    """Non-dimensional 10-K/10-Q facts for the first matching concepts, deduped.

    Dedup key is (start, end, unit); the latest filing wins (captures restatements).
    When several candidate tags exist (companies switch tags over time), the tag
    with the most recent data has priority and older tags only fill gaps.
    """
    order = [c.lower() for c in candidates if c]
    wanted = set(order)
    per_concept: dict[str, dict[tuple, Point]] = {}
    for f in _raw_facts(facts_obj):
        if _local(getattr(f, "concept", "")).lower() not in wanted:
            continue
        p = _to_point(f)
        if p is None:
            continue
        bucket = per_concept.setdefault(p.concept.lower(), {})
        key = (p.start, p.end, p.unit)
        cur = bucket.get(key)
        if cur is None or (p.filed or date.min) > (cur.filed or date.min):
            bucket[key] = p
    if not per_concept:
        return [], []

    # Pick one unit for the whole series (prefer USD, else most common).
    unit_counts: dict[str, int] = {}
    for bucket in per_concept.values():
        for p in bucket.values():
            unit_counts[p.unit] = unit_counts.get(p.unit, 0) + 1
    unit = "USD" if "USD" in unit_counts else max(unit_counts, key=unit_counts.get)

    def latest_end(c: str) -> date:
        ends = [p.end for p in per_concept[c].values() if p.unit == unit]
        return max(ends) if ends else date.min

    ranked = sorted(
        per_concept,
        key=lambda c: (-latest_end(c).toordinal(), order.index(c) if c in order else 99),
    )
    merged: dict[tuple, Point] = {}
    used: list[str] = []
    for c in ranked:
        added = False
        for key, p in per_concept[c].items():
            if p.unit != unit:
                continue
            if (key[0], key[1]) in merged:
                continue
            merged[(key[0], key[1])] = p
            added = True
        if added:
            used.append(next(iter(per_concept[c].values())).concept)
    return list(merged.values()), used


def _additive(points: list[Point]) -> bool:
    if not points:
        return False
    unit = points[0].unit
    if "/" in unit or unit.lower() in {"shares", "pure"}:
        return False
    return all(p.start is not None for p in points[:5]) or any(p.start for p in points)


def derive_quarters(points: list[Point]) -> list[Point]:
    """Discrete quarters from YTD/annual differences where no 3-month fact exists.

    Q2 = 6M YTD - Q1, Q3 = 9M YTD - 6M YTD, Q4 = FY - 9M YTD (same period_start).
    """
    if not _additive(points):
        return []
    durations = [p for p in points if p.start is not None]
    have_q_end = {p.end for p in durations if p.kind == "quarter"}
    by_start: dict[date, list[Point]] = {}
    for p in durations:
        by_start.setdefault(p.start, []).append(p)  # type: ignore[arg-type]
    out: dict[date, Point] = {}
    for group in by_start.values():
        group.sort(key=lambda p: p.end)
        for i, cur in enumerate(group):
            if cur.kind == "quarter" or cur.end in have_q_end or cur.end in out:
                continue
            prev = None
            for cand in reversed(group[:i]):
                gap = (cur.end - cand.end).days
                if QUARTER_DAYS[0] <= gap <= QUARTER_DAYS[1]:
                    prev = cand
                    break
            if prev is None:
                continue
            out[cur.end] = replace(
                cur,
                start=prev.end + timedelta(days=1),
                value=cur.value - prev.value,
                derived=f"{cur.start}..{cur.end} minus {prev.start}..{prev.end}",
            )
    return list(out.values())


def point_to_dict(p: Point, anchors: list[tuple[date, date]]) -> dict[str, Any]:
    fy, fq, fy_start = fiscal_label(p.end, anchors)
    kind = p.kind
    if kind == "annual":
        fp = "FY"
    elif kind == "instant":
        fp = fq
    elif kind == "quarter":
        fp = fq
    else:
        fp = f"{fq} YTD" if fq else "YTD"
    return {
        "period_start": p.start.isoformat() if p.start else None,
        "period_end": p.end.isoformat(),
        "duration_days": p.days,
        "period_type": kind,
        "fiscal_year": fy,
        "fiscal_period": fp,
        "value": p.value,
        "unit": p.unit,
        "concept": p.concept,
        "form": p.form,
        "filed": p.filed.isoformat() if p.filed else None,
        "accession": p.accession,
        "derived": p.derived,
    }


def build_series(
    facts_obj: Any,
    candidates: Iterable[str],
    *,
    period: str = "quarter",
    anchors: list[tuple[date, date]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return points (newest first) for period in quarter|annual|ytd|all."""
    points, used = collect(facts_obj, candidates)
    if not points:
        return [], used
    if anchors is None:
        anchors = fiscal_anchors(facts_obj)
    instants = [p for p in points if p.start is None]
    durations = [p for p in points if p.start is not None]

    if durations:
        quarters = [p for p in durations if p.kind == "quarter"] + derive_quarters(durations)
        annual = [p for p in durations if p.kind == "annual"]
        ytd = [p for p in durations if p.kind == "ytd"]
        if period == "quarter":
            chosen = quarters
        elif period == "annual":
            chosen = annual
        elif period == "ytd":
            chosen = ytd
        else:
            chosen = quarters + annual
    else:
        chosen = instants

    rows = [point_to_dict(p, anchors) for p in chosen]
    if not durations and period == "annual":
        rows = [r for r in rows if r["fiscal_period"] == "Q4"]
        for r in rows:
            r["fiscal_period"] = "FY"
    rows.sort(key=lambda r: (r["period_end"], r["duration_days"] or 0), reverse=True)
    return rows, used


def value_at(rows: list[dict[str, Any]], period_end: str, period_type: str) -> dict[str, Any] | None:
    for r in rows:
        if r["period_end"] == period_end and r["period_type"] == period_type:
            return r
    return None


def ytd_at(facts_obj: Any, candidates: Iterable[str], period_end: str) -> dict[str, Any] | None:
    """Longest sub-annual duration fact ending at period_end (the filed YTD value)."""
    points, _ = collect(facts_obj, candidates)
    best: Point | None = None
    for p in points:
        if p.start is None or p.end.isoformat() != period_end:
            continue
        if p.days and p.days >= ANNUAL_DAYS[0]:
            continue
        if best is None or (p.days or 0) > (best.days or 0):
            best = p
    if best is None:
        return None
    return {"period_start": best.start.isoformat(), "period_end": period_end,
            "duration_days": best.days, "value": best.value, "concept": best.concept}
