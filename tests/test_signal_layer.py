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
        "developer_history": {
            "candidate_developer_identity": "ConfirmedDevFixture",
            "confirmed_developer_identity": "ConfirmedDevFixture",
            "developer_identity_confidence": "confirmed",
            "cross_token_rug_history_complete": True,
            "prior_tokens_checked": 3,
            "prior_token_rug_count": 0,
            "creator_current_supply_holding_pct": 0.0,
            "old_pool_emptied": False,
        },
        "lp_lock_status": "locked",
        "holder_distribution": {
            "top10_concentration_pct": 10.0,
            "holder_count_growth_pct": 50.0,
            "pool_and_escrow_exclusions_verified": True,
        },
    }


class FakePumpFun:
    def lookup_creator(self, mint: str) -> dict:
        return {
            "status": "not_found",
            "reason": "evidence insufficient: fixture has no exact-mint Pump.fun record",
            "reason_category": "evidence_insufficient",
        }


class ScoreBoundaryTests(unittest.TestCase):
    def test_score_threshold_boundary_and_module_caps(self) -> None:
        pair = pair_fixture()
        exact = replace(Settings(), signal_score_threshold=85.0)
        over = replace(Settings(), signal_score_threshold=85.01)
        scored = score_candidate(pair, mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=exact)
        self.assertEqual(scored["total_score"], 85.0)
        self.assertTrue(scored["threshold_met"])
        self.assertFalse(score_candidate(pair, mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=over)["threshold_met"])
        self.assertTrue(all(module["score"] is None or 0 <= module["score"] <= 20 for module in scored["modules"].values()))
        self.assertEqual(scored["modules"]["developer"]["score"], 16.0)

    def test_module_weights_are_configurable_without_renormalizing_unknown_modules(self) -> None:
        weighted = replace(Settings(), signal_weights={
            "developer": 30.0, "liquidity": 17.5, "holders": 17.5, "volume": 17.5, "heat": 17.5,
        })
        scored = score_candidate(pair_fixture(), mint=MINT, discovery={"profile": {"links": []}}, onchain=complete_onchain_evidence(), settings=weighted)
        self.assertEqual(scored["total_score"], 84.38)
        self.assertEqual(scored["weights_pct"]["developer"], 30.0)
        self.assertGreater(scored["known_weight_pct"], 60.38)

    def test_candidate_developer_with_incomplete_history_gets_only_small_partial_score(self) -> None:
        scored = score_candidate(pair_fixture(), mint=MINT, onchain={"developer_history": {
            "candidate_developer_identity": "CandidateDevFixture",
            "developer_identity_confidence": "candidate",
            "creator_history_sample_complete": False,
            "cross_token_rug_history_complete": False,
            "history_unknown_reason": "creator history page is incomplete",
        }})
        module = scored["modules"]["developer"]
        self.assertEqual(module["status"], "partial")
        self.assertEqual(module["score"], 2.0)
        self.assertEqual(module["evidence"]["developer_identity_confidence"], "candidate")
        self.assertFalse(module["evidence"]["cross_token_rug_history_complete"])

    def test_platform_reported_creator_remains_candidate_and_is_not_chain_confirmed(self) -> None:
        scored = score_candidate(pair_fixture(), mint=MINT, onchain={"developer_history": {
            "candidate_developer_identity": "PlatformCreatorFixture",
            "deployer_identity": "PlatformCreatorFixture",
            "developer_identity_confidence": "candidate",
            "candidate_identity_source": "Pump.fun public coin search exact-mint record; platform-reported creator, not chain-confirmed deployer",
            "creator_identity_source_kind": "pumpfun_platform_reported_candidate",
            "creator_candidate_source_url": "https://frontend-api-v3.pump.fun/coins/search-unrestricted?searchTerm=fixture",
            "creator_identity_chain_confirmed": False,
            "history_unknown_reason": "evidence insufficient: platform creator not matched to mint initializer",
        }})
        module = scored["modules"]["developer"]
        self.assertEqual(module["status"], "partial")
        self.assertEqual(module["score"], 2.0)
        self.assertFalse(module["evidence"]["creator_identity_chain_confirmed"])
        self.assertIn("not chain-confirmed", module["evidence"]["identity_candidate_source"])

    def test_observed_prior_pool_rug_forces_zero_developer_points(self) -> None:
        scored = score_candidate(pair_fixture(), mint=MINT, onchain={"developer_history": {
            "candidate_developer_identity": "CandidateDevFixture",
            "developer_identity_confidence": "candidate",
            "pool_removal_suspected": True,
        }})
        self.assertEqual(scored["modules"]["developer"]["score"], 0.0)
        self.assertTrue(scored["modules"]["developer"]["evidence"]["observed_adverse_flags"]["pool_removal"])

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

    def test_unverified_escrow_exclusions_allow_only_partial_holder_proxy_score(self) -> None:
        scored = score_candidate(
            pair_fixture(), mint=MINT,
            onchain={"holder_distribution": {"top10_concentration_pct": 5, "holder_count_growth_pct": 100, "pool_and_escrow_exclusions_verified": False}},
        )
        holders = scored["modules"]["holders"]
        self.assertEqual(holders["status"], "partial")
        self.assertEqual(holders["score"], 12.0)
        self.assertIsNone(holders["evidence"]["verified_top10_holder_concentration_pct"])
        self.assertFalse(holders["evidence"]["escrow_exclusions_verified"])
        self.assertEqual(holders["evidence"]["top10_observed_account_owner_concentration_lower_bound_pct"], 5)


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
    def test_scan_sample_default_and_public_rpc_safety_cap(self) -> None:
        self.assertEqual(Settings().signal_max_mints_per_scan, 30)
        replace(Settings(), signal_max_mints_per_scan=50).validate()
        with self.assertRaisesRegex(ValueError, "must not exceed 50"):
            replace(Settings(), signal_max_mints_per_scan=51).validate()

    def test_pool_screen_requires_chain_age_and_configured_liquidity(self) -> None:
        pair = pair_fixture(liquidity=50_000)
        passed = screen_pool(pair, mint=MINT, now_utc=NOW_ISO)
        self.assertTrue(passed["passed"])
        pair["liquidity"]["usd"] = 49_999.99
        rejected = screen_pool(pair, mint=MINT, now_utc=NOW_ISO)
        self.assertFalse(rejected["passed"])
        self.assertIn("liquidity_below_minimum", rejected["reasons"])

    def test_full_discovery_set_is_batch_screened_before_passing_pool_is_prioritized(self) -> None:
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        low_mint = "LowLiquidityFixture1111111111111111111111111111"
        mid_mint = "MidLiquidityFixture1111111111111111111111111111"
        high_mint = "HighLiquidityFixture11111111111111111111111111"

        def market_pair(mint: str, pool: str, liquidity: float, age_seconds: int) -> dict:
            return {
                "chainId": "solana", "dexId": "fixture-dex", "pairAddress": pool,
                "baseToken": {"address": mint, "symbol": "FIX"},
                "quoteToken": {"address": USDC_SOLANA_MINT, "symbol": "USDC"},
                "pairCreatedAt": int((now - timedelta(seconds=age_seconds)).timestamp() * 1000),
                "liquidity": {"usd": liquidity}, "txns": {"h1": {"buys": 2, "sells": 1}},
                "volume": {"h1": 5_000}, "info": {"socials": [], "websites": []},
            }

        pairs = {
            low_mint: market_pair(low_mint, "PoolLowFixture", 49_999, 3_600),
            mid_mint: market_pair(mid_mint, "PoolMidFixture", 100_000, 3_600),
            high_mint: market_pair(high_mint, "PoolHighFixture", 700_000, 3_600),
        }

        def result(items, url):
            return SimpleNamespace(pairs=items, http_status=200, source_url=url, response_ms=1.0, response_received_at_utc=stamp)

        class FakeDex:
            batched_mints = []
            def latest_token_profiles(self): return result([{"chainId": "solana", "tokenAddress": low_mint}], "fixture://profiles")
            def recent_token_profiles(self): return result([{"chainId": "solana", "tokenAddress": mid_mint}], "fixture://updates")
            def latest_token_boosts(self): return result([], "fixture://boosts")
            def top_token_boosts(self): return result([], "fixture://top-boosts")
            def search(self, query):
                self.assert_query = query
                return result([pairs[high_mint]], "fixture://search-raydium")
            def token_pairs_many(self, mints):
                self.batched_mints.extend(mints)
                return result([pairs[mint] for mint in mints if mint in pairs], "fixture://batch")

        class FakeRpc:
            calls = []
            def mint_facts(self, mint, **kwargs):
                self.calls.append(mint)
                return {"rpc_errors": []}

        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            dex = FakeDex()
            rpc = FakeRpc()
            scanner = SignalScanner(
                journal, replace(Settings(), signal_max_mints_per_scan=1),
                dex_client=dex, rpc_client=rpc, pump_fun_client=FakePumpFun(),
                quote_fetcher=lambda *args, **kwargs: self.fail("score cap and below-threshold fixtures must not request quotes"),
            )
            summary = scanner.scan_once(max_mints=1)
            scored = next(event["payload"] for event in journal.read_events() if event["event_type"] == "signal_score")
            self.assertEqual(set(dex.batched_mints), {low_mint, mid_mint, high_mint})
            self.assertEqual(dex.assert_query, "raydium")
            self.assertEqual(summary["discovery_mints_screened"], 3)
            self.assertEqual(summary["discovery_tokens_with_pair_data"], 3)
            self.assertEqual(summary["all_discovery_screen_failures"], 1)
            self.assertEqual(summary["discovery_mints_truncated"], 2)
            self.assertEqual(summary["candidates_scored"], 1)
            self.assertEqual(scored["mint"], high_mint)
            self.assertEqual(rpc.calls, [high_mint])
            self.assertEqual(summary["onchain_candidates_scanned"], 1)

    def test_scan_caps_chain_work_at_six_passing_tokens(self) -> None:
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        mints = [f"BoundedCandidateMint{index}111111111111111111111111" for index in range(8)]
        pairs = []
        for index, mint in enumerate(mints):
            pairs.append({
                "chainId": "solana", "dexId": "fixture-dex", "pairAddress": f"BoundedPool{index}",
                "baseToken": {"address": mint, "symbol": "FIX"},
                "quoteToken": {"address": USDC_SOLANA_MINT, "symbol": "USDC"},
                "pairCreatedAt": int((now - timedelta(hours=1)).timestamp() * 1000),
                "liquidity": {"usd": 100_000 + index}, "txns": {"h1": {"buys": 2, "sells": 1}},
                "volume": {"h1": 5_000}, "info": {"socials": [], "websites": []},
            })

        def result(items, url):
            return SimpleNamespace(pairs=items, http_status=200, source_url=url, response_ms=1.0, response_received_at_utc=stamp)

        class FakeDex:
            def latest_token_profiles(self): return result([{"chainId": "solana", "tokenAddress": mint} for mint in mints], "fixture://profiles")
            def recent_token_profiles(self): return result([], "fixture://updates")
            def latest_token_boosts(self): return result([], "fixture://boosts")
            def top_token_boosts(self): return result([], "fixture://top-boosts")
            def search(self, query): return result([], "fixture://search")
            def token_pairs_many(self, requested): return result([pair for pair in pairs if pair["baseToken"]["address"] in requested], "fixture://batch")

        class FakeRpc:
            calls = []
            def mint_facts(self, mint, **kwargs):
                self.calls.append(mint)
                return {"rpc_errors": []}

        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            rpc = FakeRpc()
            scanner = SignalScanner(
                journal, replace(Settings(), signal_max_mints_per_scan=8),
                dex_client=FakeDex(), rpc_client=rpc, pump_fun_client=FakePumpFun(),
                quote_fetcher=lambda *args, **kwargs: self.fail("fixtures must not request quotes"),
            )
            summary = scanner.scan_once(max_mints=8)
            self.assertEqual(summary["candidates_scored"], 8)
            self.assertEqual(summary["onchain_candidates_eligible"], 8)
            self.assertEqual(summary["onchain_candidates_scanned"], 6)
            self.assertEqual(summary["onchain_candidates_deferred_by_scan_cap"], 2)
            self.assertEqual(len(rpc.calls), 6)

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
            scanner = SignalScanner(journal, settings, dex_client=FakeDex(), rpc_client=FakeRpc(), pump_fun_client=FakePumpFun(), quote_fetcher=lambda *a, **k: self.fail("unexpected quote"))
            summary = scanner.scan_once(max_mints=99)
            self.assertEqual(summary["discovery_mints_selected"], 1)
            self.assertEqual(summary["pools_received"], 1)
            self.assertEqual(summary["pools_scanned"], 1)
            self.assertEqual(summary["pools_passed_age_liquidity"], 1)
            self.assertEqual(summary["candidates_scored"], 1)
            self.assertEqual(summary["pool_screen_pass_count"], 1)
            self.assertEqual(summary["trade_eligible_count"], 0)
            self.assertEqual(summary["shortlist_count"], 0)
            self.assertEqual(summary["module_status_counts"]["developer"]["unknown"], 1)
            self.assertEqual(summary["module_unknown_rates_pct"]["developer"], 100.0)
            self.assertIn("creator identity unresolved", summary["module_evidence_gap_counts"]["developer"])
            events = journal.read_events()
            self.assertEqual(events[-1]["event_type"], "signal_scan")
            self.assertEqual(events[-1]["payload"]["scan_id"], summary["scan_id"])
            self.assertEqual(events[-2]["event_type"], "signal_score")
            self.assertTrue(journal.verify()["ok"])

    def test_rejected_pool_is_scored_without_onchain_rpc_or_quote(self) -> None:
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        profile = {"chainId": "solana", "tokenAddress": MINT, "links": []}
        pair = pair_fixture(liquidity=100_000)
        pair["pairCreatedAt"] = int((now - timedelta(seconds=300)).timestamp() * 1000)

        def result(items, url):
            return SimpleNamespace(pairs=items, http_status=200, source_url=url, response_ms=1.0, response_received_at_utc=stamp)

        class FakeDex:
            def latest_token_profiles(self): return result([profile], "fixture://profiles")
            def recent_token_profiles(self): return result([], "fixture://updates")
            def latest_token_boosts(self): return result([], "fixture://boosts")
            def top_token_boosts(self): return result([], "fixture://top-boosts")
            def token_pairs(self, mint): return result([pair], "fixture://pairs")

        class FakeRpc:
            calls = []
            def mint_facts(self, mint, **kwargs):
                self.calls.append(mint)
                return {
                    "developer_history": {
                        "deployer_identity": "CreatorFixture", "pool_creator_identity": "PoolCreatorFixture",
                        "creator_recent_transaction_sample_count": 5, "creator_token_mint_creations_observed": 1,
                        "rapid_dump_suspected": False, "pool_removal_suspected": False,
                    },
                    "lp_lock_status": "burned",
                    "holder_distribution": {
                        "top10_concentration_pct": 5, "holder_count_growth_pct": 100,
                        "pool_and_escrow_exclusions_verified": True,
                    },
                    "volume_facts": {
                        "sampled_swap_transactions": 10, "distinct_observed_buyer_addresses": 5,
                        "distinct_observed_seller_addresses": 5, "wash_suspicion_ratio": 0,
                        "wash_estimate": "fixture",
                    },
                    "rpc_errors": [],
                }

        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            scanner = SignalScanner(
                journal, replace(Settings(), signal_max_mints_per_scan=1),
                dex_client=FakeDex(), rpc_client=FakeRpc(),
                pump_fun_client=FakePumpFun(),
                quote_fetcher=lambda *args, **kwargs: self.fail("screen-rejected candidate must not request a quote"),
            )
            summary = scanner.scan_once()
            scored_event = next(event["payload"] for event in journal.read_events() if event["event_type"] == "signal_score")
            self.assertLess(scored_event["score"], 65.0)
            self.assertFalse(scored_event["threshold_met"])
            self.assertFalse(scored_event["screen_passed"])
            self.assertFalse(scored_event["trade_eligible"])
            self.assertEqual(scored_event["challenger_decision"], "not_run_below_score_or_pool_screen")
            self.assertEqual(FakeRpc.calls, [])
            self.assertIn("skipped because the DexScreener age/liquidity screen failed", scored_event["modules"]["developer"]["unknown_reason"])
            self.assertEqual(summary["screened_out_candidates_skipped_onchain"], 1)
            self.assertEqual(summary["trade_eligible_count"], 0)
            self.assertEqual(summary["shortlist_count"], 0)
            self.assertFalse(scored_event["execution_enabled"])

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
