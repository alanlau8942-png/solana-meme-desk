from __future__ import annotations

from datetime import datetime, timedelta, timezone
import tempfile
from pathlib import Path
import unittest

from memedesk.challenger import challenge_raw_evidence
from memedesk.config import Settings
from memedesk.journal import EventJournal, JournalError
from memedesk.risk_manager import calculate_risk
from memedesk.spotter import Spotter
from memedesk.stage2 import _risk_ledger, review_signal


MINT = "SyntheticMint111111111111111111111111111111"
POOL = "SyntheticPool11111111111111111111111111111"
T0 = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)


def pair(*, buys: int, sells: int, volume: float, liquidity: float = 120_000.0) -> dict:
    created = T0 - timedelta(days=100)
    return {
        "chainId": "solana",
        "dexId": "fixture-dex",
        "pairAddress": POOL,
        "baseToken": {"address": MINT, "name": "SYNTHETIC_FIXTURE_ONLY", "symbol": "FIX"},
        "quoteToken": {"address": "So11111111111111111111111111111111111111112", "name": "Wrapped SOL", "symbol": "SOL"},
        "priceUsd": "0.00000123",
        "pairCreatedAt": int(created.timestamp() * 1000),
        "volume": {"m5": volume, "h1": 500.0, "h24": 10_000.0},
        "txns": {"m5": {"buys": buys, "sells": sells}, "h1": {"buys": 10, "sells": 9}},
        "priceChange": {"m5": 6.2, "h1": 0.5},
        "liquidity": {"usd": liquidity, "base": 1_000_000.0, "quote": 100.0},
    }


