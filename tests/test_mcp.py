"""MCP server: tool surface, secrets, limits, fixture DB, and Host allowlist."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from portmaster.db import ro_connection, rw_connection
from portmaster.mcp_server import (
    ALLOWED_HOSTS,
    MCP_PATH,
    TRANSPORT_SECURITY,
    _cli_env,
    _invoke,
    _tailscale_login,
    server,
)

FAKE_KEY = "fake-key-SHOULD-NOT-LEAK"
FAKE_SECRET = "fake-secret-SHOULD-NOT-LEAK"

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

REFUSED_SQL = [
    "DELETE FROM positions",
    "INSERT INTO positions (ticker, quantity, synced_at) VALUES ('Z', 1, 'x')",
    "UPDATE positions SET quantity = 0",
    "PRAGMA table_info(positions)",
    "ATTACH DATABASE ':memory:' AS other",
    "VACUUM INTO '/tmp/portmaster-vacuum-out.db'",
    "SELECT 1; DROP TABLE positions",
    "WITH x AS (DELETE FROM positions RETURNING ticker) SELECT * FROM x",
    "SELECT load_extension('x')",
]


def _http_app():
    return server.streamable_http_app(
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
            VALUES ('AAA', 'Create Co', 2, 7.25, '2026-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO sync_runs
                (started_at, finished_at, status, positions_count)
            VALUES ('2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 'ok', 1)
            """
        )


