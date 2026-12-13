from __future__ import annotations

from datetime import datetime, timezone
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from typing import Any


BASE_URL = "https://api.jup.ag/swap/v2/order"


class JupiterQuoteError(ValueError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fetch_quote(input_mint: str, output_mint: str, amount: int, *, timeout_seconds: float = 15.0) -> dict[str, Any]:
    """Fetch a read-only Jupiter Swap API v2 quote; never requests or returns a transaction."""
    if not input_mint or not output_mint or input_mint == output_mint:
        raise JupiterQuoteError("input and output mints must be distinct non-empty addresses")
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise JupiterQuoteError("amount must be a positive integer in the input mint's smallest unit")
    query = urlencode({"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount)})
    request = Request(
        f"{BASE_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": "meme-desk-paper-only/1.0"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            status = response.status
            body = response.read()
    except HTTPError as exc:
        detail = exc.read(500).decode("utf-8", errors="replace")
        raise JupiterQuoteError(f"Jupiter quote request failed with HTTP {exc.code}: {detail}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise JupiterQuoteError(f"Jupiter quote request failed: {exc}") from exc
    if status != 200:
        raise JupiterQuoteError(f"Jupiter quote request failed with HTTP {status}")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JupiterQuoteError("Jupiter returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise JupiterQuoteError("Jupiter quote response must be an object")
    if payload.get("transaction") not in (None, ""):
        raise JupiterQuoteError("unexpected transaction data in quote-only response; refusing to expose it")
    if payload.get("taker") not in (None, ""):
        raise JupiterQuoteError("unexpected taker in quote-only response")
    if payload.get("inputMint") != input_mint or payload.get("outputMint") != output_mint:
        raise JupiterQuoteError("Jupiter quote mint direction does not match the request")
    if str(payload.get("inAmount")) != str(amount):
        raise JupiterQuoteError("Jupiter quote input amount does not match the request")
    try:
        out_amount = int(str(payload.get("outAmount")))
    except (TypeError, ValueError) as exc:
        raise JupiterQuoteError("Jupiter quote has no valid outAmount") from exc
    if out_amount <= 0:
        raise JupiterQuoteError("Jupiter quote outAmount must be positive")
    return {
        "provider": "Jupiter",
        "endpoint": "GET /swap/v2/order (quote-only; no taker)",
        "retrieved_at_utc": _utc_now(),
        "http_status": status,
        "request": {"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount), "taker": None},
        "response": payload,
        "data_classification": "PUBLIC_JUPITER_QUOTE_NOT_FILL",
        "transaction_requested": False,
        "execution_enabled": False,
    }
