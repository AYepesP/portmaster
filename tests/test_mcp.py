"""MCP server: tool surface, read-only SQL, fixture DB, and Host allowlist."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client
from starlette.testclient import TestClient

from portmaster.db import rw_connection
from portmaster.mcp_server import (
    ALLOWED_HOSTS,
    MCP_PATH,
    TRANSPORT_SECURITY,
    _tailscale_login,
    mcp,
)

EXPECTED_TOOLS = {
    "portfolio",
    "status",
    "history",
    "dividends",
    "txns",
    "sql",
    "prices",
    "fundamentals",
    "metric",
    "income",
    "balance",
    "cashflow",
}


def _http_app():
    return mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        transport_security=TRANSPORT_SECURITY,
        host="127.0.0.1",
    )


def _fixture_db(path: Path) -> None:
    with rw_connection(path) as conn:
        conn.execute(
            """
            INSERT INTO account_summary
                (id, currency, cash_available, total_value, synced_at)
            VALUES (1, 'GBP', 3.25, 10.5, '2026-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO positions
                (ticker, name, quantity, current_value, synced_at)
            VALUES ('AAA', 'Example', 2, 7.25, '2026-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO sync_runs
                (started_at, finished_at, status, positions_count)
            VALUES ('2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 'ok', 1)
            """
        )


def _cli_json(*args: str) -> str:
    env = os.environ.copy()
    env.pop("FORCE_COLOR", None)
    env["NO_COLOR"] = "1"
    completed = subprocess.run(
        [sys.executable, "-m", "portmaster.cli", *args, "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


async def _tools() -> set[str]:
    async with Client(mcp) as client:
        listed = await client.list_tools()
        return {tool.name for tool in listed.tools}


def test_tool_list_excludes_sync() -> None:
    import asyncio

    names = asyncio.run(_tools())
    assert names == EXPECTED_TOOLS
    assert "sync" not in names
    assert "init-db" not in names
    assert "init_db" not in names


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM positions",
        "INSERT INTO positions (ticker, quantity, synced_at) VALUES ('Z', 1, 'x')",
        "PRAGMA table_info(positions)",
        "UPDATE positions SET quantity = 0",
    ],
)
def test_sql_refuses_non_select(query: str) -> None:
    import asyncio

    async def call() -> str:
        async with Client(mcp) as client:
            result = await client.call_tool("sql", {"query": query})
            assert result.is_error
            return result.content[0].text

    text = asyncio.run(call())
    assert "SELECT" in text or "forbidden" in text.lower()


def test_status_and_sql_against_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    monkeypatch.setenv("PM_DB_PATH", str(db_path))
    # A set FORCE_COLOR, even "0", makes Rich emit ANSI around --json.
    monkeypatch.setenv("FORCE_COLOR", "0")
    monkeypatch.setenv("NO_COLOR", "1")

    async def call(name: str, arguments: dict) -> str:
        async with Client(mcp) as client:
            result = await client.call_tool(name, arguments)
            assert not result.is_error, result.content
            return result.content[0].text.strip()

    status_text = asyncio.run(call("status", {}))
    assert status_text == _cli_json("status")
    status = json.loads(status_text)
    assert status["currency"] == "GBP"
    assert status["total_value"] == 10.5
    assert status["counts"]["positions"] == 1
    assert status["last_sync"]["status"] == "ok"

    sql_text = asyncio.run(
        call("sql", {"query": "SELECT ticker, name FROM positions ORDER BY ticker"})
    )
    assert sql_text == _cli_json("sql", "SELECT ticker, name FROM positions ORDER BY ticker")
    body = json.loads(sql_text)
    assert body["rows"] == [{"ticker": "AAA", "name": "Example"}]


def test_disallowed_host_is_rejected() -> None:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(_http_app()) as client:
        rejected = client.post(
            MCP_PATH,
            headers={**headers, "Host": "evil.example"},
            content=b"{}",
        )
        assert rejected.status_code == 421
        assert "Invalid Host" in rejected.text

        other_port = client.post(
            MCP_PATH,
            headers={**headers, "Host": "127.0.0.1:9999"},
            content=b"{}",
        )
        assert other_port.status_code == 421

        for host in ALLOWED_HOSTS:
            allowed = client.post(
                MCP_PATH,
                headers={**headers, "Host": host},
                content=b"{}",
            )
            assert allowed.status_code != 421, host

        bad_origin = client.post(
            MCP_PATH,
            headers={
                **headers,
                "Host": ALLOWED_HOSTS[0],
                "Origin": "https://evil.example",
            },
            content=b"{}",
        )
        assert bad_origin.status_code == 403


def test_tailscale_login_header() -> None:
    assert _tailscale_login(None) is None
    assert _tailscale_login({}) is None
    assert _tailscale_login({"Tailscale-User-Login": "alejandro@tailnet"}) == (
        "alejandro@tailnet"
    )
    assert _tailscale_login({"tailscale-user-login": "a@b"}) == "a@b"