def _use_db(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("PM_DB_PATH", str(path))
    monkeypatch.setenv("T212_API_KEY", FAKE_KEY)
    monkeypatch.setenv("T212_API_SECRET", FAKE_SECRET)
    monkeypatch.setenv("FORCE_COLOR", "0")


def _cli_json(*args: str) -> str:
    env = _cli_env()
    completed = subprocess.run(
        [sys.executable, "-m", "portmaster.cli", *args, "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def test_tool_list_excludes_sync() -> None:
    async def _tools() -> set[str]:
        async with Client(server) as client:
            listed = await client.list_tools()
            return {tool.name for tool in listed.tools}

    names = asyncio.run(_tools())
    assert names == EXPECTED_TOOLS
    assert "sync" not in names


def test_cli_env_drops_t212_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T212_API_KEY", FAKE_KEY)
    monkeypatch.setenv("T212_API_SECRET", FAKE_SECRET)
    monkeypatch.setenv("PM_DB_PATH", "/tmp/portmaster.db")
    monkeypatch.setenv("EDGAR_IDENTITY", "Portmaster/0.1 t@example.com")
    env = _cli_env()
    blob = " ".join(env.values())
    assert FAKE_KEY not in blob
    assert FAKE_SECRET not in blob
    assert "T212_API_KEY" not in env
    assert "T212_API_SECRET" not in env
    assert env["NO_COLOR"] == "1"
    assert env["PM_DB_PATH"] == "/tmp/portmaster.db"


def test_cli_stderr_omits_secrets_when_keys_are_loaded(tmp_path: Path) -> None:
    """Keys are in the CLI process. A pretty traceback would print them."""
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    env = os.environ.copy()
    env["T212_API_KEY"] = FAKE_KEY
    env["T212_API_SECRET"] = FAKE_SECRET
    env["PM_DB_PATH"] = str(db_path)
    env.pop("PM_MCP", None)
    env.pop("FORCE_COLOR", None)
    env["NO_COLOR"] = "1"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "portmaster.cli",
            "history",
            "--limit",
            str(10**20),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert completed.returncode != 0
    combined = completed.stderr + completed.stdout
    assert FAKE_KEY not in combined
    assert FAKE_SECRET not in combined


def test_mcp_child_does_not_reload_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\n")
    monkeypatch.setattr("portmaster.config.DEFAULT_ENV_FILE", env_file)
    monkeypatch.delenv("T212_API_KEY", raising=False)
    monkeypatch.delenv("T212_API_SECRET", raising=False)
    monkeypatch.setenv("PM_MCP", "1")
    from portmaster.config import load_config

    hidden = load_config()
    assert hidden.api_key == ""
    assert hidden.api_secret == ""

    monkeypatch.delenv("PM_MCP")
    loaded = load_config()
    assert loaded.api_key == FAKE_KEY
    assert loaded.api_secret == FAKE_SECRET


@pytest.mark.parametrize("query", REFUSED_SQL)
def test_sql_refuses_writes(
    query: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    _use_db(monkeypatch, db_path)

    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool("sql", {"query": query})
            assert result.is_error
            return result.content[0].text

    text = asyncio.run(call())
    assert FAKE_KEY not in text
    assert FAKE_SECRET not in text
    with ro_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    assert count == 1


def test_sql_allows_read_only_expressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    _use_db(monkeypatch, db_path)
    query = (
        "WITH c AS (SELECT name FROM positions) "
        "SELECT replace(name, 'C', 'X') AS name FROM c WHERE name LIKE '%Create%'"
    )

    async def call() -> dict:
        async with Client(server) as client:
            result = await client.call_tool("sql", {"query": query})
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

    body = asyncio.run(call())
    assert body["rows"] == [{"name": "Xreate Xo"}]
    assert body["truncated"] is False


def test_sql_row_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    with rw_connection(db_path) as conn:
        for i in range(6):
            conn.execute(
                "INSERT INTO positions (ticker, quantity, synced_at) VALUES (?, 1, 't')",
                (f"T{i}",),
            )
    _use_db(monkeypatch, db_path)
    query = (
        "SELECT a.ticker FROM positions AS a, positions AS b, "
        "positions AS c, positions AS d"
    )

    async def call() -> dict:
        async with Client(server) as client:
            result = await client.call_tool("sql", {"query": query})
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

    body = asyncio.run(call())
    assert body["count"] == 1000
    assert body["truncated"] is True
    assert len(body["rows"]) == 1000


def test_sql_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    _use_db(monkeypatch, db_path)
    query = (
        "WITH RECURSIVE c(x) AS ("
        "SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < 4000"
        ") SELECT count(*) FROM c AS a, c AS b, c AS c"
    )
    with pytest.raises(ToolError) as caught:
        _invoke(["sql", query], 30)
    assert "interrupt" in str(caught.value).lower()


def test_sql_length_limit_stops_zeroblob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    _use_db(monkeypatch, db_path)
    with pytest.raises(ToolError) as caught:
        _invoke(["sql", "SELECT hex(zeroblob(20000000))"], 30)
    text = str(caught.value)
    assert "1MB" not in text
    assert "SQL error" in text


def test_status_and_sql_against_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    _use_db(monkeypatch, db_path)

    async def call(name: str, arguments: dict) -> str:
        async with Client(server) as client:
            result = await client.call_tool(name, arguments)
            assert not result.is_error, result.content
            return result.content[0].text.strip()

    status_text = asyncio.run(call("status", {}))
    assert status_text == _cli_json("status")
    status = json.loads(status_text)
    assert status["currency"] == "GBP"
    assert status["total_value"] == 10.5
    assert status["counts"]["positions"] == 1
    assert FAKE_KEY not in status_text

    sql_text = asyncio.run(
        call("sql", {"query": "SELECT ticker, name FROM positions ORDER BY ticker"})
    )
    assert sql_text == _cli_json("sql", "SELECT ticker, name FROM positions ORDER BY ticker")
    body = json.loads(sql_text)
    assert body["rows"] == [{"ticker": "AAA", "name": "Create Co"}]
    assert body["truncated"] is False


def test_read_during_uncommitted_write(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "portmaster.db"
    _fixture_db(db_path)
    writer = sqlite3.connect(db_path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO positions (ticker, quantity, synced_at) VALUES ('NEW', 9, 't')"
    )
    try:
        with ro_connection(db_path) as conn:
            tickers = [row["ticker"] for row in conn.execute("SELECT ticker FROM positions")]
            total = conn.execute("SELECT total_value FROM account_summary").fetchone()[0]
        assert tickers == ["AAA"]
        assert total == 10.5
        assert (db_path.parent / f"{db_path.name}-wal").exists() or (
            db_path.parent / f"{db_path.name}-shm"
        ).exists()
    finally:
        writer.rollback()
        writer.close()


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
    assert _tailscale_login({"tailscale-user-login": "a@b"}) == "a@b"


def test_ticker_cannot_be_a_flag() -> None:
    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool("prices", {"tickers": ["-n"]})
            assert result.is_error
            return result.content[0].text

    text = asyncio.run(call())
    assert "invalid ticker" in text
