"""Pull Trading 212 data into the local SQLite snapshot."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .config import Config
from .db import rw_connection
from .t212.client import Trading212Client
from .t212.models import dumps, instrument_fields

logger = logging.getLogger(__name__)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def run_sync(config: Config) -> dict[str, Any]:
    """Full sync: summary + positions always; history upserted incrementally."""
    started = utc_now()
    stats = {
        "positions_count": 0,
        "orders_upserted": 0,
        "dividends_upserted": 0,
        "transactions_upserted": 0,
    }

    with rw_connection(config.db_path) as conn:
        run_id = _start_run(conn, started)
        try:
            with Trading212Client(
                config.api_key, config.api_secret, config.base_url
            ) as client:
                synced_at = utc_now()
                summary = client.get_account_summary()
                _upsert_summary(conn, summary, synced_at)

                positions = client.get_positions()
                _replace_positions(conn, positions, synced_at)
                stats["positions_count"] = len(positions)

                known_order_ids = _known_ids(conn, "orders", "id")
                stats["orders_upserted"] = _sync_orders(
                    conn, client, known_order_ids, synced_at
                )

                stats["orders_backfilled"] = _backfill_filled_quantity(conn)

                known_div_refs = _known_ids(conn, "dividends", "reference")
                stats["dividends_upserted"] = _sync_dividends(
                    conn, client, known_div_refs, synced_at
                )

                known_txn_refs = _known_ids(conn, "transactions", "reference")
                stats["transactions_upserted"] = _sync_transactions(
                    conn, client, known_txn_refs, synced_at
                )

            _finish_run(conn, run_id, "ok", None, stats)
            conn.commit()
            return {"status": "ok", "started_at": started, "finished_at": utc_now(), **stats}
        except Exception as exc:
            logger.exception("Sync failed")
            _finish_run(conn, run_id, "error", str(exc), stats)
            conn.commit()
            raise


def _start_run(conn: sqlite3.Connection, started_at: str) -> int:
    cur = conn.execute(
        "INSERT INTO sync_runs(started_at, status) VALUES(?, 'running')",
        (started_at,),
    )
    conn.commit()
    return int(cur.lastrowid)


def _finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    error: str | None,
    stats: dict[str, int],
) -> None:
    conn.execute(
        """
        UPDATE sync_runs
        SET finished_at = ?, status = ?, error = ?,
            positions_count = ?, orders_upserted = ?,
            dividends_upserted = ?, transactions_upserted = ?
        WHERE id = ?
        """,
        (
            utc_now(),
            status,
            error,
            stats["positions_count"],
            stats["orders_upserted"],
            stats["dividends_upserted"],
            stats["transactions_upserted"],
            run_id,
        ),
    )


def _known_ids(conn: sqlite3.Connection, table: str, column: str) -> set[Any]:
    rows = conn.execute(f"SELECT {column} FROM {table}").fetchall()
    return {row[0] for row in rows}


def _upsert_summary(conn: sqlite3.Connection, summary: dict[str, Any], synced_at: str) -> None:
    cash = summary.get("cash") or {}
    inv = summary.get("investments") or {}
    conn.execute(
        """
        INSERT INTO account_summary(
            id, account_id, currency,
            cash_available, cash_in_pies, cash_reserved,
            invested_cost, invested_value, unrealized_pnl, realized_pnl,
            total_value, synced_at
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            account_id = excluded.account_id,
            currency = excluded.currency,
            cash_available = excluded.cash_available,
            cash_in_pies = excluded.cash_in_pies,
            cash_reserved = excluded.cash_reserved,
            invested_cost = excluded.invested_cost,
            invested_value = excluded.invested_value,
            unrealized_pnl = excluded.unrealized_pnl,
            realized_pnl = excluded.realized_pnl,
            total_value = excluded.total_value,
            synced_at = excluded.synced_at
        """,
        (
            summary.get("id"),
            summary.get("currency") or "EUR",
            cash.get("availableToTrade") or 0,
            cash.get("inPies") or 0,
            cash.get("reservedForOrders") or 0,
            inv.get("totalCost") or 0,
            inv.get("currentValue") or 0,
            inv.get("unrealizedProfitLoss") or 0,
            inv.get("realizedProfitLoss") or 0,
            summary.get("totalValue") or 0,
            synced_at,
        ),
    )


def _replace_positions(
    conn: sqlite3.Connection, positions: list[dict[str, Any]], synced_at: str
) -> None:
    conn.execute("DELETE FROM positions")
    for pos in positions:
        inst = instrument_fields(pos.get("instrument"))
        wallet = pos.get("walletImpact") or {}
        ticker = inst["ticker"] or pos.get("ticker")
        if not ticker:
            continue
        conn.execute(
            """
            INSERT INTO positions(
                ticker, isin, name, currency, quantity, quantity_available,
                quantity_in_pies, avg_price, current_price, total_cost,
                current_value, unrealized_pnl, fx_impact, wallet_currency,
                created_at, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticker,
                inst["isin"],
                inst["name"],
                inst["currency"],
                pos.get("quantity") or 0,
                pos.get("quantityAvailableForTrading"),
                pos.get("quantityInPies"),
                pos.get("averagePricePaid"),
                pos.get("currentPrice"),
                wallet.get("totalCost"),
                wallet.get("currentValue"),
                wallet.get("unrealizedProfitLoss"),
                wallet.get("fxImpact"),
                wallet.get("currency"),
                pos.get("createdAt"),
                synced_at,
            ),
        )


