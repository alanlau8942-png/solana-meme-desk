from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import math
import os
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .config import Settings
from .journal import EventJournal, JournalError, canonical_json
from .stage2 import review_signal as stage2_review_signal


# CONFIRMED is reserved for an independently observed external settlement. This
# paper-only build has no wallet, signer, transaction builder, or submit adapter.
PLAN_STATES = {
    "OBSERVED",
    "REVIEWED",
    "VETOED",
    "SIZED",
    "AWAITING_OPERATOR_APPROVAL",
    "SUBMITTING",
    "UNRESOLVED",
    "PAPER_SIMULATED",
    "CONFIRMED",
    "REJECTED",
    "EXPIRED",
}

_ALLOWED_TRANSITIONS = {
    "OBSERVED": {"REVIEWED", "REJECTED"},
    "REVIEWED": {"VETOED", "SIZED", "REJECTED", "EXPIRED"},
    "VETOED": set(),
    "SIZED": {"AWAITING_OPERATOR_APPROVAL", "REJECTED", "EXPIRED"},
    "AWAITING_OPERATOR_APPROVAL": {"SUBMITTING", "REJECTED", "EXPIRED"},
    "SUBMITTING": {"UNRESOLVED", "PAPER_SIMULATED"},
    "UNRESOLVED": set(),
    "PAPER_SIMULATED": set(),
    "CONFIRMED": set(),
    "REJECTED": set(),
    "EXPIRED": set(),
}

_ACTIVE_RESERVATION_STATES = {
    "SIZED",
    "AWAITING_OPERATOR_APPROVAL",
    "SUBMITTING",
    "UNRESOLVED",
}


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def _utc(value: datetime | None = None) -> str:
    dt = value or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _plan_id(signal_id: str) -> str:
    return "plan-" + hashlib.sha256(signal_id.encode("utf-8")).hexdigest()[:20]


def _plan_snapshots(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") != "plan_state_transition":
            continue
        payload = event.get("payload") or {}
        plan = payload.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("plan_id"), str):
            latest[plan["plan_id"]] = plan
    return latest


def _latest_pause(events: list[dict[str, Any]]) -> dict[str, Any]:
    for event in reversed(events):
        if event.get("event_type") == "pause_control":
            return event.get("payload") or {}
    return {"paused": False, "reason": None}


def _quote_amount_raw(response: dict[str, Any], field: str, label: str) -> int:
    value = response.get(field)
    if isinstance(value, bool):
        raise ValueError(f"{label} {field} must be a positive integer amount")
    try:
        amount = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} {field} must be a positive integer amount") from exc
    if amount <= 0 or str(amount) != str(value):
        raise ValueError(f"{label} {field} must be a positive integer amount")
    return amount


def _validate_jupiter_quote(
    envelope: dict[str, Any],
    *,
    label: str,
    input_mint: str,
    output_mint: str,
    reference_time: datetime,
    max_age_seconds: int,
) -> tuple[dict[str, Any], int, int]:
    if not isinstance(envelope, dict) or envelope.get("provider") != "Jupiter":
        raise ValueError(f"{label} must be a Jupiter quote-only response envelope")
    if envelope.get("transaction_requested") is not False or envelope.get("execution_enabled") is not False:
        raise ValueError(f"{label} is not marked quote-only; paper settlement refused")
    response = envelope.get("response")
    request = envelope.get("request")
    if not isinstance(response, dict) or not isinstance(request, dict):
        raise ValueError(f"{label} is missing its quote request or response")
    if response.get("transaction") not in (None, "") or response.get("taker") not in (None, ""):
        raise ValueError(f"{label} contains transaction or taker data; paper settlement refused")
    if request.get("taker") not in (None, ""):
        raise ValueError(f"{label} request contains a taker; paper settlement refused")
    if response.get("inputMint") != input_mint or response.get("outputMint") != output_mint:
        raise ValueError(f"{label} mint direction does not match the plan")
    if request.get("inputMint") != input_mint or request.get("outputMint") != output_mint:
        raise ValueError(f"{label} request mint direction does not match the plan")
    input_amount = _quote_amount_raw(response, "inAmount", label)
    output_amount = _quote_amount_raw(response, "outAmount", label)
    if str(request.get("amount")) != str(input_amount):
        raise ValueError(f"{label} request amount does not match response inAmount")
    retrieved_at = envelope.get("retrieved_at_utc")
    try:
        quote_time = _parse_utc(str(retrieved_at))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} has no valid retrieval timestamp") from exc
    age_seconds = abs((reference_time - quote_time).total_seconds())
    if age_seconds > max_age_seconds:
        raise ValueError(f"{label} is stale for the paper settlement window")
    return response, input_amount, output_amount


