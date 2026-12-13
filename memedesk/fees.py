from __future__ import annotations

import json
import math
from statistics import median
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import Settings


SOLANA_MAINNET_RPC = "https://api.mainnet-beta.solana.com"
MICRO_LAMPORTS_PER_LAMPORT = 1_000_000


def estimate_priority_fee_from_samples(
    samples: list[dict[str, Any]],
    *,
    compute_unit_limit: int,
    fallback_lamports_per_signature: int,
) -> dict[str, Any]:
    """Convert the median recent micro-lamports/CU sample to lamports per signature."""
    values: list[int] = []
    for item in samples:
        value = item.get("prioritizationFee") if isinstance(item, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            values.append(value)
    if values:
        median_micro_lamports = median(values)
        estimated = math.ceil(median_micro_lamports * compute_unit_limit / MICRO_LAMPORTS_PER_LAMPORT)
        return {
            "lamports_per_signature": estimated,
            "basis": "solana_rpc_recent_samples_median",
            "sample_count": len(values),
            "median_micro_lamports_per_compute_unit": median_micro_lamports,
            "compute_unit_limit_assumption": compute_unit_limit,
            "source": "getRecentPrioritizationFees",
            "assumption": "RPC returns micro-lamports/CU; converted with the configured CU limit.",
        }
    return {
        "lamports_per_signature": fallback_lamports_per_signature,
        "basis": "fixed_assumption_fallback",
        "sample_count": 0,
        "median_micro_lamports_per_compute_unit": None,
        "compute_unit_limit_assumption": compute_unit_limit,
        "source": "local configuration",
        "assumption": "RPC returned no usable samples; configured fixed fallback was applied.",
    }


def estimate_priority_fee(settings: Settings | None = None, *, timeout_seconds: float = 8.0) -> dict[str, Any]:
    settings = settings or Settings()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getRecentPrioritizationFees", "params": []}).encode("utf-8")
    request = Request(
        SOLANA_MAINNET_RPC,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "meme-desk-paper-only/1.0"},
        method="POST",
    )
    samples: list[dict[str, Any]] = []
    failure: str | None = None
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            data = json.loads(response.read())
        if isinstance(data, dict) and isinstance(data.get("result"), list):
            samples = data["result"]
        else:
            failure = "RPC response did not contain a result array"
    except HTTPError as exc:
        failure = f"HTTP {exc.code}"
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        failure = type(exc).__name__

    result = estimate_priority_fee_from_samples(
        samples,
        compute_unit_limit=settings.paper_priority_fee_compute_unit_limit,
        fallback_lamports_per_signature=settings.paper_priority_fee_fallback_lamports_per_signature,
    )
    result["rpc_url"] = SOLANA_MAINNET_RPC
    if failure:
        result["rpc_failure"] = failure
    return result