def _sync_orders(
    conn: sqlite3.Connection,
    client: Trading212Client,
    known_ids: set[Any],
    synced_at: str,
) -> int:
    """Upsert historical orders; stop early once we only see known ids."""
    upserted = 0
    consecutive_known = 0
    stop_after_known = 50  # one full page of already-synced rows

    for item in client.iter_orders():
        order = item.get("order") or item
        order_id = order.get("id")
        if order_id is None:
            continue
        if order_id in known_ids:
            consecutive_known += 1
            if consecutive_known >= stop_after_known and known_ids:
                logger.info("Orders: hit %d known ids; stopping incremental sync", consecutive_known)
                break
            continue
        consecutive_known = 0
        _upsert_order(conn, item, synced_at)
        known_ids.add(order_id)
        upserted += 1

    return upserted


def _upsert_order(conn: sqlite3.Connection, item: dict[str, Any], synced_at: str) -> None:
    order = item.get("order") or item
    fill = item.get("fill") or {}
    inst = instrument_fields(order.get("instrument"))
    wallet = fill.get("walletImpact") or {}
    conn.execute(
        """
        INSERT INTO orders(
            id, side, status, ticker, isin, name, instrument_currency,
            order_currency, quantity, filled_quantity, filled_value, created_at,
            fill_id, fill_price, fill_quantity, filled_at, fill_type,
            trading_method, net_value, realised_pnl, fx_rate, wallet_currency,
            initiated_from, raw_json, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            side = excluded.side,
            status = excluded.status,
            ticker = excluded.ticker,
            isin = excluded.isin,
            name = excluded.name,
            instrument_currency = excluded.instrument_currency,
            order_currency = excluded.order_currency,
            quantity = excluded.quantity,
            filled_quantity = excluded.filled_quantity,
            filled_value = excluded.filled_value,
            created_at = excluded.created_at,
            fill_id = excluded.fill_id,
            fill_price = excluded.fill_price,
            fill_quantity = excluded.fill_quantity,
            filled_at = excluded.filled_at,
            fill_type = excluded.fill_type,
            trading_method = excluded.trading_method,
            net_value = excluded.net_value,
            realised_pnl = excluded.realised_pnl,
            fx_rate = excluded.fx_rate,
            wallet_currency = excluded.wallet_currency,
            initiated_from = excluded.initiated_from,
            raw_json = excluded.raw_json,
            synced_at = excluded.synced_at
        """,
        (
            order.get("id"),
            order.get("side"),
            order.get("status"),
            inst["ticker"] or order.get("ticker"),
            inst["isin"],
            inst["name"],
            inst["currency"],
            order.get("currency"),
            order.get("quantity"),
            # Value (amount) orders have no order-level quantity; use the fill's.
            order.get("filledQuantity")
            if order.get("filledQuantity") is not None
            else fill.get("quantity"),
            order.get("filledValue"),
            order.get("createdAt"),
            fill.get("id"),
            fill.get("price"),
            fill.get("quantity"),
            fill.get("filledAt"),
            fill.get("type"),
            fill.get("tradingMethod"),
            wallet.get("netValue"),
            wallet.get("realisedProfitLoss"),
            wallet.get("fxRate"),
            wallet.get("currency"),
            order.get("initiatedFrom"),
            dumps(item),
            synced_at,
        ),
    )


