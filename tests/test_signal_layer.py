from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from memedesk.config import Settings, USDC_SOLANA_MINT
from memedesk.dashboard import build_dashboard_payload
from memedesk.journal import EventJournal
from memedesk.signal_layer import SOL_MINT, SignalScanner, evaluate_position_mark, score_candidate, screen_pool
from memedesk.dexscreener import utc_now


MINT = "Stage4Mint111111111111111111111111111111111"
POOL = "Stage4Pool111111111111111111111111111111111"
NOW = datetime(2026, 12, 13, 7, 30, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat().replace("+00:00", "Z")


def pair_fixture(*, mint: str = MINT, liquidity: float = 500_000.0) -> dict:
    return {
        "chainId": "solana",
        "dexId": "fixture-dex",
        "pairAddress": POOL,
        "baseToken": {"address": mint, "symbol": "FIX", "name": "Fixture Token"},
        "quoteToken": {"address": USDC_SOLANA_MINT, "symbol": "USDC"},
        "pairCreatedAt": int((NOW - timedelta(hours=1)).timestamp() * 1000),
        "liquidity": {"usd": liquidity},
        "txns": {"h1": {"buys": 15, "sells": 15}},
        "volume": {"h1": 100_000},
        "boosts": {"active": 6},
        "info": {"socials": [{"url": f"https://social.example/{i}"} for i in range(4)], "websites": []},
    }


def complete_onchain_evidence() -> dict:
    return {
        "lp_lock_status": "locked",
        "holder_distribution": {
            "top10_concentration_pct": 10.0,
            "holder_count_growth_pct": 50.0,
            "pool_and_escrow_exclusions_verified": True,
        },
    }


class ScoreBoundaryTests(unittest.TestCase):
    def test_score_threshold_boundary_and_module_caps(self) -> None:
        pair = pair_fixture()
        exact = replace(Settings(), signal_score_threshold=69.0)
        over = replace(Settings(), signal_score_threshold=69.01)
        scored = score_candidate(pair, mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=exact)
        self.assertEqual(scored["total_score"], 69.0)
        self.assertTrue(scored["threshold_met"])
        self.assertFalse(score_candidate(pair, mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=over)["threshold_met"])
        self.assertTrue(all(module["score"] is None or 0 <= module["score"] <= 20 for module in scored["modules"].values()))
        self.assertIsNone(scored["modules"]["developer"]["score"])

    def test_module_weights_are_configurable_without_renormalizing_unknown_modules(self) -> None:
        weighted = replace(Settings(), signal_weights={
            "developer": 30.0, "liquidity": 17.5, "holders": 17.5, "volume": 17.5, "heat": 17.5,
        })
        scored = score_candidate(pair_fixture(), mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=weighted)
        self.assertEqual(scored["total_score"], 60.38)
        self.assertEqual(scored["weights_pct"]["developer"], 30.0)
        self.assertEqual(scored["known_weight_pct"], 60.38)

    def test_unknown_holder_and_developer_evidence_never_earns_points(self) -> None:
        pair = pair_fixture(liquidity=100_000)
        onchain = {"top_10_token_account_concentration_pct": 1.0}
        scored = score_candidate(pair, mint=MINT, discovery={}, onchain=onchain)
        holders = scored["modules"]["holders"]
        self.assertIsNone(holders["score"])
        self.assertEqual(holders["status"], "unknown")
        self.assertEqual(holders["evidence"]["top_10_token_account_concentration_lower_bound_pct"], 1.0)
        self.assertIsNone(holders["evidence"].get("proxy_points_out_of_6"))
        self.assertIsNone(scored["modules"]["developer"]["score"])
        self.assertLess(scored["known_weight_pct"], 100)
        self.assertTrue(scored["score_is_conservative_lower_bound"])

    def test_unverified_pool_exclusions_make_holder_distribution_unknown(self) -> None:
        scored = score_candidate(
            pair_fixture(), mint=MINT,
            onchain={"holder_distribution": {"top10_concentration_pct": 5, "holder_count_growth_pct": 100, "pool_and_escrow_exclusions_verified": False}},
        )
        self.assertIsNone(scored["modules"]["holders"]["score"])
        self.assertIn("pool/escrow", scored["modules"]["holders"]["unknown_reason"])


class PositionRiskTests(unittest.TestCase):
    def test_net_stop_loss_triggers_at_or_below_configured_threshold(self) -> None:
        result = evaluate_position_mark(
            {"entry_debit_usdc": 5.0, "entry_fee_usdc": 0.01},
            current_exit_value_usdc=4.315,
            expected_exit_fee_usdc=0.01,
            stop_loss_pct=-14.0,
            take_profit_pct=20.0,
        )
        self.assertEqual(result["exit_reason"], "STOP_LOSS")
        self.assertLessEqual(result["return_pct"], -14.0)
        self.assertFalse(result["execution_enabled"])

    def test_net_take_profit_and_open_ranges(self) -> None:
        position = {"entry_debit_usdc": 5.0, "entry_fee_usdc": 0.01}
        profit = evaluate_position_mark(position, current_exit_value_usdc=6.04, expected_exit_fee_usdc=0.01)
        open_mark = evaluate_position_mark(position, current_exit_value_usdc=5.2, expected_exit_fee_usdc=0.01)
        self.assertEqual(profit["exit_reason"], "TAKE_PROFIT")
        self.assertEqual(open_mark["status"], "open")
        self.assertIsNone(open_mark["exit_reason"])

    def test_existing_position_blocks_second_position_before_any_quote(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            def no_quote(*args, **kwargs):
                raise AssertionError("blocked single-position path must not request a quote")
            scanner = SignalScanner(journal, quote_fetcher=no_quote)
            candidate = {"score": 70.0, "mint": MINT, "pool_address": POOL, "signal_id": "s1"}
            result = scanner._attempt_open(
                candidate, {}, active_positions=[{"position_id": "open-1", "mint": "another-mint"}],
                current_events=[], allow_new_positions=True, now_utc=NOW_ISO,
            )
            self.assertFalse(result["position_opened"])
            self.assertEqual(result["risk_decision"], "BLOCKED")
            self.assertIn("maximum one open paper position", result["risk_blockers"][0])

    def test_stage3_plan_reservation_blocks_signal_position(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("plan_state_transition", {"plan_id": "plan-1", "to_state": "SIZED"}, role="COORDINATOR")
            scanner = SignalScanner(journal)
            candidate = {"score": 70.0, "mint": MINT, "pool_address": POOL, "signal_id": "s2"}
            result = scanner._attempt_open(
                candidate, {}, active_positions=[], current_events=journal.read_events(),
                allow_new_positions=True, now_utc=NOW_ISO,
            )
            self.assertFalse(result["position_opened"])
            self.assertEqual(result["risk_decision"], "BLOCKED")
            self.assertIn("Stage 3 plan", result["risk_blockers"][0])

    def test_complete_quote_gate_opens_only_a_local_paper_position(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            settings = Settings()

            def envelope(input_mint: str, output_mint: str, amount: int, out_amount: int) -> dict:
                return {
                    "provider": "Jupiter",
                    "request": {"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount)},
                    "response": {
                        "inputMint": input_mint, "outputMint": output_mint,
                        "inAmount": str(amount), "outAmount": str(out_amount),
                        "otherAmountThreshold": str(int(out_amount * 0.995)),
                        "priceImpactPct": "0.001", "router": "fixture-router",
                        "transaction": None, "taker": None,
                    },
                    "retrieved_at_utc": utc_now(),
                    "transaction_requested": False,
                    "execution_enabled": False,
                }

            def quote_fetcher(input_mint: str, output_mint: str, amount: int) -> dict:
                if input_mint == settings.quote_asset_mint and output_mint == MINT:
                    return envelope(input_mint, output_mint, amount, 1_000_000)
                if input_mint == MINT and output_mint == settings.quote_asset_mint:
                    return envelope(input_mint, output_mint, amount, 4_900_000)
                if input_mint == SOL_MINT and output_mint == settings.quote_asset_mint:
                    return envelope(input_mint, output_mint, amount, 100_000_000)
                raise AssertionError(f"unexpected quote direction: {input_mint} -> {output_mint}")

            observation = {
                "source": "SYNTHETIC_FIXTURE_ONLY",
                "source_url": "fixture://SYNTHETIC_FIXTURE_ONLY",
                "chain_id": "solana", "mint": MINT, "pool_address": POOL,
                "observed_at_utc": utc_now(), "provider_updated_at_utc": utc_now(),
                "timestamp_kind": "SYNTHETIC_FIXTURE_ONLY",
                "quote_mint": settings.quote_asset_mint,
                "pool_age_seconds_at_observation": 3_600,
                "pool_liquidity_usd": 500_000,
                "token_program": "fixture-token-program",
                "mint_authority": "none_verified", "freeze_authority": "none_verified",
                "token_extensions": [],
                "holder_distribution": {"top10_concentration_pct": 10, "pool_and_escrow_exclusions_verified": True},
            }
            candidate = {
                "signal_id": "fixture-signal-pass", "score": 69.0, "mint": MINT,
                "pool_address": POOL, "ticker_display_only": "FIX",
                "modules": {"fixture": "SYNTHETIC_FIXTURE_ONLY"},
            }
            scanner = SignalScanner(
                journal, settings, quote_fetcher=quote_fetcher,
                priority_fee_estimator=lambda cfg: {"lamports_per_signature": 0, "basis": "SYNTHETIC_FIXTURE_ONLY", "sample_count": 0},
            )
            result = scanner._attempt_open(
                candidate, observation, active_positions=[], current_events=[],
                allow_new_positions=True, now_utc=utc_now(),
            )
            events = journal.read_events()
            self.assertTrue(result["position_opened"], result)
            self.assertEqual(result["challenger_decision"], "PASS")
            self.assertEqual(result["risk_decision"], "SIZED")
            opened = next(event["payload"] for event in events if event["event_type"] == "paper_position_opened")
            self.assertEqual(opened["entry_debit_usdc"], 5.0)
            self.assertFalse(opened["execution_enabled"])
            self.assertFalse(opened["transaction_requested"])
            self.assertFalse(opened["real_signature_present"])
            self.assertFalse(opened["real_fill_recorded"])
            self.assertEqual(journal.verify()["record_count"], len(events))


class PoolScreenAndScanTests(unittest.TestCase):
    def test_pool_screen_requires_chain_age_and_configured_liquidity(self) -> None:
        pair = pair_fixture(liquidity=50_000)
        passed = screen_pool(pair, mint=MINT, now_utc=NOW_ISO)
        self.assertTrue(passed["passed"])
        pair["liquidity"]["usd"] = 49_999.99
        rejected = screen_pool(pair, mint=MINT, now_utc=NOW_ISO)
        self.assertFalse(rejected["passed"])
        self.assertIn("liquidity_below_minimum", rejected["reasons"])

    def test_scan_journals_counts_and_respects_configured_mint_cap(self) -> None:
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        profile = {"chainId": "solana", "tokenAddress": MINT, "links": []}
        pair = {
            "chainId": "solana", "dexId": "fixture-dex", "pairAddress": POOL,
            "baseToken": {"address": MINT, "symbol": "FIX"},
            "quoteToken": {"address": USDC_SOLANA_MINT, "symbol": "USDC"},
            "pairCreatedAt": int((now - timedelta(hours=1)).timestamp() * 1000),
            "liquidity": {"usd": 100_000}, "txns": {"h1": {"buys": 2, "sells": 1}},
            "volume": {"h1": 5_000}, "info": {"socials": [], "websites": []},
        }
        def result(items, url):
            return SimpleNamespace(pairs=items, http_status=200, source_url=url, response_ms=1.0, response_received_at_utc=stamp)
        class FakeDex:
            def latest_token_profiles(self): return result([profile], "fixture://profiles")
            def recent_token_profiles(self): return result([], "fixture://updates")
            def latest_token_boosts(self): return result([], "fixture://boosts")
            def top_token_boosts(self): return result([], "fixture://top-boosts")
            def token_pairs(self, mint): return result([pair], "fixture://pairs")
        class FakeRpc:
            def mint_facts(self, mint): return {"rpc_errors": ["fixture unknown"]}
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            settings = replace(Settings(), signal_max_mints_per_scan=1)
            scanner = SignalScanner(journal, settings, dex_client=FakeDex(), rpc_client=FakeRpc(), quote_fetcher=lambda *a, **k: self.fail("unexpected quote"))
            summary = scanner.scan_once(max_mints=99)
            self.assertEqual(summary["discovery_mints_selected"], 1)
            self.assertEqual(summary["pools_received"], 1)
            self.assertEqual(summary["pools_scanned"], 1)
            self.assertEqual(summary["pools_passed_age_liquidity"], 1)
            self.assertEqual(summary["candidates_scored"], 1)
            self.assertEqual(summary["shortlist_count"], 0)
            events = journal.read_events()
            self.assertEqual(events[-1]["event_type"], "signal_scan")
            self.assertEqual(events[-1]["payload"]["scan_id"], summary["scan_id"])
            self.assertEqual(events[-2]["event_type"], "signal_score")
            self.assertTrue(journal.verify()["ok"])

    def test_dashboard_payload_exposes_latest_scan_candidates_and_floating_pnl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            journal.append("signal_scan", {"scan_id": "scan-1", "pools_scanned": 3, "shortlist_count": 0, "score_distribution": {"0-19": 1}}, role="SPOTTER")
            modules = {name: {"score": None, "status": "unknown", "evidence_coverage_pct": 0} for name in ("developer", "liquidity", "holders", "volume", "heat")}
            journal.append("signal_score", {"mint": MINT, "score": 12.5, "modules": modules, "challenger_decision": "not_run_below_score_threshold"}, role="SPOTTER")
            journal.append("signal_score", {"mint": "fixture-mint", "score": 99, "label": "SYNTHETIC_FIXTURE_ONLY"}, role="SPOTTER")
            journal.append("paper_position_opened", {"position_id": "pos-1", "mint": MINT, "ticker_display_only": "FIX", "entry_debit_usdc": 5, "entry_fee_usdc": 0.01, "token_amount_raw": 1000}, role="ORDER OPERATOR")
            journal.append("paper_position_mark", {"position_id": "pos-1", "status": "open", "floating_pnl_usdc": -0.4, "return_pct": -8.0}, role="RISK MANAGER")
            data = build_dashboard_payload(journal, now_utc=NOW_ISO)
            signals = data["signals"]
            self.assertEqual(signals["latest_scan"]["scan_id"], "scan-1")
            self.assertEqual(signals["recent_candidates"][0]["score"], 12.5)
            self.assertEqual(signals["open_position_count"], 1)
            self.assertEqual(signals["floating_pnl_usdc"], -0.4)
            self.assertTrue(signals["read_only"])


if __name__ == "__main__":
    unittest.main()
