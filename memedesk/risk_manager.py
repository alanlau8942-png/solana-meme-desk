from __future__ import annotations

import math
from typing import Any

from .config import Settings


def calculate_risk(
    challenge: dict[str, Any],
    *,
    signal_id: str,
    settings: Settings | None = None,
    requested_debit_usdc: float | None = None,
    paper_balance_usdc: float | None = None,
    fee_reserve_usdc: float | None = None,
    network_reserve_usdc: float | None = None,
    committed_order_reservations_usdc: float = 0.0,
    current_token_exposure_usdc: float = 0.0,
    pending_token_reservation_usdc: float = 0.0,
    daily_realized_loss_usdc: float = 0.0,
    daily_fee_debits_usdc: float = 0.0,
    pending_daily_loss_reservations_usdc: float = 0.0,
    open_plans_count: int = 0,
    price_impact_bps: float | None = None,
    slippage_bps: float | None = None,
    entry_quote_verified: bool = False,
    exit_quote_verified: bool = False,
    quote_age_seconds: float | None = None,
) -> dict[str, Any]:
    """Pure risk sizing. It can reduce or block only; it never approves a CHALLENGER veto."""
    settings = settings or Settings()
    settings.validate()
    balance = settings.paper_starting_balance_usdc if paper_balance_usdc is None else paper_balance_usdc
    fee_reserve = settings.paper_fee_reserve_usdc if fee_reserve_usdc is None else fee_reserve_usdc
    network_reserve = settings.paper_network_reserve_usdc if network_reserve_usdc is None else network_reserve_usdc
    requested = settings.max_order_debit_usdc if requested_debit_usdc is None else requested_debit_usdc

    values = {
        "requested_debit_usdc": requested,
        "paper_balance_usdc": balance,
        "fee_reserve_usdc": fee_reserve,
        "network_reserve_usdc": network_reserve,
        "committed_order_reservations_usdc": committed_order_reservations_usdc,
        "current_token_exposure_usdc": current_token_exposure_usdc,
        "pending_token_reservation_usdc": pending_token_reservation_usdc,
        "daily_realized_loss_usdc": daily_realized_loss_usdc,
        "daily_fee_debits_usdc": daily_fee_debits_usdc,
        "pending_daily_loss_reservations_usdc": pending_daily_loss_reservations_usdc,
    }
    for name, value in values.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a non-negative finite number")
    if not isinstance(open_plans_count, int) or isinstance(open_plans_count, bool) or open_plans_count < 0:
        raise ValueError("open_plans_count must be a non-negative integer")

    remaining_order_budget = max(0.0, settings.max_order_debit_usdc - committed_order_reservations_usdc)
    remaining_token_exposure = max(0.0, settings.max_token_exposure_usdc - current_token_exposure_usdc - pending_token_reservation_usdc)
    # daily_realized_loss_usdc is already net of fees; daily_fee_debits_usdc is audit-only here.
    remaining_daily_loss = max(0.0, settings.daily_loss_limit_usdc - daily_realized_loss_usdc - pending_daily_loss_reservations_usdc)
    usable_balance_after_reserves = max(0.0, balance - fee_reserve - network_reserve)
    pre_market_cap = min(remaining_order_budget, remaining_token_exposure, remaining_daily_loss, usable_balance_after_reserves)
    policy_cap = min(requested, pre_market_cap)

    blockers: list[str] = []
    if challenge.get("decision") != "PASS":
        blockers.append("CHALLENGER did not pass; veto has priority and cannot be overridden")
    if open_plans_count >= settings.max_open_plans:
        blockers.append("maximum open-plan count reached")
    if not entry_quote_verified:
        blockers.append("fresh entry quote is not verified")
    if not exit_quote_verified:
        blockers.append("size-matched exit quote is not verified")
    if quote_age_seconds is None or not math.isfinite(quote_age_seconds) or quote_age_seconds < 0 or quote_age_seconds > settings.max_quote_age_seconds:
        blockers.append("quote age is absent, invalid or exceeds the configured limit")
    if price_impact_bps is None or not math.isfinite(price_impact_bps) or price_impact_bps < 0:
        blockers.append("price impact is not verified")
    elif price_impact_bps > settings.max_price_impact_bps:
        blockers.append("price impact exceeds the configured cap")
    if slippage_bps is None or not math.isfinite(slippage_bps) or slippage_bps < 0:
        blockers.append("slippage constraint is not specified")
    elif slippage_bps > settings.max_slippage_bps:
        blockers.append("slippage exceeds the configured cap")
    if policy_cap <= 0:
        blockers.append("one or more financial caps have no remaining headroom")

    size = 0.0 if blockers else policy_cap
    return {
        "schema_version": 1,
        "role": "RISK MANAGER",
        "signal_id": signal_id,
        "decision": "BLOCKED" if blockers else "SIZED",
        "paper_plan_size_usdc": round(size, 6),
        "requested_debit_usdc": round(requested, 6),
        "caps_usdc": {
            "remaining_order_budget": round(remaining_order_budget, 6),
            "remaining_token_exposure": round(remaining_token_exposure, 6),
            "remaining_daily_loss_allowance": round(remaining_daily_loss, 6),
            "balance_after_fee_and_network_reserves": round(usable_balance_after_reserves, 6),
            "pre_market_risk_cap": round(pre_market_cap, 6),
            "policy_cap_after_requested_amount": round(policy_cap, 6),
        },
        "account_snapshot": {
            "paper_balance_usdc": round(balance, 6),
            "fee_reserve_usdc": round(fee_reserve, 6),
            "network_reserve_usdc": round(network_reserve, 6),
            "committed_order_reservations_usdc": round(committed_order_reservations_usdc, 6),
            "current_token_exposure_usdc": round(current_token_exposure_usdc, 6),
            "pending_token_reservation_usdc": round(pending_token_reservation_usdc, 6),
            "daily_realized_loss_usdc": round(daily_realized_loss_usdc, 6),
            "daily_fee_debits_usdc": round(daily_fee_debits_usdc, 6),
            "pending_daily_loss_reservations_usdc": round(pending_daily_loss_reservations_usdc, 6),
            "open_plans_count": open_plans_count,
            "daily_reset": "00:00 UTC; net realized loss is measured after fees, with fee debits logged separately",
        },
        "market_checks": {
            "price_impact_bps": price_impact_bps,
            "max_price_impact_bps": settings.max_price_impact_bps,
            "slippage_bps": slippage_bps,
            "max_slippage_bps": settings.max_slippage_bps,
            "quote_age_seconds": quote_age_seconds,
            "max_quote_age_seconds": settings.max_quote_age_seconds,
            "entry_quote_verified": entry_quote_verified,
            "exit_quote_verified": exit_quote_verified,
        },
        "blockers": blockers,
        "limits_are_monotone": True,
        "execution_enabled": False,
        "note": "This is a paper risk cap only; it is not an order or a fill.",
    }
