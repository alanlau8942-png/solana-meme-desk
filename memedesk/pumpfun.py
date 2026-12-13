from __future__ import annotations

import json
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE_URL = "https://frontend-api-v3.pump.fun"
USER_AGENT = "Cue-MemeDesk-Stage5/1.0 (read-only candidate identity lookup)"


class PumpFunClient:
    """Read-only lookup of Pump.fun's reported creator for an exact mint match."""

    def __init__(self, *, timeout_seconds: float = 8.0, opener: Callable[..., Any] = urlopen):
        self.timeout_seconds = timeout_seconds
        self.opener = opener

    def lookup_creator(self, mint: str) -> dict[str, Any]:
        if not isinstance(mint, str) or not mint.strip() or any(ch.isspace() for ch in mint):
            raise ValueError("mint must be a non-empty address without whitespace")
        query = urlencode({
            "searchTerm": mint,
            "offset": 0,
            "limit": 10,
            "includeNsfw": "true",
        })
        source_url = f"{BASE_URL}/coins/search-unrestricted?{query}"
        request = Request(
            source_url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            method="GET",
        )
        try:
            with self.opener(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except HTTPError as exc:
            status = int(exc.code)
            category = "rate_limit" if status == 429 else "endpoint_rejected" if status in {401, 403} else "transport_failure"
            return {
                "status": "error",
                "reason": f"Pump.fun creator lookup HTTP {status}",
                "reason_category": category,
                "source_url": source_url,
            }
        except (URLError, TimeoutError, OSError) as exc:
            return {
                "status": "error",
                "reason": f"Pump.fun creator lookup transport failure: {type(exc).__name__}",
                "reason_category": "transport_failure",
                "source_url": source_url,
            }

        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {
                "status": "error",
                "reason": "parse failure: Pump.fun creator lookup returned invalid JSON",
                "reason_category": "parse_failure",
                "source_url": source_url,
            }

        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict) and isinstance(payload.get("coins"), list):
            rows = payload["coins"]
        else:
            return {
                "status": "error",
                "reason": "parse failure: Pump.fun creator lookup response has no coin list",
                "reason_category": "parse_failure",
                "source_url": source_url,
            }

        coin = next((row for row in rows if isinstance(row, dict) and row.get("mint") == mint), None)
        if coin is None:
            return {
                "status": "not_found",
                "reason": "evidence insufficient: Pump.fun search returned no exact-mint record",
                "reason_category": "evidence_insufficient",
                "source_url": source_url,
            }
        creator = coin.get("creator")
        if not isinstance(creator, str) or not creator.strip():
            return {
                "status": "no_creator",
                "reason": "evidence insufficient: exact-mint Pump.fun record has no creator field",
                "reason_category": "evidence_insufficient",
                "source_url": source_url,
            }
        return {
            "status": "candidate",
            "candidate_address": creator,
            "confidence": "candidate",
            "source": "Pump.fun public coin search exact-mint record; platform-reported creator, not chain-confirmed deployer",
            "source_url": source_url,
            "mint": mint,
        }
