"""Portmaster CLI (`pm`)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import load_config
from .db import ro_connection, rw_connection
from .edgar import (
    EdgarError,
    build_fundamentals,
    build_metric_series,
    build_statement,
    build_transcript,
    configure_identity,
)
from .market import MarketError, fetch_price_series
from .sync import run_sync

app = typer.Typer(
    name="pm",
    help=(
        "Portfolio CLI: Trading 212 snapshot DB, live SEC EDGAR fundamentals "
        "(incl. earnings 8-K releases), and Yahoo market prices."
    ),
    no_args_is_help=True,
    add_completion=False,
    # Rich tracebacks print local variables. `config` holds the T212 keys.
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
)
console = Console()
err_console = Console(stderr=True)


def _emit(data: Any, *, as_json: bool, render) -> None:
    if as_json:
        console.print_json(json.dumps(data, default=str))
    else:
        render(data)


def _parse_range(range_str: str) -> datetime:
    """Parse ranges like 6m, 1y, 30d into a UTC datetime cutoff."""
    match = re.fullmatch(r"(\d+)([dDwWmMyY])", range_str.strip())
    if not match:
        raise typer.BadParameter("Range must look like 30d, 6m, or 1y")
    n = int(match.group(1))
    unit = match.group(2).lower()
    now = datetime.now(timezone.utc)
    if unit == "d":
        delta = timedelta(days=n)
    elif unit == "w":
        delta = timedelta(weeks=n)
    elif unit == "m":
        delta = timedelta(days=30 * n)
    else:
        delta = timedelta(days=365 * n)
    return now - delta


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


@app.callback()
def main() -> None:
    """Portfolio manager: T212 snapshot DB, live EDGAR, and Yahoo prices."""


def _emit_edgar_error(exc: EdgarError, *, as_json: bool) -> None:
    if as_json:
        console.print_json(json.dumps(exc.to_dict(), default=str))
    else:
        err_console.print(f"[red]{exc.code}:[/red] {exc.message}")
    raise typer.Exit(code=1) from exc


def _emit_market_error(exc: MarketError, *, as_json: bool) -> None:
    if as_json:
        console.print_json(json.dumps(exc.to_dict(), default=str))
    else:
        err_console.print(f"[red]{exc.code}:[/red] {exc.message}")
    raise typer.Exit(code=1) from exc


def _configure_edgar() -> None:
    config = load_config()
    configure_identity(config.edgar_identity)


@app.command("sync")
def sync_cmd(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Log sync details"),
) -> None:
    """Pull latest data from Trading 212 into the local snapshot database."""
    import logging

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    config = load_config()
    if not config.has_credentials:
        err_console.print(
            "[red]Missing T212_API_KEY / T212_API_SECRET. Copy .env.example to .env.[/red]"
        )
        raise typer.Exit(code=1)
    try:
        result = run_sync(config)
    except Exception as exc:
        err_console.print(f"[red]Sync failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print_json(json.dumps(result, default=str))


@app.command("status")
def status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show last sync run and row counts."""
    config = load_config()

    def load() -> dict[str, Any]:
        with ro_connection(config.db_path) as conn:
            last = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            counts = {
                "positions": conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0],
                "orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
                "dividends": conn.execute("SELECT COUNT(*) FROM dividends").fetchone()[0],
                "transactions": conn.execute(
                    "SELECT COUNT(*) FROM transactions"
                ).fetchone()[0],
            }
            summary = conn.execute(
                "SELECT synced_at, currency, total_value FROM account_summary WHERE id = 1"
            ).fetchone()
        return {
            "db_path": str(config.db_path),
            "env": config.env,
            "last_sync": _row_to_dict(last) if last else None,
            "account_synced_at": summary["synced_at"] if summary else None,
            "currency": summary["currency"] if summary else None,
            "total_value": summary["total_value"] if summary else None,
            "counts": counts,
        }

    try:
        data = load()
    except FileNotFoundError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    def render(d: dict[str, Any]) -> None:
        console.print(f"DB: {d['db_path']}  env={d['env']}")
        if d["last_sync"]:
            ls = d["last_sync"]
            console.print(
                f"Last sync: {ls.get('status')}  "
                f"started={ls.get('started_at')}  finished={ls.get('finished_at')}"
            )
            if ls.get("error"):
                console.print(f"[red]Error: {ls['error']}[/red]")
        else:
            console.print("No sync runs yet.")
        console.print(
            f"Rows: positions={d['counts']['positions']}  "
            f"orders={d['counts']['orders']}  "
            f"dividends={d['counts']['dividends']}  "
            f"transactions={d['counts']['transactions']}"
        )

    _emit(data, as_json=as_json, render=render)