class PlanStore:
    """Journal-backed paper plan lifecycle; all progression is local and auditable."""

    def __init__(self, journal: EventJournal, settings: Settings | None = None):
        self.journal = journal
        self.settings = settings or Settings()
        self.settings.validate()
        self.lock_path = self.journal.path.with_name(self.journal.path.name + ".state.lock")
        self.halt_path = self.journal.path.with_name(self.journal.path.name + ".halt")

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            except JournalError as exc:
                self._latch_halt(exc)
                raise
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read(self) -> list[dict[str, Any]]:
        # EventJournal verifies the complete append-only chain before state is trusted.
        try:
            return self.journal.read_events()
        except JournalError as exc:
            self._latch_halt(exc)
            raise

    def _latch_halt(self, exc: Exception) -> None:
        try:
            fd = os.open(self.halt_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                payload = f"{_utc()} journal_failure={type(exc).__name__}: {str(exc)[:300]}\n".encode("utf-8")
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        return
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            # The original journal failure remains the primary error; next call still fails closed if the journal is bad.
            pass

    def _halt_reason(self) -> str | None:
        try:
            return self.halt_path.read_text(encoding="utf-8").strip()[:400]
        except OSError:
            return "journal failure latch exists; reason could not be read"

    def _require_running(self, events: list[dict[str, Any]]) -> None:
        if self.halt_path.exists():
            raise ValueError(f"desk is halted after journal failure: {self._halt_reason()}; inspect the journal, then resume explicitly")
        pause = _latest_pause(events)
        if pause.get("paused"):
            raise ValueError(f"desk is paused: {pause.get('reason') or 'no reason supplied'}")

    def _find_signal(self, events: list[dict[str, Any]], signal_id: str) -> dict[str, Any]:
        for event in reversed(events):
            if event.get("event_type") == "spotter_signal" and (event.get("payload") or {}).get("signal_id") == signal_id:
                return event
        raise ValueError(f"SPOTTER signal not found: {signal_id}")

    def _transition(
        self,
        plan: dict[str, Any],
        new_state: str,
        reason: str,
        *,
        now_utc: str | None = None,
        role: str = "COORDINATOR",
    ) -> dict[str, Any]:
        if new_state not in PLAN_STATES:
            raise ValueError(f"unknown plan state: {new_state}")
        previous = plan.get("state")
        if previous is not None and new_state not in _ALLOWED_TRANSITIONS.get(str(previous), set()):
            raise ValueError(f"invalid plan transition: {previous} -> {new_state}")
        if previous is None and new_state != "OBSERVED":
            raise ValueError("a plan must begin in OBSERVED")
        updated = {**plan, "state": new_state, "updated_at_utc": now_utc or _utc()}
        # Persist first; callers never proceed on an in-memory-only transition.
        self.journal.append(
            "plan_state_transition",
            {
                "state_machine_version": 1,
                "plan_id": updated["plan_id"],
                "signal_id": updated["signal_id"],
                "plan_version": updated["plan_version"],
                "from_state": previous,
                "to_state": new_state,
                "reason": reason,
                "plan": updated,
                "execution_enabled": False,
            },
            role=role,
        )
        return updated

    def _new_observed_plan(self, signal_event: dict[str, Any], now_utc: str | None = None) -> dict[str, Any]:
        signal = signal_event.get("payload") or {}
        signal_id = str(signal.get("signal_id") or "")
        if not signal_id:
            raise JournalError("SPOTTER signal has no signal_id; progression paused")
        plan = {
            "plan_id": _plan_id(signal_id),
            "signal_id": signal_id,
            "plan_version": 1,
            "state": None,
            "signal_event_id": signal_event.get("event_id"),
            "chain_id": signal.get("chain_id"),
            "mint": signal.get("mint"),
            "pool_address": signal.get("pool_address"),
            "ticker_display_only": None,
            "source": signal.get("source"),
            "observed_at_utc": signal.get("observed_at_utc"),
            "data_classification": "PUBLIC_MARKET_OBSERVATION",
            "researcher": None,
            "challenger": None,
            "risk_manager": None,
            "order_preview": None,
            "approval": None,
            "paper_submission": None,
            "execution_enabled": False,
            "real_signature_present": False,
            "real_fill_recorded": False,
        }
        return self._transition(plan, "OBSERVED", "SPOTTER signal received; plan state initialized.", now_utc=now_utc)

    def _apply_assessment(
        self,
        plan: dict[str, Any],
        assessment: dict[str, Any],
        *,
        now_utc: str | None = None,
    ) -> dict[str, Any]:
        signal_id = plan["signal_id"]
        if assessment.get("signal", {}).get("signal_id") not in (None, signal_id):
            raise JournalError("assessment signal ID mismatch; progression paused")
        researcher = assessment.get("researcher") or {}
        challenger = assessment.get("challenger") or {}
        risk = assessment.get("risk_manager") or {}
        observation = assessment.get("observation") or {}
        if observation.get("ticker_display_only") is not None:
            plan["ticker_display_only"] = observation.get("ticker_display_only")
        source_url = str(observation.get("source_url") or "")
        if source_url.startswith("fixture://") or "SYNTHETIC_FIXTURE_ONLY" in source_url:
            plan["data_classification"] = "SYNTHETIC_FIXTURE_ONLY"
        plan.update({
            "reviewer_role_events": {
                "researcher": researcher,
                "challenger": challenger,
                "risk_manager": risk,
            },
            "researcher": {
                "status": researcher.get("status"),
                "thesis": researcher.get("thesis"),
                "expiry_utc": researcher.get("expiry_utc"),
                "missing_evidence": researcher.get("missing_evidence", []),
            },
            "challenger": {
                "decision": challenger.get("decision"),
                "failed_checks": challenger.get("failed_checks", []),
                "reason": challenger.get("reason"),
                "researcher_can_override": False,
            },
            "risk_manager": {
                "decision": risk.get("decision"),
                "paper_plan_size_usdc": risk.get("paper_plan_size_usdc", 0.0),
                "requested_debit_usdc": risk.get("requested_debit_usdc"),
                "caps_usdc": risk.get("caps_usdc", {}),
                "blockers": risk.get("blockers", []),
                "limits_are_monotone": True,
            },
        })
        try:
            amount = float(risk.get("paper_plan_size_usdc", 0.0))
            requested = float(risk.get("requested_debit_usdc", self.settings.max_order_debit_usdc))
            risk_caps = risk.get("caps_usdc") or {}
            pre_market_cap = float(risk_caps.get("pre_market_risk_cap", 0.0))
            policy_cap = float(risk_caps.get("policy_cap_after_requested_amount", 0.0))
        except (TypeError, ValueError):
            amount = 0.0
            requested = 0.0
            pre_market_cap = 0.0
            policy_cap = 0.0
        if not math.isfinite(amount) or amount < 0:
            raise JournalError("risk manager returned invalid paper size; progression paused")
        plan["order_preview"] = {
            "mode": "PAPER_ONLY_PREVIEW",
            "mint": plan.get("mint"),
            "quote_asset_mint": self.settings.quote_asset_mint,
            "debit_cap_usdc": round(amount, 6),
            "simulated_only": True,
            "transaction_built": False,
            "network_request_made": False,
            "fill_recorded": False,
            "note": "Preview only; this does not represent an order or a fill.",
        }
        plan = self._transition(plan, "REVIEWED", "RESEARCHER, CHALLENGER and RISK MANAGER results recorded.", now_utc=now_utc)
        if challenger.get("decision") != "PASS":
            return self._transition(plan, "VETOED", "CHALLENGER veto has priority and cannot be overridden by RESEARCHER.", now_utc=now_utc, role="CHALLENGER")
        if (
            risk.get("decision") == "SIZED"
            and researcher.get("status") in {"READY", "READY_FOR_CHALLENGE"}
            and amount > 0
            and amount <= self.settings.max_order_debit_usdc
            and amount <= requested
            and amount <= pre_market_cap
            and amount <= policy_cap
        ):
            return self._transition(plan, "SIZED", "Risk manager produced a positive size within the configured cap.", now_utc=now_utc, role="RISK MANAGER")
        return plan

    def review_signal(self, signal_id: str, *, now_utc: str | None = None) -> dict[str, Any]:
        """Run stage 2 once, persist state transitions, and return an existing plan on repeats."""
        with self._exclusive():
            events = self._read()
            signal_event = self._find_signal(events, signal_id)
            plan_id = _plan_id(signal_id)
            existing = _plan_snapshots(events).get(plan_id)
            if existing is not None:
                return {"status": "already_reviewed", "idempotent": True, "plan": existing}
            self._require_running(events)
            plan = self._new_observed_plan(signal_event, now_utc)
            assessment = stage2_review_signal(self.journal, signal_id, settings=self.settings, now_utc=now_utc)
            final_plan = self._apply_assessment(plan, assessment, now_utc=now_utc)
            return {"status": "reviewed", "idempotent": False, "plan": final_plan}

    def run_legacy_stage2_review(self, signal_id: str, *, now_utc: str | None = None) -> dict[str, Any]:
        """Keep the old reporting command fail-closed while callers migrate to REVIEW."""
        with self._exclusive():
            events = self._read()
            self._require_running(events)
            self._find_signal(events, signal_id)
            return stage2_review_signal(self.journal, signal_id, settings=self.settings, now_utc=now_utc)

    def record_assessment(
        self,
        signal_id: str,
        assessment: dict[str, Any],
        *,
        now_utc: str | None = None,
    ) -> dict[str, Any]:
        """Persist an already-computed assessment; used by deterministic fixture tests."""
        with self._exclusive():
            events = self._read()
            signal_event = self._find_signal(events, signal_id)
            plan_id = _plan_id(signal_id)
            existing = _plan_snapshots(events).get(plan_id)
            if existing is not None:
                return {"status": "already_reviewed", "idempotent": True, "plan": existing}
            self._require_running(events)
            plan = self._new_observed_plan(signal_event, now_utc)
            return {"status": "reviewed", "idempotent": False, "plan": self._apply_assessment(plan, assessment, now_utc=now_utc)}

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        plans = _plan_snapshots(self._read())
        plan = plans.get(plan_id)
        if plan is None:
            raise ValueError(f"plan not found: {plan_id}")
        return plan

    def list_candidates(self, limit: int = 20) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be greater than zero")
        events = self._read()
        plans_by_signal = {plan.get("signal_id"): plan for plan in _plan_snapshots(events).values()}
        observations: dict[tuple[str, str, str], dict[str, Any]] = {}
        for event in events:
            if event.get("event_type") == "market_observation":
                item = event.get("payload") or {}
                observations[(str(item.get("chain_id")), str(item.get("mint")), str(item.get("pool_address")))] = item
        output: list[dict[str, Any]] = []
        for event in reversed(events):
            if event.get("event_type") != "spotter_signal":
                continue
            signal = event.get("payload") or {}
            key = (str(signal.get("chain_id")), str(signal.get("mint")), str(signal.get("pool_address")))
            observation = observations.get(key, {})
            plan = plans_by_signal.get(signal.get("signal_id"))
            output.append({
                "signal_id": signal.get("signal_id"),
                "plan_id": plan.get("plan_id") if plan else None,
                "state": plan.get("state") if plan else "OBSERVED",
                "chain_id": signal.get("chain_id"),
                "mint": signal.get("mint"),
                "pool_address": signal.get("pool_address"),
                "ticker_display_only": observation.get("ticker_display_only"),
                "source": signal.get("source"),
                "observed_at_utc": signal.get("observed_at_utc"),
                "data_classification": plan.get("data_classification") if plan else ("SYNTHETIC_FIXTURE_ONLY" if str(observation.get("source_url", "")).startswith("fixture://") else "PUBLIC_MARKET_OBSERVATION"),
                "execution_enabled": False,
            })
            if len(output) >= limit:
                break
        return output

    def status(self, *, now_utc: str | None = None) -> dict[str, Any]:
        events = self._read()
        plans = list(_plan_snapshots(events).values())
        pause = _latest_pause(events)
        halted = self.halt_path.exists()
        now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        last_market = next((event for event in reversed(events) if event.get("event_type") == "market_observation"), None)
        feed_age: float | None = None
        if last_market:
            try:
                feed_age = max(0.0, (now - _parse_utc(str((last_market.get("payload") or {}).get("observed_at_utc")))).total_seconds())
            except (TypeError, ValueError):
                feed_age = None
        reserved = sum(
            float((plan.get("risk_manager") or {}).get("paper_plan_size_usdc") or 0.0)
            for plan in plans if plan.get("state") in _ACTIVE_RESERVATION_STATES
        )
        return {
            "status": "ok",
            "paused": bool(pause.get("paused")) or halted,
            "pause_reason": self._halt_reason() if halted else (pause.get("reason") if pause.get("paused") else None),
            "journal_failure_halt": halted,
            "journal": str(self.journal.path),
            "journal_records": len(events),
            "latest_event_at_utc": events[-1].get("timestamp_utc") if events else None,
            "feed_age_seconds": round(feed_age, 3) if feed_age is not None else None,
            "plan_state_counts": {state: sum(plan.get("state") == state for plan in plans) for state in sorted(PLAN_STATES)},
            "pending_approval_count": sum(plan.get("state") == "AWAITING_OPERATOR_APPROVAL" for plan in plans),
            "submitting_count": sum(plan.get("state") == "SUBMITTING" for plan in plans),
            "unresolved_count": sum(plan.get("state") == "UNRESOLVED" for plan in plans),
            "open_reservation_usdc": round(reserved, 6),
            "execution_enabled": False,
            "wallet_adapter": "absent",
            "signer": "absent",
            "transaction_builder": "absent",
            "order_submission_adapter": "absent",
            "confirmed_real_fills": 0,
        }

    def set_pause(self, paused: bool, reason: str | None = None, *, now_utc: str | None = None) -> dict[str, Any]:
        with self._exclusive():
            events = self._read()
            current = _latest_pause(events)
            halt_latched = self.halt_path.exists()
            if bool(current.get("paused")) == bool(paused) and not (halt_latched and not paused):
                return {"status": "unchanged", "paused": bool(paused), "reason": current.get("reason")}
            payload = {
                "paused": bool(paused),
                "reason": (reason or ("operator requested pause" if paused else "operator resumed desk"))[:500],
                "changed_at_utc": now_utc or _utc(),
                "new_submissions_blocked": bool(paused),
                "ingestion_and_reconciliation_allowed": True,
                "execution_enabled": False,
            }
            self.journal.append("pause_control", payload, role="OPERATOR")
            if not paused and halt_latched:
                try:
                    self.halt_path.unlink()
                except OSError:
                    return {"status": "resume_recorded_but_halt_latch_remains", **payload, "journal_failure_halt": True}
            return {"status": "updated", **payload}

    def approve(self, plan_id: str, *, now_utc: str | None = None) -> dict[str, Any]:
        with self._exclusive():
            events = self._read()
            self._require_running(events)
            plan = _plan_snapshots(events).get(plan_id)
            if plan is None:
                raise ValueError(f"plan not found: {plan_id}")
            if plan.get("state") != "SIZED":
                raise ValueError(f"only a SIZED paper plan can be approved; current state is {plan.get('state')}")
            if (plan.get("challenger") or {}).get("decision") != "PASS":
                raise ValueError("CHALLENGER veto is final; RESEARCHER cannot override it")
            now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            research_expiry = (plan.get("researcher") or {}).get("expiry_utc")
            if research_expiry:
                try:
                    if now >= _parse_utc(str(research_expiry)):
                        return self._transition(plan, "EXPIRED", "Research thesis expired before local approval.", now_utc=_utc(now), role="RECORDER")
                except (TypeError, ValueError):
                    raise JournalError("research expiry is invalid; progression paused")
            expires = now + timedelta(seconds=self.settings.approval_ttl_seconds)
            terms = {
                "plan_id": plan_id,
                "plan_version": plan.get("plan_version"),
                "mint": plan.get("mint"),
                "debit_cap_usdc": (plan.get("order_preview") or {}).get("debit_cap_usdc"),
                "approval_expires_at_utc": _utc(expires),
                "approval_kind": "LOCAL_PAPER_APPROVAL_ONLY",
            }
            plan = {**plan, "approval": {
                **terms,
                "approval_id": str(uuid4()),
                "terms_digest": hashlib.sha256(canonical_json(terms).encode("utf-8")).hexdigest(),
                "real_signature_present": False,
            }}
            return self._transition(plan, "AWAITING_OPERATOR_APPROVAL", "Operator approved the exact local paper preview; no wallet signature was requested.", now_utc=_utc(now), role="OPERATOR")

    def paper_submit(
        self,
        plan_id: str,
        *,
        now_utc: str | None = None,
        simulate_lost_response: bool = False,
    ) -> dict[str, Any]:
        """Record one local paper intent. No network or exchange/chain request is made."""
        with self._exclusive():
            events = self._read()
            plan = _plan_snapshots(events).get(plan_id)
            if plan is None:
                raise ValueError(f"plan not found: {plan_id}")
            if plan.get("state") in {"UNRESOLVED", "PAPER_SIMULATED"}:
                return {"status": "already_claimed", "idempotent": True, "plan": plan}
            if plan.get("state") != "AWAITING_OPERATOR_APPROVAL":
                raise ValueError(f"paper submit requires an unexpired operator approval; current state is {plan.get('state')}")
            self._require_running(events)
            now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            approval = plan.get("approval") or {}
            try:
                expiry = _parse_utc(str(approval.get("approval_expires_at_utc")))
            except (TypeError, ValueError):
                raise JournalError("approval expiry is missing or invalid; progression paused")
            if now >= expiry:
                expired = self._transition(plan, "EXPIRED", "Local approval expired before paper submission; no action was sent.", now_utc=_utc(now), role="RECORDER")
                return {"status": "expired", "idempotent": False, "plan": expired}
            if approval.get("plan_version") != plan.get("plan_version") or approval.get("plan_id") != plan_id:
                raise JournalError("approval does not match current plan version; progression paused")
            research_expiry = (plan.get("researcher") or {}).get("expiry_utc")
            if research_expiry:
                try:
                    if now >= _parse_utc(str(research_expiry)):
                        expired = self._transition(plan, "EXPIRED", "Research thesis expired before paper submission; no action was sent.", now_utc=_utc(now), role="RECORDER")
                        return {"status": "expired", "idempotent": False, "plan": expired}
                except (TypeError, ValueError):
                    raise JournalError("research expiry is invalid; progression paused")
            approved_terms = {
                "plan_id": approval.get("plan_id"),
                "plan_version": approval.get("plan_version"),
                "mint": approval.get("mint"),
                "debit_cap_usdc": approval.get("debit_cap_usdc"),
                "approval_expires_at_utc": approval.get("approval_expires_at_utc"),
                "approval_kind": approval.get("approval_kind"),
            }
            current_terms_match = (
                approval.get("mint") == plan.get("mint")
                and approval.get("debit_cap_usdc") == (plan.get("order_preview") or {}).get("debit_cap_usdc")
            )
            expected_digest = hashlib.sha256(canonical_json(approved_terms).encode("utf-8")).hexdigest()
            if not current_terms_match or approval.get("terms_digest") != expected_digest:
                raise JournalError("approved terms digest does not match the current plan; progression paused")
            submission_material = f"{plan_id}:{plan.get('plan_version')}:{approval.get('approval_id')}"
            paper_submission_id = "paper-" + hashlib.sha256(submission_material.encode("utf-8")).hexdigest()[:24]
            plan = {**plan, "paper_submission": {
                "paper_submission_id": paper_submission_id,
                "claimed_at_utc": _utc(now),
                "mode": "LOCAL_PAPER_SIMULATION_ONLY",
                "network_request_made": False,
                "transaction_signature": None,
                "fill_recorded": False,
                "reservation_held_until_resolution": bool(simulate_lost_response),
            }}
            plan = self._transition(plan, "SUBMITTING", "Durable idempotency claim recorded for local simulation only; no network request made.", now_utc=_utc(now), role="ORDER OPERATOR")
            if simulate_lost_response:
                unresolved = self._transition(plan, "UNRESOLVED", "Injected lost-response acceptance case; retain reservation and reconcile the same local claim without retry.", now_utc=_utc(now), role="RECORDER")
                return {"status": "unresolved", "idempotent": False, "plan": unresolved}
            completed = self._transition(plan, "PAPER_SIMULATED", "Local paper intent recorded; no transaction, execution, or fill occurred.", now_utc=_utc(now), role="RECORDER")
            return {"status": "paper_simulated_no_fill", "idempotent": False, "plan": completed}

    def settle_paper(
        self,
        plan_id: str,
        *,
        entry_quote: dict[str, Any],
        exit_quote: dict[str, Any],
        sol_usdc_quote: dict[str, Any],
        priority_fee_estimate: dict[str, Any],
        now_utc: str | None = None,
    ) -> dict[str, Any]:
        """Record a Jupiter-quote-based round trip; this is not a chain fill."""
        with self._exclusive():
            events = self._read()
            existing = next((
                event for event in reversed(events)
                if event.get("event_type") == "paper_result"
                and (event.get("payload") or {}).get("plan_id") == plan_id
            ), None)
            if existing is not None:
                return {"status": "already_settled", "idempotent": True, "result": existing.get("payload")}
            if self.halt_path.exists():
                raise ValueError(f"desk is halted after journal failure: {self._halt_reason()}; inspect the journal, then resume explicitly")
            plan = _plan_snapshots(events).get(plan_id)
            if plan is None:
                raise ValueError(f"plan not found: {plan_id}")
            if plan.get("state") != "PAPER_SIMULATED" or not isinstance(plan.get("paper_submission"), dict):
                raise ValueError("paper settlement requires a completed local PAPER_SIMULATED intent")
            if plan.get("real_fill_recorded") or plan.get("real_signature_present"):
                raise JournalError("real execution fields are forbidden in this paper-only build")

            now = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            submission = plan.get("paper_submission") or {}
            try:
                submitted_at = _parse_utc(str(submission.get("claimed_at_utc")))
            except (TypeError, ValueError) as exc:
                raise JournalError("paper submission timestamp is missing or invalid; progression paused") from exc
            quote_asset = self.settings.quote_asset_mint
            mint = str(plan.get("mint") or "")
            entry_response, entry_debit_raw, entry_tokens_raw = _validate_jupiter_quote(
                entry_quote, label="entry quote", input_mint=quote_asset, output_mint=mint,
                reference_time=submitted_at, max_age_seconds=self.settings.max_quote_age_seconds,
            )
            exit_response, exit_tokens_raw, exit_proceeds_raw = _validate_jupiter_quote(
                exit_quote, label="exit quote", input_mint=mint, output_mint=quote_asset,
                reference_time=now, max_age_seconds=self.settings.max_quote_age_seconds,
            )
            if exit_tokens_raw != entry_tokens_raw:
                raise ValueError("exit quote input must exactly match Jupiter entry outAmount")
            entry_debit_usdc = entry_debit_raw / 1_000_000
            cap = float((plan.get("order_preview") or {}).get("debit_cap_usdc") or 0.0)
            if entry_debit_usdc > cap + 1e-9:
                raise ValueError("entry quote debit exceeds the approved paper debit cap")
            exit_proceeds_usdc = exit_proceeds_raw / 1_000_000

            sol_mint = "So11111111111111111111111111111111111111112"
            sol_response, sol_amount_raw, sol_output_raw = _validate_jupiter_quote(
                sol_usdc_quote, label="SOL/USDC fee-conversion quote", input_mint=sol_mint,
                output_mint=quote_asset, reference_time=now,
                max_age_seconds=self.settings.max_quote_age_seconds,
            )
            sol_price_usdc = (sol_output_raw / 1_000_000) / (sol_amount_raw / 1_000_000_000)
            if not math.isfinite(sol_price_usdc) or sol_price_usdc <= 0:
                raise ValueError("SOL/USDC quote does not imply a positive conversion price")

            priority_per_signature = priority_fee_estimate.get("lamports_per_signature")
            if not isinstance(priority_per_signature, int) or isinstance(priority_per_signature, bool) or priority_per_signature < 0:
                raise ValueError("priority fee estimate must contain a non-negative integer lamports_per_signature")
            signature_count = 2  # One simulated swap for entry and one for exit.
            network_lamports_per_signature = self.settings.paper_signature_fee_lamports_per_signature
            network_lamports = network_lamports_per_signature * signature_count
            priority_lamports = priority_per_signature * signature_count
            network_fee_usdc = (network_lamports / 1_000_000_000) * sol_price_usdc
            priority_fee_usdc = (priority_lamports / 1_000_000_000) * sol_price_usdc
            fee_debit = network_fee_usdc + priority_fee_usdc
            pnl_before_fees = exit_proceeds_usdc - entry_debit_usdc
            net_pnl = pnl_before_fees - fee_debit

            def quote_fee_fields(response: dict[str, Any]) -> dict[str, Any]:
                return {
                    "feeBps": response.get("feeBps"),
                    "feeMint": response.get("feeMint"),
                    "platformFee": response.get("platformFee"),
                    "prioritizationFeeLamports": response.get("prioritizationFeeLamports"),
                    "signatureFeeLamports": response.get("signatureFeeLamports"),
                    "fee_fields_present": "feeBps" in response or "platformFee" in response,
                    "quote_amounts_used_verbatim": True,
                    "subtracted_again": False,
                }

            synthetic = plan.get("data_classification") == "SYNTHETIC_FIXTURE_ONLY" or any(
                quote.get("data_classification") == "SYNTHETIC_FIXTURE_ONLY"
                for quote in (entry_quote, exit_quote, sol_usdc_quote)
            )
            payload = {
                "plan_id": plan_id,
                "signal_id": plan.get("signal_id"),
                "paper_submission_id": submission.get("paper_submission_id"),
                "source": "local paper settlement from Jupiter quote-only responses; no chain or venue fill",
                "data_classification": "SYNTHETIC_FIXTURE_ONLY" if synthetic else "PAPER_SETTLEMENT",
                "entry_quote_input_usdc": round(entry_debit_usdc, 9),
                "entry_quote_input_raw": str(entry_debit_raw),
                "entry_quote_output_token_raw": str(entry_tokens_raw),
                "simulated_entry_token_amount_raw": str(entry_tokens_raw),
                "out_amount_policy": "Jupiter response.outAmount used exactly; no additional slippage haircut",
                "exit_quote_input_token_raw": str(exit_tokens_raw),
                "exit_quote_output_usdc": round(exit_proceeds_usdc, 9),
                "exit_quote_output_raw": str(exit_proceeds_raw),
                "simulated_exit_proceeds_usdc": round(exit_proceeds_usdc, 9),
                "jupiter_quote_fee_metadata": {
                    "entry": {
                        "retrieved_at_utc": entry_quote.get("retrieved_at_utc"),
                        "quoteId": entry_response.get("quoteId"),
                        "requestId": entry_response.get("requestId"),
                        **quote_fee_fields(entry_response),
                    },
                    "exit": {
                        "retrieved_at_utc": exit_quote.get("retrieved_at_utc"),
                        "quoteId": exit_response.get("quoteId"),
                        "requestId": exit_response.get("requestId"),
                        **quote_fee_fields(exit_response),
                    },
                },
                "route_fee_usdc_separately_deducted": 0.0,
                "route_fee_handling": "Jupiter documents platform fees as deducted from the /order quote; fee mint/rate metadata is recorded and no second route-fee debit is applied.",
                "realized_pnl_before_fees_usdc": round(pnl_before_fees, 9),
                "network_fee_lamports_per_signature": network_lamports_per_signature,
                "paper_signature_count": signature_count,
                "network_fee_total_lamports": network_lamports,
                "network_fee_usdc": round(network_fee_usdc, 12),
                "network_fee_basis": "fixed configured 5000 lamports per simulated signature, as requested",
                "priority_fee_estimate": priority_fee_estimate,
                "priority_fee_lamports_per_signature": priority_per_signature,
                "priority_fee_total_lamports": priority_lamports,
                "priority_fee_usdc": round(priority_fee_usdc, 12),
                "sol_usdc_conversion_quote": {
                    "input_lamports": str(sol_amount_raw),
                    "output_usdc_raw": str(sol_output_raw),
                    "sol_price_usdc_per_sol": round(sol_price_usdc, 9),
                    "retrieved_at_utc": sol_usdc_quote.get("retrieved_at_utc"),
                },
                "fee_debit_usdc": round(fee_debit, 12),
                "net_pnl_usdc": round(net_pnl, 12),
                "execution_enabled": False,
                "real_fill_recorded": False,
                "real_signature_present": False,
                "settled_at_utc": _utc(now),
            }
            result_event = self.journal.append("paper_result", payload, role="RECORDER")
            return {"status": "paper_settled_no_real_fill", "idempotent": False, "result": result_event["payload"]}

    def reconcile(self, plan_id: str, *, now_utc: str | None = None) -> dict[str, Any]:
        with self._exclusive():
            events = self._read()
            plan = _plan_snapshots(events).get(plan_id)
            if plan is None:
                raise ValueError(f"plan not found: {plan_id}")
            if plan.get("state") not in {"SUBMITTING", "UNRESOLVED"}:
                return {"status": "not_unresolved", "plan": plan, "retry_performed": False}
            if plan.get("state") == "SUBMITTING":
                plan = self._transition(
                    plan,
                    "UNRESOLVED",
                    "Restart/manual reconciliation found a durable claim without a recorded response; retain reservation and do not retry.",
                    now_utc=now_utc,
                    role="RECORDER",
                )
            submission = plan.get("paper_submission") or {}
            checked_at = now_utc or _utc()
            self.journal.append("reconciliation_check", {
                "plan_id": plan_id,
                "plan_version": plan.get("plan_version"),
                "paper_submission_id": submission.get("paper_submission_id"),
                "method": "local_journal_only",
                "external_status_lookup": False,
                "retry_performed": False,
                "state_remains": "UNRESOLVED",
                "reservation_retained": True,
                "checked_at_utc": checked_at,
                "execution_enabled": False,
            }, role="RECORDER")
            return {"status": "unresolved_no_retry", "plan": plan, "retry_performed": False, "reservation_retained": True}

    def reject(self, plan_id: str, reason: str, *, now_utc: str | None = None) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("a rejection reason is required")
        with self._exclusive():
            events = self._read()
            plan = _plan_snapshots(events).get(plan_id)
            if plan is None:
                raise ValueError(f"plan not found: {plan_id}")
            plan["operator_rejection_reason"] = reason[:500]
            return self._transition(plan, "REJECTED", "Operator rejected the paper plan: " + reason[:300], now_utc=now_utc, role="OPERATOR")
