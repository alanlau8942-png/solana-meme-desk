from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


BASE_URL = "https://api.dexscreener.com"
USER_AGENT = "Cue-MemeDesk-Stage4/1.0 (paper-only observer)"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class MarketDataError(RuntimeError):
    def __init__(self, message: str, *, source_url: str, status_code: int | None = None):
        super().__init__(message)
        self.source_url = source_url
        self.status_code = status_code


@dataclass(frozen=True)
class FetchResult:
    source_url: str
    request_started_at_utc: str
    response_received_at_utc: str
    response_ms: float
    http_status: int
    pairs: list[dict[str, Any]]


@dataclass(frozen=True)
class _JsonResult:
    source_url: str
    request_started_at_utc: str
    response_received_at_utc: str
    response_ms: float
    http_status: int
    payload: Any


class DexScreenerClient:
    """Read-only adapter for DexScreener's unauthenticated public API."""

    def __init__(self, timeout_seconds: float = 12.0, max_retries: int = 2):
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    def search(self, query: str) -> FetchResult:
        if not query.strip():
            raise ValueError("query cannot be empty")
        return self._get(f"/latest/dex/search?{urlencode({'q': query.strip()})}")

    def token_pairs(self, mint: str) -> FetchResult:
        if not mint.strip() or any(ch.isspace() for ch in mint):
            raise ValueError("mint must be a non-empty address without whitespace")
        return self._get(f"/token-pairs/v1/solana/{quote(mint.strip(), safe='')}")

    def token_pairs_many(self, mints: list[str]) -> FetchResult:
        addresses = list(dict.fromkeys(mint.strip() for mint in mints if isinstance(mint, str) and mint.strip()))
        if not addresses or len(addresses) > 30 or any(any(ch.isspace() for ch in mint) for mint in addresses):
            raise ValueError("token_pairs_many requires 1–30 mint addresses without whitespace")
        address_path = quote(",".join(addresses), safe=",")
        return self._get(f"/tokens/v1/solana/{address_path}")

    def latest_token_profiles(self) -> FetchResult:
        return self._get("/token-profiles/latest/v1")

    def recent_token_profiles(self) -> FetchResult:
        return self._get("/token-profiles/recent-updates/v1")

    def latest_token_boosts(self) -> FetchResult:
        return self._get("/token-boosts/latest/v1")

    def top_token_boosts(self) -> FetchResult:
        return self._get("/token-boosts/top/v1")

    def _get(self, path: str) -> FetchResult:
        result = self._request_json(path)
        parsed = result.payload
        if isinstance(parsed, dict):
            items = parsed.get("pairs") or []
        elif isinstance(parsed, list):
            items = parsed
        else:
            items = []
        if not isinstance(items, list):
            items = []
        clean_items = [item for item in items if isinstance(item, dict)]
        return FetchResult(
            source_url=result.source_url,
            request_started_at_utc=result.request_started_at_utc,
            response_received_at_utc=result.response_received_at_utc,
            response_ms=result.response_ms,
            http_status=result.http_status,
            pairs=clean_items,
        )

    def _request_json(self, path: str) -> _JsonResult:
        source_url = BASE_URL + path
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            started_at = utc_now()
            started_clock = time.monotonic()
            request = Request(
                source_url,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                method="GET",
            )
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    raw = response.read()
                    status = int(response.status)
                received_at = utc_now()
                elapsed_ms = round((time.monotonic() - started_clock) * 1000, 3)
                try:
                    parsed = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise MarketDataError("DexScreener returned invalid JSON", source_url=source_url, status_code=status) from exc
                return _JsonResult(source_url, started_at, received_at, elapsed_ms, status, parsed)
            except HTTPError as exc:
                last_error = exc
                retryable = exc.code == 429 or 500 <= exc.code <= 599
                if not retryable or attempt >= self.max_retries:
                    raise MarketDataError(f"DexScreener HTTP {exc.code}", source_url=source_url, status_code=exc.code) from exc
                retry_after = exc.headers.get("Retry-After", "1")
                try:
                    delay = min(max(float(retry_after), 0.0), 2.0)
                except ValueError:
                    delay = 1.0
                time.sleep(delay if delay > 0 else min(0.25 * (attempt + 1), 1.0))
            except (URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    reason = getattr(exc, "reason", None)
                    detail = f": {reason}" if reason else ""
                    raise MarketDataError(f"DexScreener request failed: {type(exc).__name__}{detail}", source_url=source_url) from exc
                time.sleep(min(0.25 * (attempt + 1), 1.0))

        raise MarketDataError(
            f"DexScreener request failed: {type(last_error).__name__ if last_error else 'unknown'}",
            source_url=source_url,
        )