def _backfill_filled_quantity(conn: sqlite3.Connection) -> int:
    """Local-only repair for rows synced before filled_quantity fell back to fill.quantity."""
    cur = conn.execute(
        "UPDATE orders SET filled_quantity = fill_quantity "
        "WHERE filled_quantity IS NULL AND fill_quantity IS NOT NULL"
    )
    return cur.rowcount or 0


def _sync_dividends(
    conn: sqlite3.Connection,
    client: Trading212Client,
    known_refs: set[Any],
    synced_at: str,
) -> int:
    upserted = 0
    consecutive_known = 0
    stop_after_known = 50

    for item in client.iter_dividends():
        ref = item.get("reference")
        if not ref:
            continue
        if ref in known_refs:
            consecutive_known += 1
            if consecutive_known >= stop_after_known and known_refs:
                logger.info("Dividends: hit known refs; stopping incremental sync")
                break
            continue
        consecutive_known = 0
        inst = instrument_fields(item.get("instrument"))
        conn.execute(
            """
            INSERT INTO dividends(
                reference, ticker, isin, name, type, amount, amount_in_euro,
                currency, ticker_currency, gross_amount_per_share, quantity,
                paid_on, raw_json, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(reference) DO UPDATE SET
                ticker = excluded.ticker,
                isin = excluded.isin,
                name = excluded.name,
                type = excluded.type,
                amount = excluded.amount,
                amount_in_euro = excluded.amount_in_euro,
                currency = excluded.currency,
                ticker_currency = excluded.ticker_currency,
                gross_amount_per_share = excluded.gross_amount_per_share,
                quantity = excluded.quantity,
                paid_on = excluded.paid_on,
                raw_json = excluded.raw_json,
                synced_at = excluded.synced_at
            """,
            (
                ref,
                inst["ticker"] or item.get("ticker"),
                inst["isin"],
                inst["name"],
                item.get("type"),
                item.get("amount"),
                item.get("amountInEuro"),
                item.get("currency"),
                item.get("tickerCurrency") or inst["currency"],
                item.get("grossAmountPerShare"),
                item.get("quantity"),
                item.get("paidOn"),
                dumps(item),
                synced_at,
            ),
        )
        known_refs.add(ref)
        upserted += 1

    return upserted


def _sync_transactions(
    conn: sqlite3.Connection,
    client: Trading212Client,
    known_refs: set[Any],
    synced_at: str,
) -> int:
    upserted = 0
    consecutive_known = 0
    stop_after_known = 50

    for item in client.iter_transactions():
        ref = item.get("reference")
        if not ref:
            continue
        if ref in known_refs:
            consecutive_known += 1
            if consecutive_known >= stop_after_known and known_refs:
                logger.info("Transactions: hit known refs; stopping incremental sync")
                break
            continue
        consecutive_known = 0
        conn.execute(
            """
            INSERT INTO transactions(
                reference, type, amount, currency, date_time, raw_json, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(reference) DO UPDATE SET
                type = excluded.type,
                amount = excluded.amount,
                currency = excluded.currency,
                date_time = excluded.date_time,
                raw_json = excluded.raw_json,
                synced_at = excluded.synced_at
            """,
            (
                ref,
                item.get("type"),
                item.get("amount"),
                item.get("currency"),
                item.get("dateTime"),
                dumps(item),
                synced_at,
            ),
        )
        known_refs.add(ref)
        upserted += 1

    return upserted