@app.command("portfolio")
def portfolio_cmd(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Cash, totals, and all open positions (one-shot overview)."""
    config = load_config()

    def load() -> dict[str, Any]:
        with ro_connection(config.db_path) as conn:
            summary = conn.execute(
                "SELECT * FROM account_summary WHERE id = 1"
            ).fetchone()
            if not summary:
                raise RuntimeError("No account summary yet. Run `pm sync`.")
            positions = conn.execute(
                "SELECT * FROM positions ORDER BY (current_value IS NULL), current_value DESC, ticker"
            ).fetchall()

        total_value = float(summary["total_value"] or 0)
        pos_list = []
        for row in positions:
            value = float(row["current_value"] or 0)
            weight = (value / total_value * 100.0) if total_value else 0.0
            pos_list.append(
                {
                    "ticker": row["ticker"],
                    "isin": row["isin"],
                    "name": row["name"],
                    "currency": row["currency"],
                    "quantity": row["quantity"],
                    "avg_price": row["avg_price"],
                    "current_price": row["current_price"],
                    "value": row["current_value"],
                    "cost": row["total_cost"],
                    "unrealized_pnl": row["unrealized_pnl"],
                    "fx_impact": row["fx_impact"],
                    "weight_pct": round(weight, 4),
                    "created_at": row["created_at"],
                }
            )

        cash_available = float(summary["cash_available"] or 0)
        cash_in_pies = float(summary["cash_in_pies"] or 0)
        cash_reserved = float(summary["cash_reserved"] or 0)
        return {
            "synced_at": summary["synced_at"],
            "account_id": summary["account_id"],
            "currency": summary["currency"],
            "cash": {
                "available": cash_available,
                "in_pies": cash_in_pies,
                "reserved": cash_reserved,
                "total": cash_available + cash_in_pies + cash_reserved,
            },
            "totals": {
                "invested": summary["invested_cost"],
                "value": summary["invested_value"],
                "unrealized_pnl": summary["unrealized_pnl"],
                "realized_pnl": summary["realized_pnl"],
                "total_value": summary["total_value"],
            },
            "positions": pos_list,
        }

    try:
        data = load()
    except (FileNotFoundError, RuntimeError) as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"[bold]Portfolio[/bold]  synced={d['synced_at']}  "
            f"currency={d['currency']}  total={d['totals']['total_value']}"
        )
        console.print(
            f"Cash available={d['cash']['available']}  "
            f"in_pies={d['cash']['in_pies']}  reserved={d['cash']['reserved']}"
        )
        console.print(
            f"Invested cost={d['totals']['invested']}  "
            f"value={d['totals']['value']}  "
            f"uPnL={d['totals']['unrealized_pnl']}"
        )
        table = Table(title="Positions")
        for col in ("ticker", "name", "qty", "avg", "price", "value", "uPnL", "wt%"):
            table.add_column(col)
        for p in d["positions"]:
            table.add_row(
                str(p["ticker"] or ""),
                str(p["name"] or "")[:28],
                f"{p['quantity']}",
                f"{p['avg_price']}",
                f"{p['current_price']}",
                f"{p['value']}",
                f"{p['unrealized_pnl']}",
                f"{p['weight_pct']}",
            )
        console.print(table)

    _emit(data, as_json=as_json, render=render)


@app.command("history")
def history_cmd(
    range_: Optional[str] = typer.Option(
        None, "--range", help="Lookback window, e.g. 6m, 30d, 1y"
    ),
    ticker: Optional[str] = typer.Option(None, "--ticker", help="Filter by T212 ticker"),
    since: Optional[str] = typer.Option(
        None, "--since", help="ISO date/datetime lower bound (overrides --range)"
    ),
    limit: int = typer.Option(200, "--limit", help="Max rows"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Historical orders (buys/sells) from the snapshot."""
    config = load_config()
    cutoff: str | None = None
    if since:
        cutoff = since
    elif range_:
        cutoff = _parse_range(range_).isoformat()

    def load() -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if cutoff:
            clauses.append("COALESCE(filled_at, created_at) >= ?")
            params.append(cutoff)
        if ticker:
            clauses.append("ticker = ?")
            params.append(ticker)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT id, side, status, ticker, isin, name,
                   json_extract(raw_json, '$.order.strategy') AS strategy,
                   quantity,
                   COALESCE(filled_quantity, fill_quantity) AS filled_quantity,
                   COALESCE(filled_quantity, fill_quantity) AS executed_quantity,
                   filled_value, fill_price, filled_at, created_at, net_value,
                   wallet_currency, realised_pnl
            FROM orders
            {where}
            ORDER BY COALESCE(filled_at, created_at) DESC
            LIMIT ?
        """
        params.append(limit)
        with ro_connection(config.db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
        return {
            "since": cutoff,
            "ticker": ticker,
            "count": len(rows),
            "orders": [_row_to_dict(r) for r in rows],
        }

    try:
        data = load()
    except FileNotFoundError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    def render(d: dict[str, Any]) -> None:
        table = Table(title=f"Orders ({d['count']})")
        for col in ("when", "side", "ticker", "qty", "price", "status", "net"):
            table.add_column(col)
        for o in d["orders"]:
            table.add_row(
                str(o.get("filled_at") or o.get("created_at") or ""),
                str(o.get("side") or ""),
                str(o.get("ticker") or ""),
                str(o.get("executed_quantity") or o.get("quantity") or ""),
                str(o.get("fill_price") or ""),
                str(o.get("status") or ""),
                str(o.get("net_value") or ""),
            )
        console.print(table)

    _emit(data, as_json=as_json, render=render)


@app.command("dividends")
def dividends_cmd(
    since: Optional[str] = typer.Option(None, "--since", help="ISO date lower bound"),
    ticker: Optional[str] = typer.Option(None, "--ticker", help="Filter by ticker"),
    limit: int = typer.Option(200, "--limit", help="Max rows"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Paid-out dividends from the snapshot."""
    config = load_config()

    def load() -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("paid_on >= ?")
            params.append(since)
        if ticker:
            clauses.append("ticker = ?")
            params.append(ticker)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT reference, ticker, isin, name, type, amount, currency,
                   quantity, paid_on, gross_amount_per_share
            FROM dividends
            {where}
            ORDER BY paid_on DESC
            LIMIT ?
        """
        params.append(limit)
        with ro_connection(config.db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
            total = conn.execute(
                f"SELECT COALESCE(SUM(amount), 0) FROM dividends {where}",
                params[:-1],
            ).fetchone()[0]
        return {
            "since": since,
            "ticker": ticker,
            "count": len(rows),
            "total_amount": total,
            "dividends": [_row_to_dict(r) for r in rows],
        }

    try:
        data = load()
    except FileNotFoundError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    def render(d: dict[str, Any]) -> None:
        console.print(f"Dividends total_amount={d['total_amount']}  rows={d['count']}")
        table = Table(title="Dividends")
        for col in ("paid_on", "ticker", "type", "amount", "qty"):
            table.add_column(col)
        for row in d["dividends"]:
            table.add_row(
                str(row.get("paid_on") or ""),
                str(row.get("ticker") or ""),
                str(row.get("type") or ""),
                str(row.get("amount") or ""),
                str(row.get("quantity") or ""),
            )
        console.print(table)

    _emit(data, as_json=as_json, render=render)


@app.command("txns")
def txns_cmd(
    since: Optional[str] = typer.Option(None, "--since", help="ISO date lower bound"),
    limit: int = typer.Option(200, "--limit", help="Max rows"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Cash movements (deposits, withdrawals, fees, interest)."""
    config = load_config()

    def load() -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("date_time >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT reference, type, amount, currency, date_time
            FROM transactions
            {where}
            ORDER BY date_time DESC
            LIMIT ?
        """
        params.append(limit)
        with ro_connection(config.db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
        return {
            "since": since,
            "count": len(rows),
            "transactions": [_row_to_dict(r) for r in rows],
        }

    try:
        data = load()
    except FileNotFoundError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    def render(d: dict[str, Any]) -> None:
        table = Table(title=f"Transactions ({d['count']})")
        for col in ("date", "type", "amount", "currency", "ref"):
            table.add_column(col)
        for t in d["transactions"]:
            table.add_row(
                str(t.get("date_time") or ""),
                str(t.get("type") or ""),
                str(t.get("amount") or ""),
                str(t.get("currency") or ""),
                str(t.get("reference") or "")[:24],
            )
        console.print(table)

    _emit(data, as_json=as_json, render=render)


_SQL_ROW_CAP = 1000
_SQL_DEADLINE_S = 10
_SQL_AUTHORIZER_OK = (
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
)


def _sql_authorizer(action: int, _arg1: str | None, _arg2: str | None, _db: str | None, _src: str | None) -> int:
    """Allow reads only. Writes, ATTACH, and VACUUM are denied by SQLite itself."""
    if action in _SQL_AUTHORIZER_OK:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@app.command("sql")
def sql_cmd(
    query: str = typer.Argument(..., help="Read-only SELECT statement"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Run a read-only SELECT against the snapshot database."""
    config = load_config()
    deadline = time.monotonic() + _SQL_DEADLINE_S

    def _progress() -> int:
        if time.monotonic() >= deadline:
            return 1
        return 0

    try:
        with ro_connection(config.db_path) as conn:
            # Stop hex(zeroblob), randomblob, and similar one-call allocations
            # before they can reach the process memory cap.
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 10_000_000)
            conn.set_authorizer(_sql_authorizer)
            conn.set_progress_handler(_progress, 10_000)
            cur = conn.execute(query)
            cols = [d[0] for d in cur.description] if cur.description else []
            fetched = cur.fetchmany(_SQL_ROW_CAP)
            truncated = cur.fetchone() is not None
            rows = [dict(zip(cols, row)) for row in fetched]
    except FileNotFoundError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except sqlite3.Error as exc:
        err_console.print(f"[red]SQL error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    data = {
        "columns": cols,
        "count": len(rows),
        "truncated": truncated,
        "rows": rows,
    }

    def render(d: dict[str, Any]) -> None:
        if not d["columns"]:
            console.print("(no rows)")
            return
        table = Table(title=f"SQL ({d['count']} rows)")
        for col in d["columns"]:
            table.add_column(str(col))
        for row in d["rows"]:
            table.add_row(*[str(row.get(c, "")) for c in d["columns"]])
        console.print(table)

    _emit(data, as_json=as_json, render=render)


# Ensure DB schema exists even before first sync when opening rw paths
@app.command("init-db", hidden=True)
def init_db_cmd() -> None:
    """Create an empty snapshot database."""
    config = load_config()
    with rw_connection(config.db_path) as conn:
        pass
    console.print(f"Initialized {config.db_path}")


@app.command("fundamentals")
def fundamentals_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol, e.g. AAPL"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live SEC EDGAR KPI snapshot (latest 10-K + latest 10-Q)."""
    _configure_edgar()
    try:
        data = build_fundamentals(ticker)
    except EdgarError as exc:
        _emit_edgar_error(exc, as_json=as_json)
        return

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"[bold]{d.get('ticker')}[/bold]  {d.get('name')}  "
            f"CIK={d.get('cik')}  currency={d.get('currency')}"
        )
        for label, key in (("Annual 10-K", "annual"), ("Quarterly 10-Q", "quarterly")):
            block = d.get(key) or {}
            console.print(
                f"{label}: period_end={block.get('period_end')}  "
                f"FY={block.get('fiscal_year')} {block.get('fiscal_period')}"
            )
            console.print(
                f"  revenue={block.get('revenue')}  net_income={block.get('net_income')}  "
                f"eps={block.get('eps_diluted')}  FCF={block.get('free_cash_flow')}  "
                f"cf_basis={block.get('cash_flow_basis')}"
            )
            console.print(
                f"  assets={block.get('total_assets')}  equity={block.get('stockholders_equity')}  "
                f"net_margin={block.get('net_margin')}"
            )

    _emit(data, as_json=as_json, render=render)


