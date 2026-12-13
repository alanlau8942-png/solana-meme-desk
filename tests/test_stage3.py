from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from memedesk.challenger import challenge_raw_evidence
from memedesk.config import Settings
from memedesk.journal import EventJournal, JournalError
from memedesk.plans import PlanStore
from memedesk.stage2 import _risk_ledger


MINT = "SyntheticMint111111111111111111111111111111"
FAKE_MINT = "CopiedTickerWrongMint111111111111111111111"
POOL = "SyntheticPool11111111111111111111111111111"
NOW = datetime(2026, 12, 13, 0, 0, 30, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat().replace("+00:00", "Z")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_quote(*, side: str, input_mint: str, output_mint: str, input_amount: float,
                output_amount: float, at: str = iso(NOW - timedelta(seconds=5)),
                route_available: bool = True) -> dict:
    return {
        "source": "SYNTHETIC_FIXTURE_ONLY",
        "quote_time_utc": at,
        "side": side,
        "input_mint": input_mint,
        "output_mint": output_mint,
        "input_amount": input_amount,
        "output_amount": output_amount,
        "minimum_output_amount": output_amount * 0.995,
        "price_impact_bps": 40,
        "route_id": "fixture-route-1",
        "route_available": route_available,
    }


def signal_and_observation(*, signal_mint: str = MINT, observation_mint: str = MINT,
                           source_url: str = "fixture://SYNTHETIC_FIXTURE_ONLY") -> tuple[dict, dict]:
    entry = valid_quote(
        side="buy", input_mint=Settings().quote_asset_mint, output_mint=observation_mint,
        input_amount=5.0, output_amount=1_000_000.0,
    )
    exit_quote = valid_quote(
        side="sell", input_mint=observation_mint, output_mint=Settings().quote_asset_mint,
        input_amount=1_000_000.0, output_amount=4.9,
    )
    signal = {
        "signal_id": "fixture-signal-001",
        "chain_id": "solana",
        "mint": signal_mint,
        "pool_address": POOL,
        "venue": "fixture-dex",
        "source": "SYNTHETIC_FIXTURE_ONLY",
        "observed_at_utc": NOW_ISO,
        "trigger_types": ["fixture_trigger"],
    }
    observation = {
        "source": "SYNTHETIC_FIXTURE_ONLY",
        "source_url": source_url,
        "chain_id": "solana",
        "mint": observation_mint,
        "ticker_display_only": "SAME",
        "pool_address": POOL,
        "venue": "fixture-dex",
        "quote_mint": Settings().quote_asset_mint,
        "observed_at_utc": NOW_ISO,
        "provider_updated_at_utc": iso(NOW - timedelta(seconds=5)),
        "timestamp_kind": "SYNTHETIC_FIXTURE_ONLY",
        "pool_age_seconds_at_observation": 10_000,
        "pool_liquidity_usd": 250_000.0,
        "token_program": "spl-token",
        "mint_authority": "none",
        "freeze_authority": "none",
        "token_extensions": [],
        "holder_distribution": {"top10_pct": 20, "pool_escrow_excluded": True},
        "entry_quote": entry,
        "exit_quote": exit_quote,
    }
    return signal, observation


def seed_signal(journal: EventJournal, *, wrong_mint: bool = False, thin_pool: bool = False) -> str:
    signal, observation = signal_and_observation(
        signal_mint=FAKE_MINT if wrong_mint else MINT,
        observation_mint=MINT,
    )
    if thin_pool:
        observation["pool_liquidity_usd"] = 250_000.0  # displayed total only; no executable-depth proof
        observation["entry_quote"] = None
        observation["exit_quote"] = None
    observation_record = journal.append("market_observation", observation, role="SPOTTER")
    signal["source_observation_event_id"] = observation_record["event_id"]
    journal.append("spotter_signal", signal, role="SPOTTER")
    return signal["signal_id"]


def sized_assessment(signal_id: str = "fixture-signal-001", *, amount: float = 2.8) -> dict:
    signal, observation = signal_and_observation()
    signal["signal_id"] = signal_id
    return {
        "signal": signal,
        "observation": observation,
        "researcher": {"status": "READY_FOR_CHALLENGE", "thesis": "SYNTHETIC_FIXTURE_ONLY thesis", "expiry_utc": "2026-12-13T00:15:30Z", "missing_evidence": []},
        "challenger": {"decision": "PASS", "failed_checks": [], "reason": "SYNTHETIC_FIXTURE_ONLY checks passed", "researcher_can_override": False},
        "risk_manager": {
            "decision": "SIZED", "paper_plan_size_usdc": amount, "requested_debit_usdc": 5.0,
            "caps_usdc": {"pre_market_risk_cap": 5.0, "policy_cap_after_requested_amount": amount},
            "blockers": [], "limits_are_monotone": True,
        },
        "data_classification": "SYNTHETIC_FIXTURE_ONLY",
        "execution_enabled": False,
    }


def make_sized_plan(journal: EventJournal, *, signal_id: str = "fixture-signal-001", amount: float = 2.8) -> tuple[PlanStore, dict]:
    seed_signal(journal)
    store = PlanStore(journal)
    result = store.record_assessment(signal_id, sized_assessment(signal_id, amount=amount), now_utc=NOW_ISO)
    return store, result["plan"]


def jupiter_quote_envelope(*, input_mint: str, output_mint: str, input_amount: int,
                           output_amount: int, retrieved_at: str, include_fees: bool = False) -> dict:
    response = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "inAmount": str(input_amount),
        "outAmount": str(output_amount),
    }
    if include_fees:
        response["feeBps"] = 10
        response["platformFee"] = {"amount": "100", "feeMint": output_mint}
    return {
        "provider": "Jupiter",
        "endpoint": "GET /swap/v2/order (quote-only; no taker)",
        "retrieved_at_utc": retrieved_at,
        "request": {"inputMint": input_mint, "outputMint": output_mint, "amount": str(input_amount), "taker": None},
        "response": response,
        "data_classification": "PUBLIC_JUPITER_QUOTE_NOT_FILL",
        "transaction_requested": False,
        "execution_enabled": False,
    }


