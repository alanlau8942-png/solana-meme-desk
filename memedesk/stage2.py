from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any

from .challenger import challenge_raw_evidence
from .config import Settings
from .journal import EventJournal, JournalError
from .researcher import research_candidate
from .risk_manager import calculate_risk


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _matching_observation(events: list[dict[str, Any]], signal_event: dict[str, Any]) -> dict[str, Any]:
    signal = signal_event.get("payload") or {}
    for event in reversed(events):
        if event.get("sequence", 0) >= signal_event.get("sequence", 0):
            continue
        if event.get("event_type") != "market_observation":
            continue
        payload = event.get("payload") or {}
        if (
            payload.get("chain_id") == signal.get("chain_id")
            and payload.get("pool_address") == signal.get("pool_address")
            and payload.get("observed_at_utc") == signal.get("observed_at_utc")
        ):
            return {**payload, "event_id": event.get("event_id"), "sequence": event.get("sequence")}
    raise JournalError("matching raw market observation not found; progression paused")


def _risk_ledger(events: list[dict[str, Any]], mint: str, now_utc: str) -> dict[str, Any]:
    now = datetime.fromisoformat(now_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    risk_by_signal: dict[str, dict[str, Any]] = {}
    state_by_signal: dict[str, str] = {}
    daily_net_pnl = 0.0
    daily_fees = 0.0
    for event in events:
        payload = event.get("payload") or {}
        if event.get("event_type") == "plan_state_transition":
            plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
            signal_id = str(payload.get("signal_id") or plan.get("signal_id") or "")
            if signal_id:
                state_by_signal[signal_id] = str(payload.get("to_state") or plan.get("state") or "")
        if event.get("event_type") == "risk_decision" and payload.get("decision") == "SIZED":
            signal_id = str(payload.get("signal_id") or "")
            if signal_id:
                risk_by_signal[signal_id] = payload
        if event.get("event_type") == "paper_result":
            try:
                recorded = datetime.fromisoformat(str(event.get("timestamp_utc")).replace("Z", "+00:00")).astimezone(timezone.utc)
            except (TypeError, ValueError):
                raise JournalError("paper result has invalid timestamp; progression paused")
            if recorded >= day_start:
                pnl_before_fees = payload.get("realized_pnl_before_fees_usdc", 0.0)
                fees = payload.get("fee_debit_usdc", 0.0)
                net_pnl = payload.get("net_pnl_usdc")
                if not isinstance(pnl_before_fees, (int, float)) or isinstance(pnl_before_fees, bool) or not math.isfinite(pnl_before_fees):
                    raise JournalError("paper result has invalid risk-ledger values; progression paused")
                if not isinstance(fees, (int, float)) or isinstance(fees, bool) or not math.isfinite(fees) or fees < 0:
                    raise JournalError("paper result has invalid risk-ledger values; progression paused")
                if net_pnl is None:
                    net_pnl = float(pnl_before_fees) - float(fees)
                if not isinstance(net_pnl, (int, float)) or isinstance(net_pnl, bool) or not math.isfinite(net_pnl):
                    raise JournalError("paper result has invalid risk-ledger net P&L; progression paused")
                daily_net_pnl += float(net_pnl)
                daily_fees += float(fees)
    active_states = {"SIZED", "AWAITING_OPERATOR_APPROVAL", "SUBMITTING", "UNRESOLVED"}
    open_risk = [
        risk for signal_id, risk in risk_by_signal.items()
        if signal_id not in state_by_signal or state_by_signal[signal_id] in active_states
    ]
    reserved_total = sum(float(item.get("paper_plan_size_usdc", 0.0)) for item in open_risk)
    same_mint = sum(
        float(item.get("paper_plan_size_usdc", 0.0))
        for item in open_risk
        if item.get("mint") == mint
    )
    return {
        "committed_order_reservations_usdc": reserved_total,
        "current_token_exposure_usdc": 0.0,
        "pending_token_reservation_usdc": same_mint,
        "daily_realized_loss_usdc": max(0.0, -daily_net_pnl),
        "daily_fee_debits_usdc": daily_fees,
        "pending_daily_loss_reservations_usdc": 0.0,
        "open_plans_count": len(open_risk),
    }


def review_signal(
    journal: EventJournal,
    signal_id: str,
    *,
    settings: Settings | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run the stage-two role chain on a journaled SPOTTER signal; no market write adapter exists here."""
    settings = settings or Settings()
    settings.validate()
    when = now_utc or _utc_now()
    events = journal.read_events()  # Verifies the append-only chain before any progression.
    signal_event = next((
        event for event in reversed(events)
        if event.get("event_type") == "spotter_signal" and (event.get("payload") or {}).get("signal_id") == signal_id
    ), None)
    if signal_event is None:
        raise ValueError(f"SPOTTER signal not found: {signal_id}")
    signal = signal_event.get("payload") or {}
    observation = _matching_observation(events, signal_event)

    # Each role has its own input contract. The challenger receives raw evidence, never the thesis summary.
    thesis = research_candidate(signal, observation, settings=settings, now_utc=when)
    thesis_event = journal.append("research_thesis", thesis, role="RESEARCHER")

    challenge = challenge_raw_evidence(signal, observation, settings=settings, now_utc=when)
    challenge_event = journal.append("challenge_decision", challenge, role="CHALLENGER")

    ledger = _risk_ledger(events, str(signal.get("mint") or ""), when)
    risk = calculate_risk(
        challenge,
        signal_id=signal_id,
        settings=settings,
        requested_debit_usdc=settings.max_order_debit_usdc,
        paper_balance_usdc=max(0.0, settings.paper_starting_balance_usdc - ledger["committed_order_reservations_usdc"]),
        fee_reserve_usdc=settings.paper_fee_reserve_usdc,
        network_reserve_usdc=settings.paper_network_reserve_usdc,
        **ledger,
        # Stage 1 has no quote/router adapter. Missing quote inputs are intentionally not guessed.
        entry_quote_verified=False,
        exit_quote_verified=False,
        price_impact_bps=None,
        slippage_bps=None,
        quote_age_seconds=challenge["checks"][1]["evidence"]["age_seconds"],
    )
    risk["mint"] = signal.get("mint")
    risk["researcher_veto_override_permitted"] = False
    risk_event = journal.append("risk_decision", risk, role="RISK MANAGER")

    completed = journal.append("stage2_case_result", {
        "signal_id": signal_id,
        "source_signal_event_id": signal_event.get("event_id"),
        "source_observation_event_id": observation.get("event_id"),
        "research_event_id": thesis_event.get("event_id"),
        "challenge_event_id": challenge_event.get("event_id"),
        "risk_event_id": risk_event.get("event_id"),
        "challenger_decision": challenge["decision"],
        "risk_decision": risk["decision"],
        "paper_plan_size_usdc": risk["paper_plan_size_usdc"],
        "execution_enabled": False,
    }, role="COORDINATOR")

    return {
        "status": "completed",
        "case_event_id": completed.get("event_id"),
        "source_signal_event_id": signal_event.get("event_id"),
        "source_observation_event_id": observation.get("event_id"),
        "signal": signal,
        "observation": observation,
        "researcher": thesis,
        "challenger": challenge,
        "risk_manager": risk,
        "execution_enabled": False,
        "order_submission_adapter": "absent",
    }