def _statement_cmd(
    kind: str,
    ticker: str,
    *,
    form: str,
    limit: int,
    fy: Optional[int],
    fq: Optional[str],
    as_json: bool,
) -> None:
    _configure_edgar()
    try:
        data = build_statement(
            ticker,
            kind,  # type: ignore[arg-type]
            form=form,
            limit=limit,
            fy=fy,
            fq=fq,
        )
    except EdgarError as exc:
        _emit_edgar_error(exc, as_json=as_json)
        return

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"[bold]{d.get('ticker')}[/bold] {d.get('statement')}  form={d.get('form')}  "
            f"periods={len(d.get('periods') or [])}"
        )
        for period in d.get("periods") or []:
            basis = period.get("cash_flow_basis")
            basis_s = f"  cf_basis={basis}" if basis else ""
            console.print(
                f"  {period.get('fiscal_period')} {period.get('fiscal_year')}  "
                f"end={period.get('period_end')}  lines={len(period.get('lines') or [])}"
                f"{basis_s}"
            )
            table = Table(title=f"{period.get('fiscal_period')} {period.get('fiscal_year')}")
            for col in ("concept", "label", "value"):
                table.add_column(col)
            for line in (period.get("lines") or [])[:40]:
                if line.get("abstract") and line.get("value") is None:
                    continue
                table.add_row(
                    str(line.get("concept") or ""),
                    str(line.get("label") or "")[:40],
                    str(line.get("value") if line.get("value") is not None else ""),
                )
            console.print(table)

    _emit(data, as_json=as_json, render=render)


