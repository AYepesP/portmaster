"""Stable KPI / metric names mapped onto edgartools standard concepts."""

from __future__ import annotations

# Our JSON keys → preferred standard_concept labels used in statement frames,
# plus raw XBRL local-names we may see on MultiPeriodStatement indexes.
KPI_CONCEPTS: dict[str, tuple[str, ...]] = {
    "revenue": ("Revenue", "Revenues", "SalesRevenueNet"),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncomeLoss",),
    "net_income": ("NetIncome", "NetIncomeLoss"),
    "eps_diluted": ("EarningsPerShareDiluted",),
    "total_assets": ("Assets",),
    "total_liabilities": ("Liabilities",),
    "stockholders_equity": ("StockholdersEquity", "Equity"),
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivities",
        "OperatingCashFlow",
    ),
    "capex": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "CapitalExpenditures",
    ),
    "free_cash_flow": ("FreeCashFlow",),
    "shares_diluted": (
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "SharesFullyDilutedAverage",
    ),
}

# Aliases Grok / users may pass to `pm metric`.
METRIC_ALIASES: dict[str, str] = {
    # Prefer us-gaap Revenues — time_series("Revenue") often mixes segment facts.
    "revenue": "Revenues",
    "revenues": "Revenues",
    "sales": "Revenues",
    "netsales": "Revenues",
    "totalrevenue": "Revenues",
    "grossprofit": "GrossProfit",
    "gross_profit": "GrossProfit",
    "operatingincome": "OperatingIncomeLoss",
    "operating_income": "OperatingIncomeLoss",
    "ebit": "OperatingIncomeLoss",
    "netincome": "NetIncomeLoss",
    "net_income": "NetIncomeLoss",
    "earnings": "NetIncomeLoss",
    "eps": "EarningsPerShareDiluted",
    "eps_diluted": "EarningsPerShareDiluted",
    "dilutedeps": "EarningsPerShareDiluted",
    "assets": "Assets",
    "total_assets": "Assets",
    "liabilities": "Liabilities",
    "total_liabilities": "Liabilities",
    "equity": "StockholdersEquity",
    "stockholders_equity": "StockholdersEquity",
    "shareholdersequity": "StockholdersEquity",
    "operatingcashflow": "NetCashProvidedByUsedInOperatingActivities",
    "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivities",
    "ocf": "NetCashProvidedByUsedInOperatingActivities",
    "capex": "PaymentsToAcquirePropertyPlantAndEquipment",
    "capitalexpenditures": "PaymentsToAcquirePropertyPlantAndEquipment",
    "freecashflow": "FreeCashFlow",
    "free_cash_flow": "FreeCashFlow",
    "fcf": "FreeCashFlow",
    "shares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "shares_diluted": "WeightedAverageNumberOfDilutedSharesOutstanding",
}


def normalize_metric_name(name: str) -> str:
    """Resolve a user/Grok metric name to an XBRL / standard concept string."""
    key = name.strip().replace("-", "_").replace(" ", "").lower()
    # Keep underscores for alias keys that include them
    key_underscored = name.strip().replace("-", "_").replace(" ", "_").lower()
    if key_underscored in METRIC_ALIASES:
        return METRIC_ALIASES[key_underscored]
    if key in METRIC_ALIASES:
        return METRIC_ALIASES[key]
    return name.strip()


# Candidate XBRL tags per resolved metric (companies switch tags over time;
# e.g. PLTR/AAPL use RevenueFromContractWithCustomerExcludingAssessedTax, not Revenues).
SERIES_CANDIDATES: dict[str, tuple[str, ...]] = {
    "Revenues": (
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
    ),
    "NetIncomeLoss": ("NetIncomeLoss",),
    "NetCashProvidedByUsedInOperatingActivities": (
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ),
    "PaymentsToAcquirePropertyPlantAndEquipment": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ),
    "EarningsPerShareDiluted": ("EarningsPerShareDiluted",),
    "StockholdersEquity": (
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ),
}


def series_candidates(resolved: str, raw: str | None = None) -> tuple[str, ...]:
    if resolved in SERIES_CANDIDATES:
        return SERIES_CANDIDATES[resolved]
    out = [resolved]
    if raw and raw.strip() and raw.strip() != resolved:
        out.append(raw.strip())
    return tuple(out)
