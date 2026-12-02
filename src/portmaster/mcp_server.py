"""Read-only MCP server for the Portmaster CLI.

Streamable HTTP on 127.0.0.1:8765/mcp. Each tool shells out to
``python -m portmaster.cli <command> --json`` and returns that JSON.
``pm sync`` and the hidden ``init-db`` command are not registered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

logger = logging.getLogger("portmaster.mcp")


def _configure_tool_log() -> None:
    """One plain line per tool call, so a long tailnet login is not wrapped."""
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)


_configure_tool_log()

BIND_HOST = "127.0.0.1"
BIND_PORT = 8765
MCP_PATH = "/mcp"
# Long enough for one EDGAR or Yahoo response, short enough that a stuck call ends.
CALL_TIMEOUT_SECONDS = 120

# Exact Host values. No port wildcards: tailscale serve presents the public
# host:port, and local clients present the loopback port this process binds.
ALLOWED_HOSTS = [
    "127.0.0.1:8765",
    "localhost:8765",
    "homeserver.grayling-amberjack.ts.net:9443",
]
ALLOWED_ORIGINS = [
    "http://127.0.0.1:8765",
    "http://localhost:8765",
    "https://homeserver.grayling-amberjack.ts.net:9443",
]

TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=list(ALLOWED_HOSTS),
    allowed_origins=list(ALLOWED_ORIGINS),
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_READ_ONLY_LIVE = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

mcp = MCPServer(
    "portmaster",
    instructions=(
        "Read-only view of Alejandro's portfolio. Snapshot tools read the local "
        "Trading 212 SQLite database. fundamentals, metric, income, balance, "
        "cashflow, and prices call SEC EDGAR or Yahoo. Nothing here can trade "
        "or write the database."
    ),
)


def _tailscale_login(headers: Mapping[str, str] | None) -> str | None:
    """Return Tailscale-User-Login if the proxy sent it."""
    if not headers:
        return None
    direct = headers.get("tailscale-user-login")
    if direct:
        return direct
    for key, value in headers.items():
        if key.lower() == "tailscale-user-login" and value:
            return value
    return None


def _log_call(command: str, headers: Mapping[str, str] | None) -> None:
    login = _tailscale_login(headers)
    if login:
        logger.info("tool %s Tailscale-User-Login=%s", command, login)
    else:
        logger.info("tool %s", command)


def _check_limit(limit: int) -> None:
    if limit < 1:
        raise ToolError("limit must be at least 1")


def _cli_env() -> dict[str, str]:
    """Child env for `pm --json`.

    Rich treats a set FORCE_COLOR as a request for ANSI, including the value
    ``0``. That paints ``--json`` and makes it unparsable. Drop it and set
    NO_COLOR so the child prints plain JSON.
    """
    env = os.environ.copy()
    env.pop("FORCE_COLOR", None)
    env["NO_COLOR"] = "1"
    return env


def _invoke(args: list[str]) -> str:
    """Run one read-only CLI command and return its --json stdout."""
    command = [sys.executable, "-m", "portmaster.cli", *args, "--json"]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT_SECONDS,
            check=False,
            env=_cli_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"{args[0]} timed out after {CALL_TIMEOUT_SECONDS}s") from exc

    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    if completed.returncode != 0:
        raise ToolError(stderr or stdout or f"{args[0]} failed")
    if not stdout:
        raise ToolError(f"{args[0]} returned no output")
    try:
        json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ToolError(f"{args[0]} returned invalid JSON") from exc
    return stdout


async def _call(ctx: Context, args: list[str]) -> str:
    headers = ctx.headers
    _log_call(args[0], headers)
    try:
        return await asyncio.to_thread(_invoke, args)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(str(exc) or f"{args[0]} failed") from exc


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def portfolio(ctx: Context) -> str:
    """Cash, totals, and all open positions from the latest snapshot."""
    return await _call(ctx, ["portfolio"])


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def status(ctx: Context) -> str:
    """Last sync run, account currency and value, and row counts."""
    return await _call(ctx, ["status"])


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def history(
    ctx: Context,
    range: str | None = None,
    ticker: str | None = None,
    since: str | None = None,
    limit: int = 200,
) -> str:
    """Historical orders from the snapshot.

    range is a lookback such as 30d, 6m, or 1y. since is an ISO date or
    datetime and overrides range. ticker filters one Trading 212 ticker.
    """
    _check_limit(limit)
    args = ["history", "--limit", str(limit)]
    if range:
        args.extend(["--range", range])
    if ticker:
        args.extend(["--ticker", ticker])
    if since:
        args.extend(["--since", since])
    return await _call(ctx, args)


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def dividends(
    ctx: Context,
    since: str | None = None,
    ticker: str | None = None,
    limit: int = 200,
) -> str:
    """Paid dividends from the snapshot. since is an ISO date lower bound."""
    _check_limit(limit)
    args = ["dividends", "--limit", str(limit)]
    if since:
        args.extend(["--since", since])
    if ticker:
        args.extend(["--ticker", ticker])
    return await _call(ctx, args)


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def txns(
    ctx: Context,
    since: str | None = None,
    limit: int = 200,
) -> str:
    """Cash movements (deposits, withdrawals, fees, interest). since is an ISO date."""
    _check_limit(limit)
    args = ["txns", "--limit", str(limit)]
    if since:
        args.extend(["--since", since])
    return await _call(ctx, args)


@mcp.tool(annotations=_READ_ONLY, structured_output=False)
async def sql(ctx: Context, query: str) -> str:
    """Run one read-only SELECT against the snapshot database."""
    return await _call(ctx, ["sql", query])


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def prices(
    ctx: Context,
    tickers: list[str],
    interval: str = "1d",
    period: str | None = None,
    fields: str = "ohlcv",
) -> str:
    """Live Yahoo prices. tickers are US/LSE symbols, T212 tickers, or GBPUSD.

    interval is a bar size such as 1d or 1wk. period is 1d, 5d, 1mo, 3mo,
    6mo, 1y, 2y, or 5y. fields is ohlcv or close.
    """
    if not tickers:
        raise ToolError("Provide at least one ticker.")
    args = ["prices", *tickers, "--interval", interval, "--fields", fields]
    if period:
        args.extend(["--period", period])
    return await _call(ctx, args)


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def fundamentals(ctx: Context, ticker: str) -> str:
    """Live SEC EDGAR KPI snapshot for one US ticker (latest 10-K and 10-Q)."""
    return await _call(ctx, ["fundamentals", ticker])


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def metric(
    ctx: Context,
    ticker: str,
    name: str,
    period: str = "quarter",
    limit: int = 20,
) -> str:
    """Live EDGAR time series for one concept.

    name is a concept or alias such as Revenue, net_income, or fcf.
    period is quarter, annual, ytd, or all.
    """
    _check_limit(limit)
    return await _call(
        ctx,
        ["metric", ticker, name, "--period", period, "--limit", str(limit)],
    )


async def _statement(ctx: Context, kind: str, ticker: str, form: str, limit: int) -> str:
    _check_limit(limit)
    return await _call(ctx, [kind, ticker, "--form", form, "--limit", str(limit)])


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def income(
    ctx: Context,
    ticker: str,
    form: str = "10-K",
    limit: int = 4,
) -> str:
    """Live standardized income statement. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "income", ticker, form, limit)


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def balance(
    ctx: Context,
    ticker: str,
    form: str = "10-K",
    limit: int = 4,
) -> str:
    """Live standardized balance sheet. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "balance", ticker, form, limit)


@mcp.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def cashflow(
    ctx: Context,
    ticker: str,
    form: str = "10-K",
    limit: int = 4,
) -> str:
    """Live standardized cash flow statement. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "cashflow", ticker, form, limit)


def main() -> None:
    mcp.run(
        transport="streamable-http",
        host=BIND_HOST,
        port=BIND_PORT,
        streamable_http_path=MCP_PATH,
        transport_security=TRANSPORT_SECURITY,
    )


if __name__ == "__main__":
    main()