def seeded_signal(journal: EventJournal) -> str:
    spotter = Spotter(journal, Settings())
    t0 = T0.isoformat().replace("+00:00", "Z")
    t1 = (T0 + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    spotter.process([pair(buys=1, sells=1, volume=20.0)], source_url="fixture://SYNTHETIC_FIXTURE_ONLY", observed_at_utc=t0)
    result = spotter.process([pair(buys=4, sells=3, volume=240.0)], source_url="fixture://SYNTHETIC_FIXTURE_ONLY", observed_at_utc=t1)
    assert result["signals_created"] == 1
    return result["signals"][0]["signal_id"]


class Stage2RoleTests(unittest.TestCase):
    def test_full_case_vetoes_missing_facts_and_risk_size_is_zero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            signal_id = seeded_signal(journal)
            result = review_signal(
                journal,
                signal_id,
                now_utc=(T0 + timedelta(seconds=35)).isoformat().replace("+00:00", "Z"),
            )
            self.assertEqual(result["researcher"]["status"], "UNDER_REVIEW")
            self.assertEqual(result["challenger"]["decision"], "VETO")
            self.assertFalse(result["challenger"]["researcher_can_override"])
            self.assertEqual(result["risk_manager"]["decision"], "BLOCKED")
            self.assertEqual(result["risk_manager"]["paper_plan_size_usdc"], 0.0)
            self.assertEqual(result["risk_manager"]["caps_usdc"]["pre_market_risk_cap"], 5.0)
            self.assertFalse(result["execution_enabled"])
            self.assertEqual(journal.verify()["record_count"], 7)

    def test_challenger_checks_raw_evidence_and_vetoes_missing_exit(self) -> None:
        signal = {"signal_id": "s1", "chain_id": "solana", "mint": MINT, "pool_address": POOL, "observed_at_utc": "2026-12-13T00:00:30Z"}
        observation = {
            "chain_id": "solana", "mint": MINT, "pool_address": POOL,
            "observed_at_utc": "2026-12-13T00:00:30Z", "quote_mint": Settings().quote_asset_mint,
            "pool_age_seconds_at_observation": 100_000, "pool_liquidity_usd": 100_000,
            "provider_updated_at_utc": "2026-12-13T00:00:30Z", "token_program": "spl-token",
            "mint_authority": None, "freeze_authority": None, "token_extensions": [],
            "holder_distribution": {"top10_pct": 20}, "entry_quote": {"out": "fixture"},
            "exit_quote": None,
        }
        decision = challenge_raw_evidence(signal, observation, now_utc="2026-12-13T00:00:35Z")
        self.assertEqual(decision["decision"], "VETO")
        self.assertIn("exit_quote", decision["failed_checks"])
        self.assertIn("mint_authority", decision["failed_checks"])
        stale = challenge_raw_evidence(signal, observation, now_utc="2026-12-13T00:01:30Z")
        self.assertIn("provider_source_freshness", stale["failed_checks"])

    def test_risk_reduces_size_to_balance_after_reserves(self) -> None:
        result = calculate_risk(
            {"decision": "PASS"},
            signal_id="fixture-signal",
            paper_balance_usdc=3.0,
            fee_reserve_usdc=0.1,
            network_reserve_usdc=0.1,
            entry_quote_verified=True,
            exit_quote_verified=True,
            quote_age_seconds=5.0,
            price_impact_bps=80.0,
            slippage_bps=50.0,
        )
        self.assertEqual(result["decision"], "SIZED")
        self.assertEqual(result["paper_plan_size_usdc"], 2.8)
        self.assertLessEqual(result["paper_plan_size_usdc"], Settings().max_order_debit_usdc)

    def test_veto_and_open_plan_limit_always_force_zero_size(self) -> None:
        inputs = {
            "signal_id": "fixture-signal", "paper_balance_usdc": 20.0,
            "entry_quote_verified": True, "exit_quote_verified": True,
            "quote_age_seconds": 1.0, "price_impact_bps": 10.0, "slippage_bps": 10.0,
        }
        vetoed = calculate_risk({"decision": "VETO"}, **inputs)
        self.assertEqual(vetoed["paper_plan_size_usdc"], 0.0)
        self.assertIn("CHALLENGER did not pass", vetoed["blockers"][0])
        one_open = calculate_risk({"decision": "PASS"}, open_plans_count=1, **inputs)
        self.assertEqual(one_open["paper_plan_size_usdc"], 0.0)
        self.assertIn("maximum open-plan count reached", one_open["blockers"])

    def test_journal_failure_stops_before_later_roles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            signal_id = seeded_signal(journal)
            original_append = journal.append

            def failing_append(event_type: str, payload: dict, *, role: str = "RECORDER"):
                if event_type == "research_thesis":
                    raise JournalError("injected append failure; progression paused")
                return original_append(event_type, payload, role=role)

            journal.append = failing_append  # type: ignore[method-assign]
            with self.assertRaisesRegex(JournalError, "progression paused"):
                review_signal(journal, signal_id, now_utc=(T0 + timedelta(seconds=35)).isoformat().replace("+00:00", "Z"))
            event_types = [event["event_type"] for event in journal.read_events()]
            self.assertNotIn("challenge_decision", event_types)
            self.assertNotIn("risk_decision", event_types)

    def test_invalid_risk_inputs_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            calculate_risk({"decision": "PASS"}, signal_id="x", paper_balance_usdc=-1.0)

    def test_daily_loss_limit_uses_net_pnl_and_does_not_double_count_fees(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("paper_result", {
                "realized_pnl_before_fees_usdc": 0.1,
                "fee_debit_usdc": 0.15,
                "net_pnl_usdc": -0.05,
            }, role="RECORDER")
            events = journal.read_events()
            ledger = _risk_ledger(events, MINT, events[-1]["timestamp_utc"])
            self.assertAlmostEqual(ledger["daily_realized_loss_usdc"], 0.05)
            self.assertAlmostEqual(ledger["daily_fee_debits_usdc"], 0.15)
            risk = calculate_risk(
                {"decision": "PASS"}, signal_id="fixture-net-loss",
                settings=Settings(daily_loss_limit_usdc=0.2),
                paper_balance_usdc=10.0, fee_reserve_usdc=0.1, network_reserve_usdc=0.1,
                daily_realized_loss_usdc=ledger["daily_realized_loss_usdc"],
                daily_fee_debits_usdc=ledger["daily_fee_debits_usdc"],
                entry_quote_verified=True, exit_quote_verified=True, quote_age_seconds=5.0,
                price_impact_bps=10.0, slippage_bps=10.0,
            )
            self.assertAlmostEqual(risk["caps_usdc"]["remaining_daily_loss_allowance"], 0.15)
            self.assertGreater(risk["paper_plan_size_usdc"], 0)


if __name__ == "__main__":
    unittest.main()
