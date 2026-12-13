from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Settings


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def research_candidate(
    signal: dict[str, Any],
    observation: dict[str, Any],
    *,
    settings: Settings | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """RESEARCHER's bounded output. It may propose a thesis, never approve a plan."""
    settings = settings or Settings()
    settings.validate()
    now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    observed_at = _parse_utc(str(observation.get("observed_at_utc") or signal.get("observed_at_utc") or ""))
    age_seconds = max(0.0, (now - observed_at).total_seconds())

    identity_matches = (
        signal.get("chain_id") == observation.get("chain_id")
        and signal.get("mint") == observation.get("mint")
        and signal.get("pool_address") == observation.get("pool_address")
    )
    changes = signal.get("actual_changes") if isinstance(signal.get("actual_changes"), dict) else {}
    swap_delta = changes.get("m5_swaps")
    current_price = observation.get("price_usd")
    price = None
    try:
        price = float(current_price) if current_price is not None else None
    except (TypeError, ValueError):
        price = None
    stop_price = round(price * 0.95, 12) if price is not None and price > 0 else None
    expiry = (observed_at + timedelta(minutes=15)).isoformat(timespec="seconds").replace("+00:00", "Z")

    missing: list[str] = []
    if not identity_matches:
        missing.append("candidate and observation chain/mint/pool identity do not match")
    if observation.get("quote_mint") != settings.quote_asset_mint:
        missing.append("observed pool quote mint differs from configured USDC quote asset")
    if observation.get("provider_updated_at_utc") is None:
        missing.append("provider-side source timestamp is unavailable; retrieval time is not chain freshness")
    if observation.get("token_program") is None:
        missing.append("token program is not present in Stage 1 market evidence")
    if observation.get("mint_authority") is None or observation.get("freeze_authority") is None:
        missing.append("mint/freeze authority state is not present in Stage 1 market evidence")
    if observation.get("token_extensions") is None:
        missing.append("token extension/transfer behavior is not present in Stage 1 market evidence")
    if observation.get("holder_distribution") is None:
        missing.append("holder concentration data is not present in Stage 1 market evidence")
    if observation.get("entry_quote") is None or observation.get("exit_quote") is None:
        missing.append("fresh, size-matched entry and hypothetical exit route quotes are absent")

    if isinstance(swap_delta, (int, float)) and swap_delta > 0:
        thesis = (
            f"Observed m5 swap count increased by {swap_delta:g} versus the stored baseline; "
            "this supports only a short-lived activity-continuation hypothesis, not a price forecast."
        )
    else:
        thesis = "The candidate has no verifiable positive swap-count change in its recorded SPOTTER evidence."

    return {
        "schema_version": 1,
        "role": "RESEARCHER",
        "signal_id": signal.get("signal_id"),
        "identity": {
            "chain_id": observation.get("chain_id"),
            "mint": observation.get("mint"),
            "pool_address": observation.get("pool_address"),
            "quote_mint": observation.get("quote_mint"),
            "ticker_display_only": observation.get("ticker_display_only"),
            "identity_match": identity_matches,
        },
        "evidence_refs": {
            "source": observation.get("source"),
            "source_url": observation.get("source_url"),
            "observation_event_id": observation.get("event_id"),
            "observed_at_utc": observation.get("observed_at_utc"),
            "retrieval_age_seconds_at_review": round(age_seconds, 3),
            "provider_updated_at_utc": observation.get("provider_updated_at_utc"),
        },
        "thesis": thesis,
        "falsifiable_invalidation_conditions": [
            "Invalidate if the next two consecutive five-minute snapshots show m5 swaps at or below the prior baseline.",
            "Invalidate if displayed total pool liquidity falls below the configured USD 50,000 screen; this is not executable depth.",
            *([f"Invalidate if the observed price reaches or falls below {stop_price:.12g} USD (5% below the recorded mark)."] if stop_price is not None else ["Price-based stop is unavailable because the recorded mark is missing or invalid."]),
        ],
        "expiry_utc": expiry,
        "exit_plan": {
            "trigger": "Any invalidation condition above, or plan expiry; then request a fresh sell quote for the exact simulated size.",
            "minimum_acceptable_output": None,
            "sell_route_quote_verified": False,
            "operator_action": "alert/review only; no order is prepared or submitted in stage 2",
            "status": "UNVERIFIED_EXIT_REMAINS_UNDER_REVIEW",
        },
        "missing_evidence": missing,
        "status": "UNDER_REVIEW" if missing else "READY_FOR_CHALLENGE",
        "authority": "thesis_only; cannot approve, size, or override a CHALLENGER veto",
    }
