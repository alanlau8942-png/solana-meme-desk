from __future__ import annotations

import json
from email.message import Message
from io import BytesIO
from pathlib import Path
import tempfile
from urllib.error import HTTPError
import unittest

from memedesk.onchain import (
    INCINERATOR_ADDRESS,
    SolanaRpcError,
    SolanaReadOnlyClient,
    TOKEN_2022_PROGRAM,
    _rpc_reason,
    _first_signer,
    _is_swap_transaction,
    _token_deltas,
    _unknown_reason_category,
    holder_proxy_from_accounts,
)


MINT = "MintFixture111111111111111111111111111111111"
POOL = "PoolFixture11111111111111111111111111111111"
LP_MINT = "LpFixture1111111111111111111111111111111111"
CREATOR = "CreatorFixture111111111111111111111111111111"


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body.read()


class PublicRpcClientTests(unittest.TestCase):
    def test_http_429_rotates_endpoint_honors_retry_after_and_records_stats(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []
        endpoints = ["https://rpc-one.example", "https://rpc-two.example"]

        def opener(request, timeout):
            calls.append(request.full_url)
            if request.full_url == endpoints[0]:
                headers = Message()
                headers["Retry-After"] = "0.7"
                raise HTTPError(request.full_url, 429, "rate limited", headers, None)
            return FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{"health":"ok"}}')

        client = SolanaReadOnlyClient(
            rpc_urls=endpoints, max_rounds=1, min_interval_seconds=0,
            min_method_interval_seconds=0, backoff_base_seconds=0.2,
            opener=opener, sleeper=sleeps.append,
        )
        result = client._call("getHealth", [])
        self.assertEqual(result, {"health": "ok"})
        self.assertEqual(calls, endpoints)
        self.assertIn(0.7, sleeps)
        stats = client.stats_payload()
        self.assertEqual(stats["logical_calls"], 1)
        self.assertEqual(stats["http_attempts"], 2)
        self.assertEqual(stats["failovers"], 1)
        self.assertEqual(stats["errors_by_reason"]["HTTP 429 rate limited"], 1)
        self.assertFalse(stats["execution_enabled"])

    def test_http_429_specific_rpc_call_body_is_endpoint_restriction(self) -> None:
        headers = Message()
        def opener(request, timeout):
            raise HTTPError(
                request.full_url, 429, "method disabled", headers,
                BytesIO(b"Too many requests for a specific RPC call"),
            )
        client = SolanaReadOnlyClient(
            rpc_urls=["https://rpc-one.example"], max_rounds=1,
            min_interval_seconds=0, min_method_interval_seconds=0,
            opener=opener, sleeper=lambda _: None,
        )
        with self.assertRaisesRegex(SolanaRpcError, "RPC method blocked by public endpoint"):
            client._call("getTokenLargestAccounts", [MINT])
        self.assertEqual(client.stats_payload()["errors_by_reason"]["RPC method blocked by public endpoint"], 1)

    def test_retry_backoff_runs_when_only_one_endpoint_is_configured(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def opener(request, timeout):
            nonlocal calls
            calls += 1
            if calls == 1:
                headers = Message()
                headers["Retry-After"] = "1.25"
                raise HTTPError(request.full_url, 429, "rate limited", headers, None)
            return FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":true}')

        client = SolanaReadOnlyClient(
            rpc_urls=["https://rpc-one.example"], max_rounds=2,
            min_interval_seconds=0, min_method_interval_seconds=0,
            opener=opener, sleeper=sleeps.append,
        )
        self.assertTrue(client._call("getHealth", []))
        self.assertEqual(calls, 2)
        self.assertIn(1.25, sleeps)
        self.assertEqual(client.stats_payload()["retries"], 1)

    def test_unsupported_transaction_version_is_not_mislabeled_as_rate_limit(self) -> None:
        self.assertEqual(_rpc_reason(-32015, ""), "transaction version unsupported by RPC endpoint")
        self.assertEqual(_rpc_reason(429, "too many requests"), "HTTP 429 rate limited")
        self.assertEqual(_rpc_reason(429, "Too many requests for a specific RPC call"), "RPC method blocked by public endpoint")
        self.assertEqual(_unknown_reason_category("RPC method blocked by public endpoint"), "endpoint_restriction")

    def test_unknown_reason_categories_separate_rate_parse_and_missing_evidence(self) -> None:
        self.assertEqual(_unknown_reason_category("HTTP 429 rate limited"), "rate_limit")
        self.assertEqual(_unknown_reason_category("parse failure: no parsed initializeMint"), "parse_failure")
        self.assertEqual(_unknown_reason_category("evidence insufficient: no signatures"), "evidence_insufficient")

    def test_get_transaction_advertises_current_supported_version(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        captured = {}
        client._call = lambda method, params: captured.update(method=method, params=params) or {"version": 1}
        self.assertEqual(client._transaction("signature"), {"version": 1})
        self.assertEqual(captured["params"][1]["maxSupportedTransactionVersion"], 1)

    def test_mint_creation_instruction_and_first_signer_are_parsed(self) -> None:
        transaction = {
            "transaction": {"message": {
                "accountKeys": [{"pubkey": CREATOR, "signer": True}, {"pubkey": MINT, "signer": False}],
                "instructions": [{"program": "spl-token", "programId": "TokenProgram", "parsed": {
                    "type": "initializeMint2", "info": {"mint": MINT, "decimals": 9}
                }}],
            }},
            "meta": {"innerInstructions": []},
        }
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        rows = client._mint_init_rows(transaction, MINT)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "initializemint2")
        self.assertEqual(rows[0][2]["mint"], MINT)
        self.assertEqual(_first_signer(transaction), CREATOR)

        signatures = {
            MINT: [{"signature": "mint-create", "slot": 123}],
            CREATOR: [{"signature": "creator-history"}],
        }
        transactions = {
            "mint-create": {**transaction, "blockTime": 1_800_000_000},
            "creator-history": {
                "transaction": {"message": {"accountKeys": [], "instructions": [{"program": "spl-token", "parsed": {
                    "type": "initializeMint", "info": {"mint": "OtherMintFixture"}
                }}]}}, "meta": {"innerInstructions": []}, "blockTime": 1_800_000_010,
            },
        }
        client._signature_rows = lambda address, limit=1000, before=None: signatures.get(address, [])
        client._transaction = lambda signature: transactions.get(signature)
        trace = client._creation_trace(MINT, None, None, supply_raw=1000, pair_created_at=1_800_000_000_000)
        self.assertEqual(trace["deployer_identity"], CREATOR)
        self.assertEqual(trace["mint_creation_signature"], "mint-create")
        self.assertEqual(trace["developer_identity_confidence"], "candidate")
        self.assertEqual(trace["creator_token_mint_creations_observed"], 1)

    def test_mint_signature_page_at_limit_is_explicitly_marked(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        signatures = [{"signature": f"signature-{index}"} for index in range(1000)]
        client._signature_rows = lambda address, limit=1000, before=None: signatures if address == MINT else []
        client._transaction = lambda signature: None
        trace = client._creation_trace(
            MINT, None, None, supply_raw=1000, pair_created_at=None,
        )
        self.assertTrue(trace["mint_signature_page_at_limit"])
        self.assertEqual(trace["creator_signature_pages_inspected"], 3)

    def test_creator_initializer_is_found_on_an_older_signature_page(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        first_page = [{"signature": f"recent-{index}", "slot": 2000 - index} for index in range(1000)]
        older_page = [{"signature": "mint-create-old", "slot": 900}]
        calls: list[str | None] = []

        def signatures(address, *, limit=1000, before=None):
            calls.append(before)
            return first_page if before is None else older_page

        transaction = {
            "transaction": {"message": {
                "accountKeys": [{"pubkey": CREATOR, "signer": True}],
                "instructions": [{"program": "spl-token", "parsed": {
                    "type": "initializeMint", "info": {"mint": MINT}
                }}],
            }},
            "meta": {"innerInstructions": []}, "blockTime": 1_800_000_000,
        }
        client._signature_rows = signatures
        client._transaction = lambda signature: transaction if signature == "mint-create-old" else None
        trace = client._find_mint_initializer(MINT)
        self.assertEqual(trace["deployer_identity"], CREATOR)
        self.assertEqual(trace["mint_creation_signature"], "mint-create-old")
        self.assertEqual(trace["creator_signature_pages_inspected"], 2)
        self.assertEqual(calls, [None, "recent-999"])

    def test_holder_proxy_excludes_visible_pool_program_and_incinerator_accounts(self) -> None:
        owners = [
            "WalletFixture1111111111111111111111111111111",
            POOL,
            "ProgramOwnedFixture1111111111111111111111111",
            INCINERATOR_ADDRESS,
        ]
        rows = [{"address": f"TokenAccount{i}", "amount": amount} for i, amount in enumerate((700, 200, 50, 50))]
        token_values = [{"data": {"parsed": {"info": {"owner": owner}}}} for owner in owners]
        owner_values = [
            {"executable": False, "owner": "SystemProgram"},
            {"executable": False, "owner": "PoolProgramFixture"},
            {"executable": False, "owner": "PoolProgramFixture"},
            {"executable": False, "owner": "SystemProgram"},
        ]
        result = holder_proxy_from_accounts(
            rows, token_values, owner_values, supply_raw=1000,
            pool_address=POOL, pool_program_id="PoolProgramFixture",
        )
        self.assertEqual(result["top10_concentration_pct"], 70.0)
        self.assertEqual(result["pool_accounts_excluded"], 1)
        self.assertEqual(result["program_owned_or_executable_accounts_excluded"], 1)
        self.assertEqual(result["incinerator_accounts_excluded"], 1)
        self.assertTrue(result["pool_and_program_exclusions_verified"])
        self.assertFalse(result["escrow_exclusions_verified"])
        self.assertIn("top-20 token accounts only", result["lower_bound_limitation"])

    def test_holder_concentration_stays_unknown_when_owner_mapping_is_incomplete(self) -> None:
        rows = [
            {"address": "TokenAccount1", "amount": "700"},
            {"address": "TokenAccount2", "amount": "300"},
        ]
        token_values = [
            {"data": {"parsed": {"info": {"owner": "WalletOne"}}}},
            None,
        ]
        result = holder_proxy_from_accounts(
            rows, token_values, [{"executable": False, "owner": "SystemProgram"}],
            supply_raw=1000, pool_address=POOL, pool_program_id="PoolProgram",
        )
        self.assertIsNone(result["top10_concentration_pct"])
        self.assertFalse(result["observed_top_account_owner_mapping_complete"])
        self.assertFalse(result["pool_and_escrow_exclusions_verified"])

    def test_complete_token_owner_map_keeps_partial_concentration_when_owner_account_is_unavailable(self) -> None:
        rows = [{"address": "TokenAccount1", "amount": "700"}, {"address": "TokenAccount2", "amount": "300"}]
        token_values = [
            {"data": {"parsed": {"info": {"owner": "WalletOne"}}}},
            {"data": {"parsed": {"info": {"owner": "WalletTwo"}}}},
        ]
        result = holder_proxy_from_accounts(
            rows, token_values, [None, {"executable": False, "owner": "SystemProgram"}],
            supply_raw=1000, pool_address=POOL, pool_program_id="PoolProgram",
        )
        self.assertEqual(result["top10_concentration_pct"], 100.0)
        self.assertTrue(result["observed_top_account_owner_mapping_complete"])
        self.assertFalse(result["owner_account_classification_complete"])
        self.assertFalse(result["pool_and_program_exclusions_verified"])
        self.assertEqual(result["owner_account_checks_unresolved"], 1)

    def test_holder_scan_skips_unbounded_get_program_accounts_count(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        client._largest_accounts = lambda mint: [{"address": "TokenAccount1", "amount": "1000"}]
        client._multiple_account_values = lambda addresses: (
            [{"data": {"parsed": {"info": {"owner": "WalletOne"}}}}]
            if addresses == ["TokenAccount1"] else [{"executable": False, "owner": "SystemProgram"}]
        )
        client._call = lambda method, params: self.fail(f"unexpected scan RPC method: {method}")
        result = client._holders_facts(
            MINT, token_program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            supply_raw=1000, pool_address=POOL, pool_program_id=None,
        )
        self.assertIsNone(result["holder_token_account_count"])
        self.assertEqual(result["top_10_token_account_concentration_pct"], 100.0)
        self.assertIn("deferred to avoid unbounded enumeration", result["holder_snapshot_source"])

    def test_holder_rate_limit_reason_survives_empty_aggregation(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        def limited(mint):
            raise SolanaRpcError("HTTP 429 rate limited")
        client._largest_accounts = limited
        result = client._holders_facts(
            MINT, token_program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            supply_raw=1000, pool_address=POOL, pool_program_id=None,
        )
        self.assertEqual(result["holder_unknown_reason"], "HTTP 429 rate limited")
        self.assertEqual(result["holder_unknown_reason_category"], "rate_limit")

    def test_holder_endpoint_method_restriction_reason_survives_empty_aggregation(self) -> None:
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        def blocked(mint):
            raise SolanaRpcError("RPC method blocked by public endpoint")
        client._largest_accounts = blocked
        result = client._holders_facts(
            MINT, token_program="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            supply_raw=1000, pool_address=POOL, pool_program_id=None,
        )
        self.assertEqual(result["holder_unknown_reason"], "RPC method blocked by public endpoint")
        self.assertEqual(result["holder_unknown_reason_category"], "endpoint_restriction")

    def test_mint_static_cache_survives_client_restart_but_supply_is_refreshed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "static-cache.json"
            static = {
                "source": "fixture", "token_program": TOKEN_2022_PROGRAM,
                "mint_authority": None, "freeze_authority": None,
                "token_extensions": [], "mint_account_state": "available",
                "creator_candidates": [],
            }
            first = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], cache_path=cache_path)
            first._mint_account_facts = lambda mint: ({**static, "rpc_errors": []}, 1000)
            self.assertEqual(first._scan_mint_static_facts(MINT)[1], 1000)
            self.assertTrue(cache_path.exists())

            second = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], cache_path=cache_path)
            calls = []
            second._call = lambda method, params: calls.append(method) or {"value": {"amount": "1200"}}
            cached_facts, fresh_supply = second._scan_mint_static_facts(MINT)
            self.assertEqual(fresh_supply, 1200)
            self.assertEqual(cached_facts["token_program"], TOKEN_2022_PROGRAM)
            self.assertEqual(calls, ["getTokenSupply"])
            self.assertEqual(second.stats_payload()["static_cache_hits"], 1)

    def test_token2022_metadata_authority_is_recorded_as_candidate_not_confirmed(self) -> None:
        candidate = "MetadataAuthorityFixture11111111111111111111"
        account = {"owner": TOKEN_2022_PROGRAM, "data": {"parsed": {"type": "mint", "info": {
            "supply": {"amount": "1000000"},
            "mintAuthority": None,
            "freezeAuthority": None,
            "extensions": [{"extension": "tokenMetadata", "state": {
                "updateAuthority": candidate, "name": "Fixture", "symbol": "FIX",
            }}],
        }}}}
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        client._account_value = lambda address: account
        facts, supply = client._mint_account_facts(MINT)
        self.assertEqual(supply, 1_000_000)
        self.assertEqual(facts["creator_candidates"][0]["address"], candidate)
        self.assertEqual(facts["creator_candidates"][0]["confidence"], "candidate")
        signature_queries: list[str] = []
        client._signature_rows = lambda address, limit=1000, before=None: signature_queries.append(address) or []
        trace = client._creation_trace(
            MINT, None, None, supply_raw=1_000_000,
            pair_created_at=None, metadata_candidate_address=candidate,
        )
        self.assertEqual(signature_queries, [candidate])
        self.assertEqual(trace["deployer_identity"], candidate)
        self.assertIn("metadata checked first", trace["mint_creation_source"])

    def test_lp_burn_is_verified_only_when_full_supply_is_at_incinerator(self) -> None:
        transaction = {
            "transaction": {"message": {"instructions": [{"program": "spl-token", "parsed": {
                "type": "initializeMint", "info": {"mint": LP_MINT}
            }}]}}, "meta": {"innerInstructions": []},
        }
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        client._call = lambda method, params: {"value": {"amount": "1000"}} if method == "getTokenSupply" else None
        client._largest_accounts = lambda mint: [{"address": "LpTokenAccount", "amount": "1000"}]
        client._multiple_account_values = lambda addresses: [{"data": {"parsed": {"info": {"owner": INCINERATOR_ADDRESS}}}}]
        status = client._lp_status({"pool_creation_transaction": transaction}, mint=MINT, quote_mint="QuoteFixture")
        self.assertEqual(status["lp_mint"], LP_MINT)
        self.assertEqual(status["status"], "burned")
        self.assertTrue(status["verified"])

        client._multiple_account_values = lambda addresses: [{"data": {"parsed": {"info": {"owner": "OrdinaryWallet"}}}}]
        unverified = client._lp_status({"pool_creation_transaction": transaction}, mint=MINT, quote_mint="QuoteFixture")
        self.assertEqual(unverified["status"], "unknown")
        self.assertFalse(unverified["verified"])

    def test_swap_sample_counts_distinct_addresses_and_round_trips(self) -> None:
        buyer = "BuyerFixture11111111111111111111111111111111"
        seller = "SellerFixture111111111111111111111111111111"

        def swap(buyer_delta: int, seller_delta: int) -> dict:
            # Use explicit before/after raw balances; positive delta is a buy, negative is a sell.
            pre = [
                {"accountIndex": 1, "mint": MINT, "owner": buyer, "uiTokenAmount": {"amount": "100" if buyer_delta < 0 else "0"}},
                {"accountIndex": 2, "mint": MINT, "owner": seller, "uiTokenAmount": {"amount": "100" if seller_delta < 0 else "0"}},
            ]
            post = [
                {"accountIndex": 1, "mint": MINT, "owner": buyer, "uiTokenAmount": {"amount": str(int(pre[0]["uiTokenAmount"]["amount"]) + buyer_delta)}},
                {"accountIndex": 2, "mint": MINT, "owner": seller, "uiTokenAmount": {"amount": str(int(pre[1]["uiTokenAmount"]["amount"]) + seller_delta)}},
            ]
            return {"meta": {"preTokenBalances": pre, "postTokenBalances": post, "logMessages": ["Program log: Instruction: Swap"]}}

        first = swap(100, -100)
        second = swap(-100, 100)
        self.assertTrue(_is_swap_transaction(first))
        self.assertEqual(_token_deltas(first, MINT), {buyer: 100, seller: -100})
        client = SolanaReadOnlyClient(rpc_urls=["https://rpc-one.example"], min_interval_seconds=0)
        volume = client._volume_facts({"pool_sample_transactions": [
            {"transaction": first}, {"transaction": second}
        ]}, mint=MINT, pair={})
        self.assertEqual(volume["sampled_swap_transactions"], 2)
        self.assertEqual(volume["distinct_observed_buyer_addresses"], 2)
        self.assertEqual(volume["distinct_observed_seller_addresses"], 2)
        self.assertEqual(volume["round_trip_wallet_address_count"], 2)
        self.assertEqual(volume["wash_suspicion_ratio"], 1.0)


if __name__ == "__main__":
    unittest.main()