class QuoteAcceptanceTests(unittest.TestCase):
    def test_complete_fresh_synthetic_quotes_pass_all_challenger_checks(self) -> None:
        signal, observation = signal_and_observation()
        result = challenge_raw_evidence(signal, observation, now_utc=NOW_ISO)
        self.assertEqual(result["decision"], "PASS")
        self.assertEqual(result["failed_checks"], [])

    def test_same_ticker_wrong_mint_is_vetoed_by_identity_not_label(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            signal_id = seed_signal(journal, wrong_mint=True)
            result = PlanStore(journal).review_signal(signal_id, now_utc=NOW_ISO)
            self.assertEqual(result["plan"]["state"], "VETOED")
            self.assertIn("chain_mint_pool_identity", result["plan"]["challenger"]["failed_checks"])
            self.assertEqual(result["plan"]["ticker_display_only"], "SAME")

    def test_high_displayed_liquidity_without_executable_quotes_is_vetoed(self) -> None:
        signal, observation = signal_and_observation()
        observation["pool_liquidity_usd"] = 999_999.0
        observation["entry_quote"] = None
        observation["exit_quote"] = None
        result = challenge_raw_evidence(signal, observation, now_utc=NOW_ISO)
        self.assertEqual(result["decision"], "VETO")
        self.assertIn("entry_quote", result["failed_checks"])
        self.assertIn("exit_quote", result["failed_checks"])
        displayed = next(item for item in result["checks"] if item["check"] == "displayed_liquidity_screen")
        self.assertFalse(displayed["evidence"]["is_executable_depth"])

    def test_stale_entry_quote_is_rejected(self) -> None:
        signal, observation = signal_and_observation()
        observation["entry_quote"] = valid_quote(
            side="buy", input_mint=Settings().quote_asset_mint, output_mint=MINT,
            input_amount=5.0, output_amount=1_000_000.0,
            at=iso(NOW - timedelta(seconds=120)),
        )
        result = challenge_raw_evidence(signal, observation, now_utc=NOW_ISO)
        self.assertEqual(result["decision"], "VETO")
        self.assertIn("entry_quote_freshness", result["failed_checks"])

    def test_quote_minimum_output_cannot_exceed_slippage_cap(self) -> None:
        signal, observation = signal_and_observation()
        observation["entry_quote"]["minimum_output_amount"] = 900_000.0
        result = challenge_raw_evidence(signal, observation, now_utc=NOW_ISO)
        self.assertEqual(result["decision"], "VETO")
        self.assertIn("entry_quote_slippage", result["failed_checks"])

    def test_blocked_exit_route_is_vetoed_even_with_a_displayed_price(self) -> None:
        signal, observation = signal_and_observation()
        observation["exit_quote"] = valid_quote(
            side="sell", input_mint=MINT, output_mint=Settings().quote_asset_mint,
            input_amount=1_000_000.0, output_amount=4.9, route_available=False,
        )
        result = challenge_raw_evidence(signal, observation, now_utc=NOW_ISO)
        self.assertEqual(result["decision"], "VETO")
        self.assertIn("exit_quote_route", result["failed_checks"])


class PlanLifecycleAcceptanceTests(unittest.TestCase):
    def test_repeated_signal_is_idempotent_and_veto_cannot_be_approved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            signal_id = seed_signal(journal, wrong_mint=True)
            store = PlanStore(journal)
            first = store.review_signal(signal_id, now_utc=NOW_ISO)
            count_after_first = len(journal.read_events())
            second = store.review_signal(signal_id, now_utc=NOW_ISO)
            self.assertTrue(second["idempotent"])
            self.assertEqual(len(journal.read_events()), count_after_first)
            self.assertEqual(first["plan"]["state"], "VETOED")
            with self.assertRaisesRegex(ValueError, "only a SIZED"):
                store.approve(first["plan"]["plan_id"], now_utc=NOW_ISO)

    def test_risk_manager_reduced_size_is_preserved_in_preview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal, amount=2.8)
            self.assertEqual(plan["state"], "SIZED")
            self.assertEqual(plan["order_preview"]["debit_cap_usdc"], 2.8)
            self.assertLessEqual(plan["order_preview"]["debit_cap_usdc"], Settings().max_order_debit_usdc)
            self.assertFalse(plan["order_preview"]["transaction_built"])
            self.assertEqual(plan["data_classification"], "SYNTHETIC_FIXTURE_ONLY")

    def test_risk_ledger_releases_finished_plan_but_keeps_unresolved_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("risk_decision", {"signal_id": "done", "mint": MINT, "decision": "SIZED", "paper_plan_size_usdc": 2.0}, role="RISK MANAGER")
            journal.append("risk_decision", {"signal_id": "pending", "mint": MINT, "decision": "SIZED", "paper_plan_size_usdc": 3.0}, role="RISK MANAGER")
            journal.append("plan_state_transition", {"signal_id": "done", "to_state": "PAPER_SIMULATED", "plan": {"signal_id": "done", "state": "PAPER_SIMULATED"}})
            journal.append("plan_state_transition", {"signal_id": "pending", "to_state": "UNRESOLVED", "plan": {"signal_id": "pending", "state": "UNRESOLVED"}})
            ledger = _risk_ledger(journal.read_events(), MINT, NOW_ISO)
            self.assertEqual(ledger["committed_order_reservations_usdc"], 3.0)
            self.assertEqual(ledger["pending_token_reservation_usdc"], 3.0)
            self.assertEqual(ledger["open_plans_count"], 1)

    def test_expired_local_approval_is_never_submitted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            result = store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=61)))
            self.assertEqual(result["plan"]["state"], "EXPIRED")
            self.assertIsNone(result["plan"].get("paper_submission"))
            self.assertFalse(any(e["event_type"] == "paper_submission_claimed" for e in journal.read_events()))

    def test_two_concurrent_paper_submits_create_one_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            when = iso(NOW + timedelta(seconds=10))
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: store.paper_submit(plan["plan_id"], now_utc=when), range(2)))
            claims = [e for e in journal.read_events() if e["event_type"] == "plan_state_transition" and (e["payload"].get("to_state") == "SUBMITTING")]
            self.assertEqual(len(claims), 1)
            self.assertEqual(results[0]["plan"]["paper_submission"]["paper_submission_id"], results[1]["plan"]["paper_submission"]["paper_submission_id"])
            self.assertEqual(store.get_plan(plan["plan_id"])["state"], "PAPER_SIMULATED")
            self.assertFalse(store.get_plan(plan["plan_id"])["real_fill_recorded"])

    def test_lost_response_restarts_as_same_unresolved_claim_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            journal = EventJournal(path)
            store, plan = make_sized_plan(journal, amount=3.0)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            first = store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=10)), simulate_lost_response=True)
            submission_id = first["plan"]["paper_submission"]["paper_submission_id"]
            self.assertEqual(first["plan"]["state"], "UNRESOLVED")
            restarted = PlanStore(EventJournal(path))
            after_restart = restarted.get_plan(plan["plan_id"])
            reconciled = restarted.reconcile(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=20)))
            repeated = restarted.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=30)))
            self.assertEqual(after_restart["paper_submission"]["paper_submission_id"], submission_id)
            self.assertEqual(reconciled["status"], "unresolved_no_retry")
            self.assertEqual(repeated["plan"]["paper_submission"]["paper_submission_id"], submission_id)
            self.assertEqual(restarted.status(now_utc=NOW_ISO)["open_reservation_usdc"], 3.0)
            self.assertEqual(sum(e["event_type"] == "reconciliation_check" for e in journal.read_events()), 1)

    def test_journal_failure_blocks_approval_transition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            original_append = journal.append

            def fail_transition(event_type: str, payload: dict, *, role: str = "RECORDER"):
                if event_type == "plan_state_transition" and (payload or {}).get("to_state") == "AWAITING_OPERATOR_APPROVAL":
                    raise JournalError("injected journal failure; progression paused")
                return original_append(event_type, payload, role=role)

            journal.append = fail_transition  # type: ignore[method-assign]
            with self.assertRaisesRegex(JournalError, "progression paused"):
                store.approve(plan["plan_id"], now_utc=NOW_ISO)
            journal.append = original_append  # type: ignore[method-assign]
            restarted = PlanStore(EventJournal(Path(directory) / "events.jsonl"))
            self.assertEqual(restarted.get_plan(plan["plan_id"])["state"], "SIZED")
            self.assertTrue(restarted.status(now_utc=NOW_ISO)["journal_failure_halt"])
            with self.assertRaisesRegex(ValueError, "halted after journal failure"):
                restarted.approve(plan["plan_id"], now_utc=NOW_ISO)
            restarted.set_pause(False, now_utc=iso(NOW + timedelta(seconds=1)))
            self.assertFalse(restarted.status(now_utc=NOW_ISO)["journal_failure_halt"])
            self.assertEqual(journal.verify()["record_count"], len(journal.read_events()))

    def test_crash_after_durable_submit_claim_reconciles_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal, amount=3.0)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            original_append = journal.append

            def fail_after_claim(event_type: str, payload: dict, *, role: str = "RECORDER"):
                if event_type == "plan_state_transition" and (payload or {}).get("to_state") == "PAPER_SIMULATED":
                    raise JournalError("injected crash after durable local claim")
                return original_append(event_type, payload, role=role)

            journal.append = fail_after_claim  # type: ignore[method-assign]
            with self.assertRaisesRegex(JournalError, "durable local claim"):
                store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=5)))
            journal.append = original_append  # type: ignore[method-assign]
            restarted = PlanStore(EventJournal(Path(directory) / "events.jsonl"))
            self.assertEqual(restarted.get_plan(plan["plan_id"])["state"], "SUBMITTING")
            reconciled = restarted.reconcile(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=10)))
            self.assertEqual(reconciled["status"], "unresolved_no_retry")
            self.assertEqual(reconciled["plan"]["state"], "UNRESOLVED")
            submission_id = reconciled["plan"]["paper_submission"]["paper_submission_id"]
            repeated = restarted.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=20)))
            self.assertEqual(repeated["plan"]["paper_submission"]["paper_submission_id"], submission_id)
            self.assertEqual(sum(
                e["event_type"] == "plan_state_transition" and (e["payload"] or {}).get("to_state") == "SUBMITTING"
                for e in journal.read_events()
            ), 1)
            restarted.set_pause(False, now_utc=iso(NOW + timedelta(seconds=30)))

    def test_pause_blocks_new_plan_approval_and_resume_is_audited(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            store.set_pause(True, "fixture acceptance pause", now_utc=NOW_ISO)
            with self.assertRaisesRegex(ValueError, "desk is paused"):
                store.approve(plan["plan_id"], now_utc=NOW_ISO)
            self.assertTrue(store.status(now_utc=NOW_ISO)["paused"])
            store.set_pause(False, now_utc=iso(NOW + timedelta(seconds=1)))
            self.assertFalse(store.status(now_utc=NOW_ISO)["paused"])
            self.assertEqual(sum(e["event_type"] == "pause_control" for e in journal.read_events()), 2)

    def test_fixture_plan_does_not_claim_a_real_fill_or_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            result = store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=5)))
            final = result["plan"]
            self.assertEqual(final["state"], "PAPER_SIMULATED")
            self.assertNotEqual(final["state"], "CONFIRMED")
            self.assertFalse(final["paper_submission"]["network_request_made"])
            self.assertIsNone(final["paper_submission"]["transaction_signature"])
            self.assertFalse(final["paper_submission"]["fill_recorded"])


