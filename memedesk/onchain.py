from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SOLANA_MAINNET_RPC = "https://api.mainnet-beta.solana.com"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


class SolanaRpcError(RuntimeError):
    pass


class SolanaReadOnlyClient:
    """Small unauthenticated mainnet RPC reader; missing/limited data stays unknown."""

    def __init__(self, rpc_url: str = SOLANA_MAINNET_RPC, timeout_seconds: float = 8.0):
        self.rpc_url = rpc_url
        self.timeout_seconds = timeout_seconds
        self._next_id = 1

    def _call(self, method: str, params: list[Any]) -> dict[str, Any]:
        body = json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}).encode("utf-8")
        self._next_id += 1
        request = Request(
            self.rpc_url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Cue-MemeDesk-Stage4/1.0"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                data = json.loads(response.read())
        except HTTPError as exc:
            raise SolanaRpcError(f"Solana RPC HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise SolanaRpcError(f"Solana RPC {type(exc).__name__}") from exc
        if not isinstance(data, dict) or data.get("error") is not None:
            error = data.get("error") if isinstance(data, dict) else "invalid response"
            code = error.get("code") if isinstance(error, dict) else None
            if code == 429:
                reason = "HTTP 429 rate limited"
            else:
                reason = "RPC returned an error"
            raise SolanaRpcError(reason)
        result = data.get("result")
        if not isinstance(result, dict):
            raise SolanaRpcError("RPC response has no result object")
        return result

    def mint_facts(self, mint: str) -> dict[str, Any]:
        """Read the mint account and top-20 token accounts, preserving partial availability."""
        facts: dict[str, Any] = {
            "source": self.rpc_url,
            "token_program": None,
            "mint_authority": None,
            "freeze_authority": None,
            "token_extensions": None,
            "mint_account_state": "unknown",
            "top_10_token_account_concentration_pct": None,
            "holder_account_snapshot": "unknown",
            "holder_distribution": None,
            "holder_count_growth": None,
            "rpc_errors": [],
        }
        supply_raw: int | None = None
        try:
            account_result = self._call("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "finalized"}])
            account = account_result.get("value")
            if isinstance(account, dict):
                facts["token_program"] = account.get("owner")
                data = account.get("data") if isinstance(account.get("data"), dict) else {}
                parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
                info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
                if parsed.get("type") == "mint" and info:
                    facts["mint_account_state"] = "available"
                    facts["mint_authority"] = info.get("mintAuthority")
                    facts["freeze_authority"] = info.get("freezeAuthority")
                    supply = info.get("supply")
                    try:
                        supply_raw = int(str(supply)) if supply is not None else None
                    except (TypeError, ValueError):
                        supply_raw = None
                    extensions = info.get("extensions")
                    program = facts["token_program"]
                    if isinstance(extensions, list):
                        facts["token_extensions"] = extensions
                    elif program == SPL_TOKEN_PROGRAM:
                        # SPL Token has no Token-2022 extension set; this is established by the program ID.
                        facts["token_extensions"] = []
                    elif program == TOKEN_2022_PROGRAM:
                        facts["token_extensions"] = None
                else:
                    facts["rpc_errors"].append("account is not a parsed mint account")
            else:
                facts["rpc_errors"].append("mint account not found")
        except SolanaRpcError as exc:
            facts["rpc_errors"].append(str(exc))

        try:
            largest_result = self._call("getTokenLargestAccounts", [mint, {"commitment": "finalized"}])
            largest = largest_result.get("value")
            if isinstance(largest, list) and largest:
                decimals = largest[0].get("decimals") if isinstance(largest[0], dict) else None
                amounts: list[int] = []
                for item in largest:
                    if not isinstance(item, dict):
                        continue
                    try:
                        amount = int(str(item.get("amount")))
                    except (TypeError, ValueError):
                        continue
                    if amount >= 0:
                        amounts.append(amount)
                if supply_raw is not None and supply_raw > 0 and amounts:
                    facts["top_10_token_account_concentration_pct"] = round(sum(sorted(amounts, reverse=True)[:10]) / supply_raw * 100.0, 6)
                    facts["holder_account_snapshot"] = "top_10_token_accounts_lower_bound"
                    facts["holder_account_decimals"] = decimals
                    facts["holder_account_count_returned"] = len(amounts)
                else:
                    facts["holder_account_snapshot"] = "largest_accounts_seen_supply_unknown"
            else:
                facts["holder_account_snapshot"] = "no_largest_account_rows"
        except SolanaRpcError as exc:
            facts["rpc_errors"].append(str(exc))
            facts["holder_account_snapshot"] = "unknown_rate_limited_or_unavailable"

        facts["rpc_errors"] = list(dict.fromkeys(facts["rpc_errors"]))
        return facts
