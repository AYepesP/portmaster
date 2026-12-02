"""Load configuration from environment / .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PACKAGE_ROOT / "data" / "portmaster.db"
DEFAULT_ENV_FILE = PACKAGE_ROOT / ".env"

BASE_URLS = {
    "live": "https://live.trading212.com",
    "demo": "https://demo.trading212.com",
}


DEFAULT_EDGAR_IDENTITY = "Portmaster/0.1 homeserver@localhost"


@dataclass(frozen=True)
class Config:
    api_key: str
    api_secret: str
    env: str
    db_path: Path
    base_url: str
    edgar_identity: str

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)


def load_config(env_file: Path | None = None) -> Config:
    """Load config. Missing credentials are allowed for read-only CLI commands.

    The MCP child sets PM_MCP. It must not read `.env`, or the T212 keys the
    server stripped out of the environment would be loaded again.
    """
    if not os.getenv("PM_MCP"):
        path = env_file or DEFAULT_ENV_FILE
        if path.is_file():
            load_dotenv(path)
        else:
            load_dotenv()

    env = (os.getenv("T212_ENV") or "live").strip().lower()
    if env not in BASE_URLS:
        raise ValueError(f"T212_ENV must be one of {sorted(BASE_URLS)}, got {env!r}")

    db_raw = os.getenv("PM_DB_PATH") or str(DEFAULT_DB_PATH)
    edgar_identity = (
        os.getenv("EDGAR_IDENTITY") or DEFAULT_EDGAR_IDENTITY
    ).strip()
    return Config(
        api_key=(os.getenv("T212_API_KEY") or "").strip(),
        api_secret=(os.getenv("T212_API_SECRET") or "").strip(),
        env=env,
        db_path=Path(db_raw).expanduser().resolve(),
        base_url=BASE_URLS[env],
        edgar_identity=edgar_identity,
    )