class PaperSettlementCostTests(unittest.TestCase):
    def _settle(self, directory: str, *, entry_retrieved_at: str = NOW_ISO) -> dict:
        journal = EventJournal(Path(directory) / "events.jsonl")
        store, plan = make_sized_plan(journal)
        store.approve(plan["plan_id"], now_utc=NOW_ISO)
        store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=5)))
        quote_asset = Settings().quote_asset_mint
        entry = jupiter_quote_envelope(
            input_mint=quote_asset, output_mint=MINT, input_amount=2_800_000,
            output_amount=100_000, retrieved_at=entry_retrieved_at,
        )
        exit_quote = jupiter_quote_envelope(
            input_mint=MINT, output_mint=quote_asset, input_amount=100_000,
            output_amount=2_900_000, retrieved_at=iso(NOW + timedelta(seconds=10)), include_fees=True,
        )
        sol_quote = jupiter_quote_envelope(
            input_mint="So11111111111111111111111111111111111111112",
            output_mint=quote_asset, input_amount=1_000_000_000, output_amount=100_000_000,
            retrieved_at=iso(NOW + timedelta(seconds=10)),
        )
        result = store.settle_paper(
            plan["plan_id"], entry_quote=entry, exit_quote=exit_quote,
            sol_usdc_quote=sol_quote,
            priority_fee_estimate={"lamports_per_signature": 2_500, "basis": "unit_test_rpc"},
            now_utc=iso(NOW + timedelta(seconds=10)),
        )
        return result["result"]

    def test_jupiter_out_amount_is_used_verbatim_and_fees_are_not_double_charged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self._settle(directory)
            self.assertEqual(result["entry_quote_output_token_raw"], "100000")
            self.assertEqual(result["simulated_entry_token_amount_raw"], "100000")
            self.assertIn("no additional slippage haircut", result["out_amount_policy"])
            self.assertEqual(result["jupiter_quote_fee_metadata"]["entry"]["fee_fields_present"], False)
            self.assertEqual(result["jupiter_quote_fee_metadata"]["exit"]["fee_fields_present"], True)
            self.assertTrue(result["jupiter_quote_fee_metadata"]["entry"]["quote_amounts_used_verbatim"])
            self.assertTrue(result["jupiter_quote_fee_metadata"]["exit"]["quote_amounts_used_verbatim"])
            self.assertFalse(result["jupiter_quote_fee_metadata"]["exit"]["subtracted_again"])
            self.assertEqual(result["route_fee_usdc_separately_deducted"], 0.0)
            self.assertEqual(result["paper_signature_count"], 2)
            self.assertEqual(result["network_fee_total_lamports"], 10_000)
            self.assertEqual(result["priority_fee_total_lamports"], 5_000)
            self.assertAlmostEqual(result["realized_pnl_before_fees_usdc"], 0.1)
            self.assertAlmostEqual(result["fee_debit_usdc"], 0.0015)
            self.assertAlmostEqual(result["net_pnl_usdc"], 0.0985)
            self.assertFalse(result["real_fill_recorded"])

    def test_stale_entry_jupiter_quote_is_rejected_before_settlement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "entry quote is stale"):
                self._settle(directory, entry_retrieved_at=iso(NOW - timedelta(seconds=60)))
            journal = EventJournal(Path(directory) / "events.jsonl")
            self.assertFalse(any(event["event_type"] == "paper_result" for event in journal.read_events()))

    def test_exit_input_must_match_jupiter_entry_out_amount_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            store, plan = make_sized_plan(journal)
            store.approve(plan["plan_id"], now_utc=NOW_ISO)
            store.paper_submit(plan["plan_id"], now_utc=iso(NOW + timedelta(seconds=5)))
            quote_asset = Settings().quote_asset_mint
            entry = jupiter_quote_envelope(input_mint=quote_asset, output_mint=MINT,
                input_amount=2_800_000, output_amount=100_000, retrieved_at=NOW_ISO)
            exit_quote = jupiter_quote_envelope(input_mint=MINT, output_mint=quote_asset,
                input_amount=99_999, output_amount=2_900_000, retrieved_at=iso(NOW + timedelta(seconds=10)))
            sol_quote = jupiter_quote_envelope(input_mint="So11111111111111111111111111111111111111112",
                output_mint=quote_asset, input_amount=1_000_000_000, output_amount=100_000_000,
                retrieved_at=iso(NOW + timedelta(seconds=10)))
            with self.assertRaisesRegex(ValueError, "exactly match Jupiter entry outAmount"):
                store.settle_paper(plan["plan_id"], entry_quote=entry, exit_quote=exit_quote,
                    sol_usdc_quote=sol_quote, priority_fee_estimate={"lamports_per_signature": 0},
                    now_utc=iso(NOW + timedelta(seconds=10)))


if __name__ == "__main__":
    unittest.main()
