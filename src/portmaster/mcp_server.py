"""Read-only MCP server for the Portmaster CLI.

Streamable HTTP on 127.0.0.1:8765/mcp. Each tool shells out to
``python -m portmaster.cli <command> --json`` and returns that JSON.
``pm sync`` is not registered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
from collections.abc import Mapping
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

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
PUBLIC_HOST = "homeserver.grayling-amberjack.ts.net"
PUBLIC_PORT = 9443
MCP_PATH = "/mcp"
CALL_TIMEOUT_SECONDS = 120
SQL_TIMEOUT_SECONDS = 45
MAX_STDOUT_BYTES = 1_000_000
MAX_ERROR_CHARS = 300
MAX_LIMIT = 1000
MAX_TICKERS = 20
# Hyphen is allowed in the body (NOW-US) but not as the first character,
# so a value cannot be parsed as a CLI flag.
_TICKER = re.compile(r"^[A-Za-z0-9.^=_][A-Za-z0-9.^=_-]*$")
_ENV_KEYS = ("PATH", "HOME", "PM_DB_PATH", "EDGAR_IDENTITY")
_SLOTS = threading.Semaphore(3)

Limit = Annotated[int, Field(ge=1, le=MAX_LIMIT)]
PriceInterval = Literal[
    "1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d", "5d", "1wk", "1mo", "3mo"
]
PricePeriod = Literal["1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y"]
PriceFields = Literal["ohlcv", "close"]
MetricPeriod = Literal["quarter", "annual", "ytd", "all"]
StatementForm = Literal["10-K", "10-Q", "all"]

ALLOWED_HOSTS = [
    f"127.0.0.1:{BIND_PORT}",
    f"localhost:{BIND_PORT}",
    f"{PUBLIC_HOST}:{PUBLIC_PORT}",
]
ALLOWED_ORIGINS = [
    f"http://127.0.0.1:{BIND_PORT}",
    f"http://localhost:{BIND_PORT}",
    f"https://{PUBLIC_HOST}:{PUBLIC_PORT}",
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

server = MCPServer(
    "portmaster",
    instructions=(
        "Read-only view of a Trading 212 snapshot plus live SEC EDGAR and Yahoo. "
        "Nothing here can trade or write the database."
    ),
)


def _tailscale_login(headers: Mapping[str, str] | None) -> str | None:
    """ASGI lowercases header names, so one lookup is enough."""
    if not headers:
        return None
    return headers.get("tailscale-user-login") or None


def _log_call(command: str, headers: Mapping[str, str] | None, args: list[str]) -> None:
    shown = " ".join(args)
    if len(shown) > 2000:
        shown = shown[:2000] + "…"
    logger.info(
        "tool %s args=%s Tailscale-User-Login=%s",
        command,
        shown,
        _tailscale_login(headers) or "-",
    )


def _check_limit(limit: int) -> None:
    if limit < 1 or limit > MAX_LIMIT:
        raise ToolError(f"limit must be between 1 and {MAX_LIMIT}")


def _check_ticker(ticker: str) -> None:
    if _TICKER.fullmatch(ticker) is None:
        raise ToolError(f"invalid ticker {ticker!r}")


def _cli_env() -> dict[str, str]:
    """Only the variables a read-only command needs. T212 keys stay out."""
    env = {key: os.environ[key] for key in _ENV_KEYS if os.environ.get(key)}
    env["NO_COLOR"] = "1"
    # Tells load_config not to read .env back into this process.
    env["PM_MCP"] = "1"
    return env


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    line = lines[-1]
    if len(line) > MAX_ERROR_CHARS:
        return line[:MAX_ERROR_CHARS]
    return line


def _invoke(args: list[str], timeout: float) -> str:
    """Run one read-only CLI command and return its --json stdout."""
    with _SLOTS:
        return _invoke_unlocked(args, timeout)


def _invoke_unlocked(args: list[str], timeout: float) -> str:
    command = [sys.executable, "-m", "portmaster.cli", *args, "--json"]
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_cli_env(),
    )
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    overflow = False
    timed_out = False

    def _read_stdout() -> None:
        nonlocal overflow
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    return
                if len(stdout_buf) <= MAX_STDOUT_BYTES:
                    stdout_buf.extend(chunk)
                if len(stdout_buf) > MAX_STDOUT_BYTES:
                    overflow = True
                    proc.kill()
                    return
        except OSError:
            return

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    return
                if len(stderr_buf) < 65536:
                    stderr_buf.extend(chunk)
        except OSError:
            return

    out_thread = threading.Thread(target=_read_stdout)
    err_thread = threading.Thread(target=_read_stderr)
    out_thread.start()
    err_thread.start()
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        out_thread.join()
        err_thread.join()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    stderr_text = stderr_buf.decode(errors="replace")
    if timed_out:
        logger.error("tool %s timed out: %s", args[0], stderr_text)
        raise ToolError(f"{args[0]} timed out after {timeout:.0f}s")
    if overflow:
        logger.error("tool %s stdout exceeded %s bytes", args[0], MAX_STDOUT_BYTES)
        raise ToolError(f"{args[0]} output exceeded 1MB")

    text = stdout_buf.decode(errors="replace").strip()
    if proc.returncode != 0:
        detail = stderr_text or text
        logger.error("tool %s failed: %s", args[0], detail)
        raise ToolError(_last_line(detail) or f"{args[0]} failed")
    if not text:
        raise ToolError(f"{args[0]} returned no output")
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError(f"{args[0]} returned invalid JSON") from exc
    return text


async def _call(
    ctx: Context,
    args: list[str],
    *,
    timeout: float = CALL_TIMEOUT_SECONDS,
) -> str:
    _log_call(args[0], ctx.headers, args)
    return await asyncio.to_thread(_invoke, args, timeout)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def portfolio(ctx: Context) -> str:
    """Cash, totals, and all open positions from the latest snapshot."""
    return await _call(ctx, ["portfolio"])


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def status(ctx: Context) -> str:
    """Last sync run, account currency and value, and row counts."""
    return await _call(ctx, ["status"])


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def history(
    ctx: Context,
    lookback: str | None = None,
    ticker: str | None = None,
    since: str | None = None,
    limit: Limit = 200,
) -> str:
    """Historical orders from the snapshot.

    lookback is a window such as 30d, 6m, or 1y (the CLI's --range).
    since is an ISO date or datetime and overrides lookback.
    ticker filters one Trading 212 ticker.
    """
    _check_limit(limit)
    args = ["history", "--limit", str(limit)]
    if lookback:
        args.extend(["--range", lookback])
    if ticker:
        _check_ticker(ticker)
        args.extend(["--ticker", ticker])
    if since:
        args.extend(["--since", since])
    return await _call(ctx, args)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def dividends(
    ctx: Context,
    since: str | None = None,
    ticker: str | None = None,
    limit: Limit = 200,
) -> str:
    """Paid dividends from the snapshot. since is an ISO date lower bound."""
    _check_limit(limit)
    args = ["dividends", "--limit", str(limit)]
    if since:
        args.extend(["--since", since])
    if ticker:
        _check_ticker(ticker)
        args.extend(["--ticker", ticker])
    return await _call(ctx, args)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def txns(
    ctx: Context,
    since: str | None = None,
    limit: Limit = 200,
) -> str:
    """Cash movements (deposits, withdrawals, fees, interest). since is an ISO date."""
    _check_limit(limit)
    args = ["txns", "--limit", str(limit)]
    if since:
        args.extend(["--since", since])
    return await _call(ctx, args)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def sql(ctx: Context, query: str) -> str:
    """Run one read-only SELECT against the snapshot database."""
    return await _call(ctx, ["sql", query], timeout=SQL_TIMEOUT_SECONDS)


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def prices(
    ctx: Context,
    tickers: list[str],
    interval: PriceInterval = "1d",
    period: PricePeriod | None = None,
    fields: PriceFields = "ohlcv",
) -> str:
    """Live Yahoo prices. tickers are US/LSE symbols, T212 tickers, or GBPUSD.

    interval is the bar size. period is 1d through 5y. fields is ohlcv or close.
    """
    if not tickers or len(tickers) > MAX_TICKERS:
        raise ToolError(f"Provide 1 to {MAX_TICKERS} tickers.")
    for ticker in tickers:
        _check_ticker(ticker)
    args = ["prices", *tickers, "--interval", interval, "--fields", fields]
    if period:
        args.extend(["--period", period])
    return await _call(ctx, args)


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def fundamentals(ctx: Context, ticker: str) -> str:
    """Live SEC EDGAR KPI snapshot for one US ticker (latest 10-K and 10-Q)."""
    _check_ticker(ticker)
    return await _call(ctx, ["fundamentals", ticker])


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def metric(
    ctx: Context,
    ticker: str,
    name: str,
    period: MetricPeriod = "quarter",
    limit: Limit = 20,
) -> str:
    """Live EDGAR time series for one concept.

    name is a concept or alias such as Revenue, net_income, or fcf.
    period is quarter, annual, ytd, or all.
    """
    _check_limit(limit)
    _check_ticker(ticker)
    if name.startswith("-"):
        raise ToolError(f"invalid concept {name!r}")
    return await _call(
        ctx,
        ["metric", ticker, name, "--period", period, "--limit", str(limit)],
    )


async def _statement(
    ctx: Context,
    kind: str,
    ticker: str,
    form: str,
    limit: int,
) -> str:
    _check_limit(limit)
    _check_ticker(ticker)
    return await _call(ctx, [kind, ticker, "--form", form, "--limit", str(limit)])


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def income(
    ctx: Context,
    ticker: str,
    form: StatementForm = "10-K",
    limit: Limit = 4,
) -> str:
    """Live standardized income statement. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "income", ticker, form, limit)


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def balance(
    ctx: Context,
    ticker: str,
    form: StatementForm = "10-K",
    limit: Limit = 4,
) -> str:
    """Live standardized balance sheet. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "balance", ticker, form, limit)


@server.tool(annotations=_READ_ONLY_LIVE, structured_output=False)
async def cashflow(
    ctx: Context,
    ticker: str,
    form: StatementForm = "10-K",
    limit: Limit = 4,
) -> str:
    """Live standardized cash flow statement. form is 10-K, 10-Q, or all."""
    return await _statement(ctx, "cashflow", ticker, form, limit)


def main() -> None:
    server.run(
        transport="streamable-http",
        host=BIND_HOST,
        port=BIND_PORT,
        streamable_http_path=MCP_PATH,
        transport_security=TRANSPORT_SECURITY,
    )


if __name__ == "__main__":
    main()
