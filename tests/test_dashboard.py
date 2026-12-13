from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from memedesk.config import Settings
from memedesk.dashboard import ROLES, build_dashboard_payload
from memedesk.journal import EventJournal


class DashboardLedgerTests(unittest.TestCase):
    def test_empty_journal_shows_starting_balance_zero_pnl_and_no_win_rate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            data = build_dashboard_payload(journal, now_utc="2026-12-13T00:00:00Z")
            perf = data["performance"]
            self.assertEqual(perf["balance_usdc"], Settings().paper_starting_balance_usdc)
            self.assertEqual(perf["total_pnl_usdc"], 0.0)
            self.assertEqual(perf["closed_paper_trades"], 0)
            self.assertIsNone(perf["win_rate_pct"])
            self.assertFalse(perf["missing_results_assumed_zero"])
            self.assertTrue(perf["missing_results_excluded_from_metrics"])
            self.assertEqual(len(data["roles"]), 6)
            self.assertEqual([item["role"] for item in data["roles"]], [role for role, _ in ROLES])

    def test_complete_ledger_results_include_fees_in_balance_and_win_rate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("paper_result", {
                "realized_pnl_before_fees_usdc": 2.0,
                "fee_debit_usdc": 0.1,
                "data_classification": "PAPER_SETTLEMENT",
            }, role="RECORDER")
            journal.append("paper_trade_result", {
                "realized_pnl_before_fees_usdc": -1.0,
                "fee_debit_usdc": 0.1,
                "data_classification": "PAPER_SETTLEMENT",
            }, role="RECORDER")
            perf = build_dashboard_payload(journal, now_utc="2026-12-13T00:00:00Z")["performance"]
            self.assertEqual(perf["realized_pnl_before_fees_usdc"], 1.0)
            self.assertEqual(perf["fees_usdc"], 0.2)
            self.assertEqual(perf["total_pnl_usdc"], 0.8)
            self.assertEqual(perf["balance_usdc"], Settings().paper_starting_balance_usdc + perf["total_pnl_usdc"])
            self.assertEqual(perf["balance_usdc"], 10.8)
            self.assertEqual(perf["closed_paper_trades"], 2)
            self.assertEqual(perf["wins"], 1)
            self.assertEqual(perf["losses"], 1)
            self.assertEqual(perf["win_rate_pct"], 50.0)
            self.assertEqual(len(perf["balance_curve"]), 3)

    def test_synthetic_fixture_result_is_excluded_from_performance(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("paper_result", {
                "realized_pnl_before_fees_usdc": 99.0,
                "fee_debit_usdc": 0.0,
                "data_classification": "SYNTHETIC_FIXTURE_ONLY",
            }, role="RECORDER")
            perf = build_dashboard_payload(journal, now_utc="2026-12-13T00:00:00Z")["performance"]
            self.assertEqual(perf["fixture_results_excluded"], 1)
            self.assertEqual(perf["total_pnl_usdc"], 0.0)
            self.assertEqual(perf["closed_paper_trades"], 0)
            self.assertIsNone(perf["win_rate_pct"])


if __name__ == "__main__":
    unittest.main()
