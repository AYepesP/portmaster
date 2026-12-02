"""Trading 212 HTTP client with pagination and rate-limit backoff."""

from __future__ import annotations

import logging
import time
from typing import Any, Iterator
from urllib.parse import urljoin

import httpx

logger = logging.getLogger(__name__)


class Trading212Error(RuntimeError):
    """Raised when the Trading 212 API returns an error."""


class Trading212Client:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str,
        *,
        timeout: float = 30.0,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("T212_API_KEY and T212_API_SECRET are required for sync")
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            auth=(api_key, api_secret),
            timeout=timeout,
            headers={"Accept": "application/json"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Trading212Client:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Perform a request, sleeping when rate-limited."""
        for attempt in range(8):
            response = self._client.request(method, path, **kwargs)
            remaining = response.headers.get("x-ratelimit-remaining")
            reset = response.headers.get("x-ratelimit-reset")

            if response.status_code == 429:
                wait = self._wait_seconds(reset, fallback=5.0 * (attempt + 1))
                logger.warning(
                    "HTTP 429 on %s %s; sleeping %.1fs (attempt %d)",
                    method,
                    path,
                    wait,
                    attempt + 1,
                )
                time.sleep(wait)
                continue

            if response.status_code >= 400:
                raise Trading212Error(
                    f"{method} {path} failed: {response.status_code} {response.text[:500]}"
                )

            # Proactively pace if we are about to exhaust the bucket
            if remaining is not None and remaining.isdigit() and int(remaining) <= 1:
                wait = self._wait_seconds(reset, fallback=1.0)
                if wait > 0:
                    logger.debug("Near rate limit; sleeping %.1fs", wait)
                    time.sleep(min(wait, 60.0))

            return response

        raise Trading212Error(f"Exceeded retries for {method} {path}")

    @staticmethod
    def _wait_seconds(reset_header: str | None, *, fallback: float) -> float:
        if not reset_header:
            return fallback
        try:
            reset_ts = float(reset_header)
            # Headers are Unix epoch seconds
            if reset_ts > 1_000_000_000:
                return max(fallback, reset_ts - time.time() + 0.25)
            return max(fallback, reset_ts)
        except ValueError:
            return fallback

    def get_json(self, path: str, **params: Any) -> Any:
        response = self._request("GET", path, params={k: v for k, v in params.items() if v is not None})
        return response.json()

    def get_account_summary(self) -> dict[str, Any]:
        return self.get_json("/api/v0/equity/account/summary")

    def get_positions(self, ticker: str | None = None) -> list[dict[str, Any]]:
        data = self.get_json("/api/v0/equity/positions", ticker=ticker)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and "items" in data:
            return list(data["items"])
        raise Trading212Error(f"Unexpected positions payload type: {type(data)}")

    def iter_paginated(
        self,
        path: str,
        *,
        limit: int = 50,
        extra_params: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield items from a cursor-paginated endpoint."""
        params: dict[str, Any] = {"limit": limit}
        if extra_params:
            params.update(extra_params)

        next_path: str | None = path
        first = True
        while next_path:
            if first:
                payload = self.get_json(next_path, **params)
                first = False
            else:
                # nextPagePath is a full path including query string
                if next_path.startswith("http"):
                    # Absolute URL — strip to path+query relative to host
                    next_path = next_path.replace(self.base_url, "", 1)
                payload = self._request("GET", next_path).json()

            items = payload.get("items") or []
            for item in items:
                yield item

            next_page = payload.get("nextPagePath")
            if not next_page:
                break
            next_path = next_page

    def iter_orders(self, *, ticker: str | None = None) -> Iterator[dict[str, Any]]:
        extra = {"ticker": ticker} if ticker else None
        yield from self.iter_paginated(
            "/api/v0/equity/history/orders", extra_params=extra
        )

    def iter_dividends(self, *, ticker: str | None = None) -> Iterator[dict[str, Any]]:
        extra = {"ticker": ticker} if ticker else None
        yield from self.iter_paginated(
            "/api/v0/equity/history/dividends", extra_params=extra
        )

    def iter_transactions(self, *, since: str | None = None) -> Iterator[dict[str, Any]]:
        extra = {"time": since} if since else None
        yield from self.iter_paginated(
            "/api/v0/equity/history/transactions", extra_params=extra
        )


def resolve_next_url(base_url: str, next_page_path: str) -> str:
    """Join base URL with nextPagePath (unused helper kept for tests)."""
    return urljoin(base_url.rstrip("/") + "/", next_page_path.lstrip("/"))