@app.command("income")
def income_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol"),
    form: str = typer.Option("10-K", "--form", help="10-K, 10-Q, or all"),
    limit: int = typer.Option(4, "--limit", help="Max periods"),
    fy: Optional[int] = typer.Option(None, "--fy", help="Filter fiscal year"),
    fq: Optional[str] = typer.Option(None, "--fq", help="Filter fiscal period, e.g. Q2 or FY"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live standardized income statement from SEC EDGAR."""
    _statement_cmd(
        "income", ticker, form=form, limit=limit, fy=fy, fq=fq, as_json=as_json
    )


@app.command("balance")
def balance_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol"),
    form: str = typer.Option("10-K", "--form", help="10-K, 10-Q, or all"),
    limit: int = typer.Option(4, "--limit", help="Max periods"),
    fy: Optional[int] = typer.Option(None, "--fy", help="Filter fiscal year"),
    fq: Optional[str] = typer.Option(None, "--fq", help="Filter fiscal period, e.g. Q2 or FY"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live standardized balance sheet from SEC EDGAR."""
    _statement_cmd(
        "balance", ticker, form=form, limit=limit, fy=fy, fq=fq, as_json=as_json
    )


@app.command("cashflow")
def cashflow_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol"),
    form: str = typer.Option("10-K", "--form", help="10-K, 10-Q, or all"),
    limit: int = typer.Option(4, "--limit", help="Max periods"),
    fy: Optional[int] = typer.Option(None, "--fy", help="Filter fiscal year"),
    fq: Optional[str] = typer.Option(None, "--fq", help="Filter fiscal period, e.g. Q2 or FY"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live standardized cash flow statement from SEC EDGAR."""
    _statement_cmd(
        "cashflow", ticker, form=form, limit=limit, fy=fy, fq=fq, as_json=as_json
    )


@app.command("metric")
def metric_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol"),
    concept: str = typer.Argument(..., help="Concept or alias, e.g. Revenue or net_income"),
    limit: int = typer.Option(20, "--limit", help="Max points"),
    fy: Optional[int] = typer.Option(None, "--fy", help="Filter fiscal year"),
    fq: Optional[str] = typer.Option(None, "--fq", help="Filter fiscal period, e.g. Q2 or FY"),
    period: str = typer.Option(
        "quarter", "--period", help="quarter (discrete 3-month), annual, ytd, or all"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live time series for one EDGAR concept: one point per distinct period."""
    _configure_edgar()
    try:
        data = build_metric_series(
            ticker, concept, limit=limit, fy=fy, fq=fq, period=period
        )
    except EdgarError as exc:
        _emit_edgar_error(exc, as_json=as_json)
        return

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"[bold]{d.get('ticker')}[/bold] concept={d.get('concept')}  "
            f"points={d.get('count')}"
        )
        table = Table(title="Metric series")
        for col in ("start", "end", "days", "FY", "FP", "value", "derived"):
            table.add_column(col)
        for p in d.get("points") or []:
            table.add_row(
                str(p.get("period_start") or ""),
                str(p.get("period_end") or ""),
                str(p.get("duration_days") or ""),
                str(p.get("fiscal_year") or ""),
                str(p.get("fiscal_period") or ""),
                str(p.get("value") if p.get("value") is not None else ""),
                "yes" if p.get("derived") else "",
            )
        console.print(table)

    _emit(data, as_json=as_json, render=render)


@app.command("transcript")
def transcript_cmd(
    ticker: str = typer.Argument(..., help="US ticker symbol, e.g. AAPL"),
    limit: int = typer.Option(1, "--limit", help="Max earnings 8-K events to return"),
    max_chars: int = typer.Option(
        40000,
        "--max-chars",
        help="Per-event text cap for Grok context (press release / transcript)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live SEC EDGAR earnings 8-K text (EX-99.1 press release; EX-99.2 when filed)."""
    _configure_edgar()
    try:
        data = build_transcript(ticker, limit=limit, max_chars=max_chars)
    except EdgarError as exc:
        _emit_edgar_error(exc, as_json=as_json)
        return

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"[bold]{d.get('ticker')}[/bold]  {d.get('name')}  "
            f"CIK={d.get('cik')}  events={len(d.get('events') or [])}  "
            f"scanned={d.get('scanned_filings')}"
        )
        console.print(f"[dim]{d.get('note')}[/dim]")
        for event in d.get("events") or []:
            console.print(
                f"  filed={event.get('filing_date')}  "
                f"period={event.get('period_of_report')}  "
                f"items={event.get('items')}  "
                f"accession={event.get('accession')}"
            )
            pr = event.get("press_release") or {}
            if pr:
                head = (pr.get("text") or "").replace("\n", " ")[:160]
                console.print(
                    f"    press_release {pr.get('exhibit')}  "
                    f"chars={pr.get('chars')}  truncated={pr.get('truncated')}"
                )
                if head:
                    console.print(f"    {head}…")
            ct = event.get("call_transcript") or {}
            if ct:
                console.print(
                    f"    call_transcript {ct.get('exhibit')}  "
                    f"chars={ct.get('chars')}  truncated={ct.get('truncated')}"
                )
            elif event.get("has_call_transcript") is False:
                console.print("    call_transcript: none filed")

    _emit(data, as_json=as_json, render=render)


@app.command("prices")
def prices_cmd(
    tickers: list[str] = typer.Argument(
        ..., help="US/LSE tickers, T212 tickers (NOW_US_EQ, VUAGl_EQ), ISINs held, or GBPUSD"
    ),
    interval: str = typer.Option("1d", "--interval", help="Bar size, e.g. 1d, 1wk, 1h"),
    period: Optional[str] = typer.Option(
        None, "--period", help="Lookback: 1d,5d,1mo,3mo,6mo,1y,2y,5y (default 1y)"
    ),
    since: Optional[str] = typer.Option(
        None, "--since", help="ISO start date (use with/without --until; not with --period)"
    ),
    until: Optional[str] = typer.Option(
        None, "--until", help="ISO end date inclusive (not with --period)"
    ),
    fields: str = typer.Option(
        "ohlcv", "--fields", help="ohlcv (default) or close"
    ),
    adjusted: bool = typer.Option(
        True,
        "--adjusted/--no-adjusted",
        help="Adjust OHLC for splits/dividends (default: on)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Live Yahoo OHLCV (US + LSE equities/ETFs, GBPUSD). Max lookback 5y."""
    try:
        data = fetch_price_series(
            tickers,
            interval=interval,
            period=period,
            since=since,
            until=until,
            fields=fields,
            adjusted=adjusted,
        )
    except MarketError as exc:
        _emit_market_error(exc, as_json=as_json)
        return

    def render(d: dict[str, Any]) -> None:
        console.print(
            f"provider={d.get('provider')}  interval={d.get('interval')}  "
            f"period={d.get('period')}  since={d.get('since')}  until={d.get('until')}  "
            f"adjusted={d.get('adjusted')}"
        )
        table = Table(title="Price series summary")
        for col in ("ticker", "symbol", "ccy", "bars", "from", "to", "last"):
            table.add_column(col)
        for ticker in d.get("tickers") or []:
            block = (d.get("series") or {}).get(ticker) or {}
            bars = block.get("bars") or []
            first_t = bars[0].get("t") if bars else ""
            last_t = bars[-1].get("t") if bars else ""
            last_c = bars[-1].get("c") if bars else ""
            if not block:
                continue
            table.add_row(
                str(ticker),
                str(block.get("symbol") or ""),
                str(block.get("currency") or ""),
                str(block.get("count") or 0),
                str(first_t or ""),
                str(last_t or ""),
                str(last_c if last_c is not None else ""),
            )
        console.print(table)
        errs = d.get("errors") or {}
        if errs:
            err_console.print(f"[yellow]Partial errors:[/yellow] {errs}")

    _emit(data, as_json=as_json, render=render)


if __name__ == "__main__":
    app()
