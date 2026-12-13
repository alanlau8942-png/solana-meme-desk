from __future__ import annotations

import base64
import json
import os
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SOLANA_MAINNET_RPC = "https://api.mainnet.solana.com"
PUBLIC_RPC_FALLBACK = "https://solana-rpc.publicnode.com"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
# Solana's publicly documented incinerator address. No other sink is assumed to be a burn address.
INCINERATOR_ADDRESS = "1nc1nerator11111111111111111111111111111111"


class SolanaRpcError(RuntimeError):
    def __init__(self, reason: str, *, http_status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status


def _rpc_reason(code: Any, message: Any) -> str:
    text = str(message or "").lower()
    if code == 429 and "specific rpc call" in text:
        return "RPC method blocked by public endpoint"
    if code == 429 or "rate limit" in text or "too many requests" in text:
        return "HTTP 429 rate limited"
    if code in {-32601, -32004} or "method not found" in text or "method is not available" in text:
        return "RPC method unavailable"
    if code == -32015 or "unsupported transaction version" in text or ("transaction version" in text and "not supported" in text):
        return "transaction version unsupported by RPC endpoint"
    if "too large" in text or "scan results" in text:
        return "RPC result limit exceeded"
    if code is not None:
        return f"RPC error code {code}"
    return "RPC returned an error"


def _unknown_reason_category(reason: str | None) -> str:
    text = str(reason or "").lower()
    if "method blocked" in text or "method unavailable" in text or "method is disabled" in text:
        return "endpoint_restriction"
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return "rate_limit"
    if "http 401" in text or "http 403" in text or "forbidden" in text:
        return "endpoint_rejected"
    if "parse" in text or "malformed" in text or "unsupported transaction version" in text:
        return "parse_failure"
    if "timeout" in text or "tls" in text or "transport" in text or "connection" in text:
        return "transport_failure"
    return "evidence_insufficient"


def _instruction_rows(transaction: Any) -> list[dict[str, Any]]:
    if not isinstance(transaction, dict):
        return []
    tx = transaction.get("transaction") if isinstance(transaction.get("transaction"), dict) else {}
    message = tx.get("message") if isinstance(tx.get("message"), dict) else {}
    rows = [item for item in message.get("instructions", []) if isinstance(item, dict)]
    meta = transaction.get("meta") if isinstance(transaction.get("meta"), dict) else {}
    for group in meta.get("innerInstructions", []) if isinstance(meta.get("innerInstructions"), list) else []:
        if isinstance(group, dict):
            rows.extend(item for item in group.get("instructions", []) if isinstance(item, dict))
    return rows


def _instruction_details(instruction: dict[str, Any]) -> tuple[str | None, str | None, dict[str, Any]]:
    parsed = instruction.get("parsed") if isinstance(instruction.get("parsed"), dict) else {}
    program_id = instruction.get("programId")
    if not isinstance(program_id, str):
        program_id = instruction.get("programIdIndex")
    program_name = instruction.get("program")
    if not isinstance(program_id, str) and isinstance(program_name, str):
        program_id = program_name
    kind = parsed.get("type")
    info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
    return program_id if isinstance(program_id, str) else None, str(kind).lower() if kind is not None else None, info


def _account_keys(transaction: Any) -> list[dict[str, Any]]:
    if not isinstance(transaction, dict):
        return []
    tx = transaction.get("transaction") if isinstance(transaction.get("transaction"), dict) else {}
    message = tx.get("message") if isinstance(tx.get("message"), dict) else {}
    keys = message.get("accountKeys")
    if not isinstance(keys, list):
        return []
    result: list[dict[str, Any]] = []
    for item in keys:
        if isinstance(item, str):
            result.append({"pubkey": item, "signer": False})
        elif isinstance(item, dict) and isinstance(item.get("pubkey"), str):
            result.append({"pubkey": item["pubkey"], "signer": bool(item.get("signer"))})
    return result


def _first_signer(transaction: Any) -> str | None:
    for item in _account_keys(transaction):
        if item.get("signer"):
            return item["pubkey"]
    return None


def _fee_payer(transaction: Any) -> str | None:
    keys = _account_keys(transaction)
    if keys and keys[0].get("signer"):
        return keys[0]["pubkey"]
    return None


def _token_deltas(transaction: Any, mint: str) -> dict[str, int]:
    if not isinstance(transaction, dict):
        return {}
    meta = transaction.get("meta") if isinstance(transaction.get("meta"), dict) else {}
    if meta.get("err") is not None:
        return {}
    pre = meta.get("preTokenBalances") if isinstance(meta.get("preTokenBalances"), list) else []
    post = meta.get("postTokenBalances") if isinstance(meta.get("postTokenBalances"), list) else []
    by_index: dict[int, dict[str, int]] = {}
    owners: dict[int, str] = {}
    for rows, sign in ((pre, -1), (post, 1)):
        for row in rows:
            if not isinstance(row, dict) or row.get("mint") != mint:
                continue
            owner = row.get("owner")
            amount_obj = row.get("uiTokenAmount") if isinstance(row.get("uiTokenAmount"), dict) else {}
            try:
                index = int(row.get("accountIndex"))
                amount = int(str(amount_obj.get("amount")))
            except (TypeError, ValueError):
                continue
            if isinstance(owner, str) and owner:
                owners[index] = owner
            by_index.setdefault(index, {})["amount"] = by_index.setdefault(index, {}).get("amount", 0) + sign * amount
    deltas: dict[str, int] = {}
    for index, row in by_index.items():
        owner = owners.get(index)
        if owner:
            deltas[owner] = deltas.get(owner, 0) + row.get("amount", 0)
    return {owner: delta for owner, delta in deltas.items() if delta}


def _is_swap_transaction(transaction: Any) -> bool:
    meta = transaction.get("meta") if isinstance(transaction, dict) and isinstance(transaction.get("meta"), dict) else {}
    logs = meta.get("logMessages") if isinstance(meta.get("logMessages"), list) else []
    if any("swap" in str(line).lower() for line in logs):
        return True
    return any(kind and "swap" in kind for _, kind, _ in (_instruction_details(item) for item in _instruction_rows(transaction)))


def holder_proxy_from_accounts(
    largest_rows: list[dict[str, Any]],
    token_account_values: list[Any],
    owner_values: list[Any],
    *,
    supply_raw: int | None,
    pool_address: str | None,
    pool_program_id: str | None,
) -> dict[str, Any]:
    """Aggregate the largest observed accounts by account owner after verifiable exclusions.

    It intentionally remains a lower-bound proxy: generic RPC does not identify every escrow,
    custodian, or all token accounts held by an owner.
    """
    owner_map: dict[str, Any] = {}
    for row, value in zip(largest_rows, token_account_values):
        if not isinstance(row, dict) or not isinstance(row.get("address"), str) or not isinstance(value, dict):
            continue
        data = value.get("data") if isinstance(value.get("data"), dict) else {}
        parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
        info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
        owner = info.get("owner")
        if isinstance(owner, str):
            owner_map[owner] = None
    owners = list(owner_map)
    owner_lookup_length_matches = len(owner_values) == len(owners)
    owner_map = {owner: value for owner, value in zip(owners, owner_values)} if owner_lookup_length_matches else {}

    amounts_by_owner: dict[str, int] = {}
    examined = 0
    excluded_pool = 0
    excluded_program = 0
    excluded_burn = 0
    unresolved_owner_checks = 0
    owner_classification_checks = 0
    parsed_accounts = 0
    for row, token_info in zip(largest_rows, token_account_values):
        if not isinstance(row, dict):
            continue
        address = row.get("address")
        try:
            amount = int(str(row.get("amount")))
        except (TypeError, ValueError):
            continue
        if not isinstance(address, str) or not isinstance(token_info, dict):
            continue
        data = token_info.get("data") if isinstance(token_info.get("data"), dict) else {}
        parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
        info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
        owner = info.get("owner")
        if not isinstance(owner, str):
            continue
        parsed_accounts += 1
        examined += 1
        owner_state = owner_map.get(owner)
        known_exclusion = address == pool_address or owner == pool_address or owner == INCINERATOR_ADDRESS
        if not known_exclusion:
            owner_classification_checks += 1
            if (
                not owner_lookup_length_matches
                or not isinstance(owner_state, dict)
                or not isinstance(owner_state.get("executable"), bool)
                or not isinstance(owner_state.get("owner"), str)
            ):
                unresolved_owner_checks += 1
        if address == pool_address or owner == pool_address:
            excluded_pool += 1
            continue
        if owner == INCINERATOR_ADDRESS:
            excluded_burn += 1
            continue
        if isinstance(owner_state, dict) and (
            owner_state.get("executable") is True
            or (pool_program_id and owner_state.get("owner") == pool_program_id)
        ):
            excluded_program += 1
            continue
        amounts_by_owner[owner] = amounts_by_owner.get(owner, 0) + amount

    token_account_owner_mapping_complete = bool(largest_rows) and examined == len(largest_rows) and parsed_accounts == len(largest_rows)
    owner_account_classification_complete = unresolved_owner_checks == 0
    concentration = None
    if token_account_owner_mapping_complete and supply_raw is not None and supply_raw > 0 and amounts_by_owner:
        concentration = round(sum(sorted(amounts_by_owner.values(), reverse=True)[:10]) / supply_raw * 100.0, 6)
    exclusions_verified = token_account_owner_mapping_complete and owner_account_classification_complete
    return {
        "top10_concentration_pct": concentration,
        "top10_observed_account_owner_concentration_pct": concentration,
        "source": "getTokenLargestAccounts top-20 token accounts, owner-aggregated after visible pool/program/burn exclusions",
        "observed_token_account_count": len(largest_rows),
        "parsed_token_account_count": parsed_accounts,
        "distinct_observed_owner_count": len(amounts_by_owner),
        "pool_accounts_excluded": excluded_pool,
        "program_owned_or_executable_accounts_excluded": excluded_program,
        "incinerator_accounts_excluded": excluded_burn,
        "owner_account_checks_unresolved": unresolved_owner_checks,
        "pool_and_program_exclusions_verified": exclusions_verified,
        "observed_top_account_owner_mapping_complete": token_account_owner_mapping_complete,
        "owner_account_classification_complete": owner_account_classification_complete,
        "owner_account_checks_attempted": owner_classification_checks,
        "pool_and_escrow_exclusions_verified": False,
        "escrow_exclusions_verified": False,
        "wallet_aggregation_complete": False,
        "lower_bound_limitation": "top-20 token accounts only; accounts are grouped by parsed owner when available, but owners may have additional accounts and generic RPC cannot label all escrows/custodians",
    }


class SolanaReadOnlyClient:
    """Unauthenticated public mainnet RPC reader with failover and conservative evidence labels."""

    def __init__(
        self,
        rpc_url: str = SOLANA_MAINNET_RPC,
        timeout_seconds: float = 5.0,
        *,
        rpc_urls: tuple[str, ...] | list[str] | None = None,
        max_rounds: int = 2,
        backoff_base_seconds: float = 0.25,
        min_interval_seconds: float = 0.12,
        min_method_interval_seconds: float = 0.27,
        opener: Callable[..., Any] = urlopen,
        sleeper: Callable[[float], None] = time.sleep,
        cache_path: str | Path | None = None,
    ):
        endpoints = list(rpc_urls) if rpc_urls is not None else [rpc_url]
        if rpc_urls is None and rpc_url == SOLANA_MAINNET_RPC:
            endpoints.append(PUBLIC_RPC_FALLBACK)
        self.rpc_urls = tuple(dict.fromkeys(url for url in endpoints if isinstance(url, str) and url.startswith("https://")))
        if not self.rpc_urls:
            raise ValueError("at least one HTTPS public RPC endpoint is required")
        self.timeout_seconds = timeout_seconds
        self.max_rounds = max(1, int(max_rounds))
        self.backoff_base_seconds = max(0.0, backoff_base_seconds)
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self.min_method_interval_seconds = max(0.0, min_method_interval_seconds)
        self.opener = opener
        self.sleeper = sleeper
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.mint_timeout_seconds = 22.0
        self._deadline_local = threading.local()
        self._mint_static_cache_lock = threading.Lock()
        self._mint_static_cache: dict[str, dict[str, Any]] = {}
        if self.cache_path is not None:
            try:
                cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and isinstance(cached.get("mints"), dict):
                    self._mint_static_cache = {
                        key: value for key, value in cached["mints"].items()
                        if isinstance(key, str) and isinstance(value, dict)
                    }
            except (OSError, json.JSONDecodeError):
                self._mint_static_cache = {}
        self._next_id = 1
        self._endpoint_cursor = 0
        self._last_request_at = 0.0
        self._last_method_at: dict[str, float] = {}
        self.stats: dict[str, Any] = {
            "logical_calls": 0,
            "http_attempts": 0,
            "failovers": 0,
            "retries": 0,
            "endpoint_attempts": Counter(),
            "errors_by_reason": Counter(),
            "method_calls": Counter(),
        }

    def stats_payload(self) -> dict[str, Any]:
        return {
            "logical_calls": int(self.stats["logical_calls"]),
            "http_attempts": int(self.stats["http_attempts"]),
            "failovers": int(self.stats["failovers"]),
            "retries": int(self.stats["retries"]),
            "endpoint_attempts": dict(self.stats["endpoint_attempts"]),
            "errors_by_reason": dict(self.stats["errors_by_reason"]),
            "method_calls": dict(self.stats["method_calls"]),
            "static_cache_hits": int(self.stats.get("static_cache_hits", 0)),
            "static_cache_misses": int(self.stats.get("static_cache_misses", 0)),
            "configured_endpoints": list(self.rpc_urls),
            "execution_enabled": False,
        }

    def _pace(self, method: str) -> None:
        now = time.monotonic()
        delay = max(
            self.min_interval_seconds - (now - self._last_request_at),
            self.min_method_interval_seconds - (now - self._last_method_at.get(method, 0.0)),
            0.0,
        )
        if delay > 0:
            self.sleeper(delay)
        now = time.monotonic()
        self._last_request_at = now
        self._last_method_at[method] = now

    def _call(self, method: str, params: list[Any]) -> Any:
        self.stats["logical_calls"] += 1
        self.stats["method_calls"][method] += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}).encode("utf-8")
        self._next_id += 1
        endpoints = list(self.rpc_urls)
        last_error = "RPC request failed"
        attempts = 0
        for round_index in range(self.max_rounds):
            for offset in range(len(endpoints)):
                deadline = getattr(self._deadline_local, "deadline", None)
                remaining = deadline - time.monotonic() if isinstance(deadline, (int, float)) else None
                if remaining is not None and remaining <= 0:
                    last_error = "per-mint timeout budget exhausted"
                    self.stats["errors_by_reason"][last_error] += 1
                    raise SolanaRpcError(last_error)
                endpoint_index = (self._endpoint_cursor + offset) % len(endpoints)
                endpoint = endpoints[endpoint_index]
                if attempts:
                    self.stats["retries"] += 1
                self._pace(method)
                self.stats["http_attempts"] += 1
                self.stats["endpoint_attempts"][endpoint] += 1
                request = Request(
                    endpoint,
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "User-Agent": "Cue-MemeDesk-Stage5/1.0 (public read-only observer)",
                    },
                    method="POST",
                )
                retry_delay = min(self.backoff_base_seconds * (2 ** round_index), 2.0)
                try:
                    request_timeout = min(self.timeout_seconds, remaining) if remaining is not None else self.timeout_seconds
                    with self.opener(request, timeout=request_timeout) as response:
                        payload = json.loads(response.read())
                except HTTPError as exc:
                    status = int(exc.code)
                    if status == 429:
                        try:
                            error_body = exc.read(4096).decode("utf-8", errors="replace").lower()
                        except (OSError, AttributeError):
                            error_body = ""
                        if "specific rpc call" in error_body:
                            last_error = "RPC method blocked by public endpoint"
                        else:
                            retry_after = exc.headers.get("Retry-After") if exc.headers else None
                            try:
                                retry_delay = min(max(float(retry_after), 0.0), 5.0) if retry_after is not None else retry_delay
                            except (TypeError, ValueError):
                                pass
                            last_error = "HTTP 429 rate limited"
                    elif 500 <= status <= 599:
                        last_error = f"HTTP {status} server error"
                    else:
                        last_error = f"HTTP {status} RPC error"
                    self.stats["errors_by_reason"][last_error] += 1
                    attempts += 1
                    if offset < len(endpoints) - 1 or round_index < self.max_rounds - 1:
                        self.stats["failovers"] += 1
                        self.sleeper(retry_delay)
                    continue
                except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    last_error = f"RPC transport {type(exc).__name__}"
                    self.stats["errors_by_reason"][last_error] += 1
                    attempts += 1
                    if offset < len(endpoints) - 1 or round_index < self.max_rounds - 1:
                        self.stats["failovers"] += 1
                        self.sleeper(retry_delay)
                    continue
                if not isinstance(payload, dict):
                    last_error = "RPC response is not an object"
                    self.stats["errors_by_reason"][last_error] += 1
                    attempts += 1
                    continue
                if payload.get("error") is not None:
                    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                    last_error = _rpc_reason(error.get("code"), error.get("message"))
                    self.stats["errors_by_reason"][last_error] += 1
                    attempts += 1
                    if offset < len(endpoints) - 1 or round_index < self.max_rounds - 1:
                        self.stats["failovers"] += 1
                        if "429" in last_error:
                            self.sleeper(retry_delay)
                    continue
                if "result" not in payload:
                    last_error = "RPC response has no result"
                    self.stats["errors_by_reason"][last_error] += 1
                    attempts += 1
                    continue
                self._endpoint_cursor = (endpoint_index + 1) % len(endpoints)
                return payload["result"]
        raise SolanaRpcError(last_error)

    def _account_value(self, address: str) -> dict[str, Any] | None:
        result = self._call("getAccountInfo", [address, {"encoding": "jsonParsed", "commitment": "finalized"}])
        if not isinstance(result, dict):
            return None
        value = result.get("value")
        return value if isinstance(value, dict) else None

    def _multiple_account_values(self, addresses: list[str]) -> list[Any]:
        if not addresses:
            return []
        result = self._call("getMultipleAccounts", [addresses[:100], {"encoding": "jsonParsed", "commitment": "finalized"}])
        if isinstance(result, dict):
            values = result.get("value")
            return values if isinstance(values, list) else []
        return []

    def _transaction(self, signature: str) -> dict[str, Any] | None:
        result = self._call(
            "getTransaction",
            [signature, {"encoding": "jsonParsed", "commitment": "finalized", "maxSupportedTransactionVersion": 1}],
        )
        return result if isinstance(result, dict) else None

    def _mint_account_facts(self, mint: str) -> tuple[dict[str, Any], int | None]:
        facts: dict[str, Any] = {
            "source": "Solana public RPC getAccountInfo",
            "token_program": None,
            "mint_authority": None,
            "freeze_authority": None,
            "token_extensions": None,
            "mint_account_state": "unknown",
            "supply_raw": None,
            "rpc_errors": [],
        }
        try:
            account = self._account_value(mint)
            if account is None:
                facts["mint_account_state"] = "not_found"
                facts["rpc_errors"].append("mint account not found")
                return facts, None
            facts["token_program"] = account.get("owner")
            data = account.get("data") if isinstance(account.get("data"), dict) else {}
            parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
            info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
            if parsed.get("type") != "mint" or not info:
                facts["rpc_errors"].append("account is not a parsed mint account")
                return facts, None
            facts["mint_account_state"] = "available"
            facts["mint_authority"] = info.get("mintAuthority")
            facts["freeze_authority"] = info.get("freezeAuthority")
            try:
                facts["supply_raw"] = int(str((info.get("supply") or {}).get("amount"))) if isinstance(info.get("supply"), dict) else int(str(info.get("supply")))
            except (TypeError, ValueError):
                facts["supply_raw"] = None
            extensions = info.get("extensions")
            if isinstance(extensions, list):
                facts["token_extensions"] = extensions
                candidates: list[dict[str, str]] = []
                seen_candidates: set[tuple[str, str]] = set()
                for extension in extensions:
                    if not isinstance(extension, dict):
                        continue
                    extension_name = str(extension.get("extension") or extension.get("type") or "token-2022 extension")
                    state = extension.get("state") if isinstance(extension.get("state"), dict) else extension.get("info") if isinstance(extension.get("info"), dict) else extension
                    for field_name in ("updateAuthority", "authority", "creator"):
                        address = state.get(field_name)
                        if isinstance(address, str) and address:
                            key = (address, f"{extension_name}.{field_name}")
                            if key not in seen_candidates:
                                seen_candidates.add(key)
                                candidates.append({"address": address, "source": key[1], "confidence": "candidate"})
                    creators = state.get("creators")
                    if isinstance(creators, list):
                        for creator in creators:
                            address = creator.get("address") if isinstance(creator, dict) else None
                            if isinstance(address, str) and address:
                                key = (address, f"{extension_name}.creators")
                                if key not in seen_candidates:
                                    seen_candidates.add(key)
                                    candidates.append({"address": address, "source": key[1], "confidence": "candidate"})
                facts["creator_candidates"] = candidates
            elif facts["token_program"] == SPL_TOKEN_PROGRAM:
                facts["token_extensions"] = []
        except SolanaRpcError as exc:
            facts["rpc_errors"].append(exc.reason)
        return facts, facts.get("supply_raw")

    def _largest_accounts(self, mint: str) -> list[dict[str, Any]]:
        result = self._call("getTokenLargestAccounts", [mint, {"commitment": "finalized"}])
        rows = result.get("value") if isinstance(result, dict) else None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def _holders_facts(
        self,
        mint: str,
        *,
        token_program: str | None,
        supply_raw: int | None,
        pool_address: str | None,
        pool_program_id: str | None,
    ) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "top_10_token_account_concentration_pct": None,
            "holder_account_snapshot": "unknown",
            "holder_distribution": None,
            "holder_token_account_count": None,
            "holder_snapshot_source": None,
            "holder_unknown_reason": "evidence insufficient: no holder snapshot was completed",
            "holder_unknown_reason_category": "evidence_insufficient",
            "rpc_errors": [],
        }
        largest: list[dict[str, Any]] = []
        try:
            largest = self._largest_accounts(mint)
            facts["holder_account_snapshot"] = "largest_accounts_returned" if largest else "no_largest_account_rows"
        except SolanaRpcError as exc:
            facts["rpc_errors"].append(exc.reason)
            facts["holder_account_snapshot"] = "unknown_largest_accounts_unavailable"
            facts["holder_unknown_reason"] = exc.reason
            facts["holder_unknown_reason_category"] = _unknown_reason_category(exc.reason)

        token_accounts = [str(row.get("address")) for row in largest if isinstance(row.get("address"), str)]
        parsed_token_values: list[Any] = []
        if token_accounts:
            try:
                parsed_token_values = self._multiple_account_values(token_accounts)
                if len(parsed_token_values) != len(token_accounts):
                    facts["rpc_errors"].append("parse failure: getMultipleAccounts returned a token-account value count mismatch")
            except SolanaRpcError as exc:
                facts["rpc_errors"].append(exc.reason)
                facts["holder_unknown_reason"] = exc.reason
                facts["holder_unknown_reason_category"] = _unknown_reason_category(exc.reason)
        owner_addresses: list[str] = []
        for value in parsed_token_values:
            data = value.get("data") if isinstance(value, dict) and isinstance(value.get("data"), dict) else {}
            parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
            info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
            owner = info.get("owner")
            if isinstance(owner, str) and owner not in owner_addresses:
                owner_addresses.append(owner)
        owner_values: list[Any] = []
        if owner_addresses:
            try:
                owner_values = self._multiple_account_values(owner_addresses)
                if len(owner_values) != len(owner_addresses):
                    facts["rpc_errors"].append("parse failure: getMultipleAccounts returned an owner-account value count mismatch")
            except SolanaRpcError as exc:
                facts["rpc_errors"].append(exc.reason)
                facts["holder_unknown_reason"] = exc.reason
                facts["holder_unknown_reason_category"] = _unknown_reason_category(exc.reason)
        distribution = holder_proxy_from_accounts(
            largest,
            parsed_token_values,
            owner_values,
            supply_raw=supply_raw,
            pool_address=pool_address,
            pool_program_id=pool_program_id,
        ) if largest else None
        if distribution:
            facts["holder_distribution"] = distribution
            facts["top_10_token_account_concentration_pct"] = distribution.get("top10_concentration_pct")
            if distribution.get("top10_concentration_pct") is not None:
                facts["holder_account_snapshot"] = "observed_top_account_owner_proxy_partial"
                facts["holder_unknown_reason"] = None
                facts["holder_unknown_reason_category"] = None
            else:
                facts["holder_account_snapshot"] = "owner_mapping_incomplete"
                if facts["holder_unknown_reason"] == "evidence insufficient: no holder snapshot was completed":
                    parse_error = next((error for error in facts["rpc_errors"] if str(error).startswith("parse failure:")), None)
                    if parse_error:
                        facts["holder_unknown_reason"] = str(parse_error)
                    else:
                        facts["holder_unknown_reason"] = (
                            "parse failure: top token-account owner could not be mapped for every returned account"
                            if distribution.get("parsed_token_account_count", 0) < distribution.get("observed_token_account_count", 0)
                            else "evidence insufficient: owner aggregation could not be computed from the returned accounts"
                        )
                    facts["holder_unknown_reason_category"] = _unknown_reason_category(facts["holder_unknown_reason"])
        else:
            if facts["holder_unknown_reason"] == "evidence insufficient: no holder snapshot was completed":
                facts["holder_unknown_reason"] = "evidence insufficient: getTokenLargestAccounts returned no usable rows"
                facts["holder_unknown_reason_category"] = "evidence_insufficient"

        # Full getProgramAccounts enumeration is intentionally excluded from a periodic scan:
        # its result grows with every token account and has caused unbounded TLS/response waits.
        # It is not needed for the bounded top-account owner proxy or score.
        facts["holder_token_account_count"] = None
        facts["holder_snapshot_source"] = "getTokenLargestAccounts + batched getMultipleAccounts; full account count deferred to avoid unbounded enumeration"
        return facts

    def _signature_rows(self, address: str, *, limit: int = 1000, before: str | None = None) -> list[dict[str, Any]]:
        config: dict[str, Any] = {"commitment": "finalized", "limit": max(1, min(1000, limit))}
        if isinstance(before, str) and before:
            config["before"] = before
        result = self._call("getSignaturesForAddress", [address, config])
        return [row for row in result if isinstance(row, dict)] if isinstance(result, list) else []

    def _mint_init_rows(self, transaction: Any, mint: str | None = None) -> list[tuple[str | None, str | None, dict[str, Any]]]:
        result = []
        for instruction in _instruction_rows(transaction):
            program, kind, info = _instruction_details(instruction)
            if kind in {"initializemint", "initializemint2"} and (mint is None or info.get("mint") == mint):
                result.append((program, kind, info))
        return result

    def _find_mint_initializer(self, mint: str, *, max_pages: int = 3) -> dict[str, Any]:
        """Inspect the newest signature page's oldest edge, then at most two older pages."""
        result: dict[str, Any] = {
            "deployer_identity": None,
            "developer_identity_confidence": "unknown",
            "candidate_identity_source": None,
            "confirmed_developer_identity": None,
            "mint_creation_signature": None,
            "mint_creation_slot": None,
            "mint_creation_block_time": None,
            "mint_signature_page_at_limit": False,
            "creator_signature_pages_inspected": 0,
            "creator_initializer_transactions_inspected": 0,
            "mint_history_search_complete": False,
            "rpc_errors": [],
        }
        before: str | None = None
        for _ in range(max(1, min(3, max_pages))):
            try:
                rows = self._signature_rows(mint, limit=1000, before=before)
            except SolanaRpcError as exc:
                result["rpc_errors"].append(f"mint history: {exc.reason}")
                break
            result["creator_signature_pages_inspected"] += 1
            if not rows:
                result["mint_history_search_complete"] = True
                break
            full_page = len(rows) >= 1000
            result["mint_signature_page_at_limit"] = full_page
            # On a full page only its oldest row can be the initializer. A short page
            # contains the complete remaining history, so inspect its three oldest rows.
            rows_to_check = [rows[-1]] if full_page else list(reversed(rows[-3:]))
            for row in rows_to_check:
                signature = row.get("signature")
                if not isinstance(signature, str) or not signature:
                    continue
                result["creator_initializer_transactions_inspected"] += 1
                try:
                    transaction = self._transaction(signature)
                except SolanaRpcError as exc:
                    result["rpc_errors"].append(exc.reason)
                    continue
                if not isinstance(transaction, dict) or (transaction.get("meta") or {}).get("err") is not None:
                    continue
                if not self._mint_init_rows(transaction, mint):
                    continue
                fee_payer = _fee_payer(transaction)
                creator = fee_payer or _first_signer(transaction)
                result.update({
                    "deployer_identity": creator,
                    "developer_identity_confidence": "candidate" if creator else "unknown",
                    "candidate_identity_source": "mint initialize transaction fee payer" if fee_payer else "mint initialize transaction first signer; fee payer unavailable",
                    "mint_creation_signature": signature,
                    "mint_creation_slot": row.get("slot"),
                    "mint_creation_block_time": transaction.get("blockTime"),
                    "mint_creation_source": "getSignaturesForAddress paginated with before + getTransaction parsed initializeMint",
                })
                return result
            if not full_page:
                result["mint_history_search_complete"] = True
                break
            before = rows[-1].get("signature")
            if not isinstance(before, str) or not before:
                result["rpc_errors"].append("parse failure: full signature page has no oldest signature for pagination")
                break
        return result

    def _creation_trace(
        self,
        mint: str,
        pool_address: str | None,
        quote_mint: str | None,
        *,
        supply_raw: int | None,
        pair_created_at: Any,
        metadata_candidate_address: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "deployer_identity": None,
            "developer_identity_confidence": "unknown",
            "candidate_identity_source": None,
            "confirmed_developer_identity": None,
            "mint_creation_signature": None,
            "mint_creation_slot": None,
            "mint_creation_block_time": None,
            "mint_signature_page_at_limit": False,
            "creator_signature_pages_inspected": 0,
            "creator_initializer_transactions_inspected": 0,
            "mint_history_search_complete": False,
            "mint_creation_source": "unknown",
            "creator_recent_transaction_sample_count": 0,
            "creator_token_mint_creations_observed": 0,
            "creator_history_sample_complete": False,
            "pool_creator_identity": None,
            "pool_creation_signature": None,
            "pool_creation_source": "unknown",
            "pool_transaction_sample_limit": 3,
            "rapid_dump_suspected": None,
            "rapid_dump_evidence": [],
            "pool_removal_suspected": None,
            "evidence_scope": "bounded public RPC signatures/transactions; a sample cannot prove full historical absence",
            "rpc_errors": [],
        }
        if isinstance(metadata_candidate_address, str) and metadata_candidate_address:
            result.update({
                "deployer_identity": metadata_candidate_address,
                "developer_identity_confidence": "candidate",
                "candidate_identity_source": "Token-2022 metadata update authority/creator; not confirmed as deployer",
                "mint_creation_source": "Token-2022 metadata checked first; mint initializer signature not queried",
            })
        else:
            result.update(self._find_mint_initializer(mint))

        pool_signatures: list[dict[str, Any]] = []
        pool_program_id = None
        pool_creation_tx = None
        pool_sample_transactions: list[dict[str, Any]] = []
        pool_removal_suspected: bool | None = None
        if isinstance(pool_address, str) and pool_address:
            try:
                pool_info = self._account_value(pool_address)
                if isinstance(pool_info, dict):
                    pool_program_id = pool_info.get("owner")
            except SolanaRpcError as exc:
                result["rpc_errors"].append(f"pool account info: {exc.reason}")
            try:
                pool_signatures = self._signature_rows(pool_address, limit=1000)
                if pool_signatures and len(pool_signatures) < 1000:
                    oldest = pool_signatures[-1]
                    signature = oldest.get("signature")
                    if isinstance(signature, str):
                        pool_creation_tx = self._transaction(signature)
                        if isinstance(pool_creation_tx, dict) and (pool_creation_tx.get("meta") or {}).get("err") is None:
                            creation_instruction_seen = False
                            for instruction in _instruction_rows(pool_creation_tx):
                                program, kind, _ = _instruction_details(instruction)
                                if program == pool_program_id and kind and ("initialize" in kind or "create" in kind):
                                    creation_instruction_seen = True
                                    break
                            if creation_instruction_seen:
                                pool_fee_payer = _fee_payer(pool_creation_tx)
                                result["pool_creator_identity"] = pool_fee_payer or _first_signer(pool_creation_tx)
                                if result["pool_creator_identity"] and result.get("developer_identity_confidence") == "unknown":
                                    result["developer_identity_confidence"] = "candidate"
                                    result["candidate_identity_source"] = "pool initialize/create transaction fee payer or first signer"
                                result["pool_creation_signature"] = signature
                                result["pool_creation_source"] = "getSignaturesForAddress + parsed pool-program initialize/create transaction"
            except SolanaRpcError as exc:
                result["rpc_errors"].append(f"pool creation history: {exc.reason}")

            removal_seen = False
            pool_sampled = 0
            for row in pool_signatures:
                signature = row.get("signature") if isinstance(row, dict) else None
                if not isinstance(signature, str) or row.get("err") is not None or pool_sampled >= 3:
                    continue
                try:
                    transaction = self._transaction(signature)
                except SolanaRpcError as exc:
                    result["rpc_errors"].append(f"pool transaction sample: {exc.reason}")
                    continue
                if not isinstance(transaction, dict) or (transaction.get("meta") or {}).get("err") is not None:
                    continue
                pool_sampled += 1
                pool_sample_transactions.append({"signature": signature, "row": row, "transaction": transaction})
                logs = (transaction.get("meta") or {}).get("logMessages") or []
                log_text = " ".join(str(line).lower() for line in logs)
                pool_instruction_names = [
                    kind for program, kind, _ in (_instruction_details(item) for item in _instruction_rows(transaction))
                    if program == pool_program_id and kind
                ]
                if any("remove" in kind or "withdraw" in kind for kind in pool_instruction_names) or (
                    ("remove liquidity" in log_text or "withdraw liquidity" in log_text)
                    and any(pool_program_id and pool_program_id in str(line) for line in logs)
                ):
                    removal_seen = True
            pool_removal_suspected = removal_seen if pool_sampled else None

        deployer = result.get("deployer_identity")
        launch_count = 0
        inspected = 0
        rapid_dump_evidence: list[dict[str, Any]] = []
        pool_time_seconds = None
        if isinstance(pair_created_at, (int, float)) and pair_created_at > 0:
            pool_time_seconds = float(pair_created_at) / 1000.0
        elif isinstance(pair_created_at, str):
            try:
                parsed_time = datetime.fromisoformat(pair_created_at.replace("Z", "+00:00"))
                pool_time_seconds = parsed_time.astimezone(timezone.utc).timestamp()
            except (ValueError, OverflowError):
                pool_time_seconds = None
        if isinstance(deployer, str):
            try:
                creator_signatures = self._signature_rows(deployer, limit=8)
                excluded = {result.get("mint_creation_signature"), result.get("pool_creation_signature")}
                for row in creator_signatures:
                    signature = row.get("signature")
                    if not isinstance(signature, str) or signature in excluded:
                        continue
                    if inspected >= 3:
                        break
                    try:
                        transaction = self._transaction(signature)
                    except SolanaRpcError as exc:
                        result["rpc_errors"].append(f"creator history transaction: {exc.reason}")
                        continue
                    if not isinstance(transaction, dict) or (transaction.get("meta") or {}).get("err") is not None:
                        continue
                    inspected += 1
                    launch_count += len(self._mint_init_rows(transaction))
                    tx_time = transaction.get("blockTime")
                    window_start = pool_time_seconds
                    if window_start is None and isinstance(result.get("mint_creation_block_time"), (int, float)):
                        window_start = float(result["mint_creation_block_time"])
                    creator_delta = _token_deltas(transaction, mint).get(deployer, 0)
                    if (
                        supply_raw is not None and supply_raw > 0 and creator_delta < 0
                        and _is_swap_transaction(transaction) and isinstance(tx_time, (int, float))
                        and window_start is not None and 0 <= float(tx_time) - window_start <= 600
                        and -creator_delta >= supply_raw * 0.5
                    ):
                        rapid_dump_evidence.append({
                            "signature": signature,
                            "seconds_after_pool_start": round(float(tx_time) - window_start, 3),
                            "creator_token_delta_raw": creator_delta,
                            "current_supply_raw": supply_raw,
                            "criterion": "sampled swap with creator net outflow >=50% of current supply within 600 seconds",
                        })
                result["creator_recent_transaction_sample_count"] = inspected
                result["creator_token_mint_creations_observed"] = launch_count
                eligible_signatures = [
                    row for row in creator_signatures
                    if isinstance(row.get("signature"), str) and row.get("signature") not in excluded
                ]
                result["creator_history_sample_complete"] = len(creator_signatures) < 4 and inspected == len(eligible_signatures)
            except SolanaRpcError as exc:
                result["rpc_errors"].append(f"creator signatures: {exc.reason}")
        result["pool_history_sample_count"] = len(pool_signatures)
        result["pool_transaction_sample_limit"] = 3
        result["pool_creation_history_truncated"] = len(pool_signatures) >= 1000
        result["pool_program_id"] = pool_program_id
        result["pool_creation_transaction_available"] = isinstance(pool_creation_tx, dict)
        result["pool_creation_initialized_mints"] = sorted({
            info.get("mint")
            for _, _, info in self._mint_init_rows(pool_creation_tx)
            if isinstance(info.get("mint"), str) and info.get("mint") not in {mint, quote_mint}
        }) if isinstance(pool_creation_tx, dict) else []
        result["pool_creation_transaction"] = pool_creation_tx
        result["pool_signature_rows"] = pool_signatures
        result["pool_sample_transactions"] = pool_sample_transactions
        result["creator_identity_found"] = isinstance(deployer, str)
        result["rapid_dump_suspected"] = bool(rapid_dump_evidence) if inspected else None
        result["rapid_dump_evidence"] = rapid_dump_evidence
        result["pool_removal_suspected"] = pool_removal_suspected
        result["rpc_errors"] = list(dict.fromkeys(result["rpc_errors"]))
        return result

    def _developer_facts(
        self,
        trace: dict[str, Any],
        *,
        mint: str,
        supply_raw: int | None,
        pool_created_at: str | None,
        metadata_candidates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        metadata_candidates = metadata_candidates or []
        metadata_candidate = next((row for row in metadata_candidates if isinstance(row, dict) and isinstance(row.get("address"), str)), None)
        creator = trace.get("deployer_identity") or (metadata_candidate.get("address") if metadata_candidate else None)
        identity_source = trace.get("candidate_identity_source") or (metadata_candidate.get("source") if metadata_candidate else None)
        inspected = int(trace.get("creator_recent_transaction_sample_count") or 0)
        launch_count = int(trace.get("creator_token_mint_creations_observed") or 0)
        creation_time = trace.get("mint_creation_block_time")
        return {
            "candidate_developer_identity": creator,
            "developer_identity_confidence": "candidate" if creator else "unknown",
            "candidate_identity_source": identity_source,
            "confirmed_developer_identity": None,
            "metadata_creator_candidates": metadata_candidates,
            "deployer_identity": creator,
            "pool_creator_identity": trace.get("pool_creator_identity"),
            "mint_creation_signature": trace.get("mint_creation_signature"),
            "mint_creation_block_time": creation_time,
            "mint_signature_page_at_limit": trace.get("mint_signature_page_at_limit", False),
            "creator_signature_pages_inspected": trace.get("creator_signature_pages_inspected", 0),
            "creator_initializer_transactions_inspected": trace.get("creator_initializer_transactions_inspected", 0),
            "mint_history_search_complete": trace.get("mint_history_search_complete", False),
            "creator_recent_transaction_sample_count": inspected,
            "creator_token_mint_creations_observed": launch_count,
            "creator_history_sample_complete": trace.get("creator_history_sample_complete", False),
            "cross_token_rug_history_complete": False,
            "prior_tokens_checked": 0,
            "prior_token_rug_count": None,
            "creator_current_supply_holding_pct": None,
            "creator_still_holds_large_supply": None,
            "old_pool_emptied": None,
            "history_unknown_reason": "public RPC sample does not enumerate every prior token/pool or current creator holdings",
            "rapid_dump_suspected": trace.get("rapid_dump_suspected"),
            "rapid_dump_evidence": trace.get("rapid_dump_evidence", []),
            "pool_removal_suspected": trace.get("pool_removal_suspected"),
            "pool_history_sample_count": trace.get("pool_history_sample_count", 0),
            "pool_creation_history_truncated": trace.get("pool_creation_history_truncated", False),
            "pool_program_id": trace.get("pool_program_id"),
            "evidence_scope": trace.get("evidence_scope"),
            "unknown_reasons": list(trace.get("rpc_errors") or []),
        }

    def _lp_status(self, trace: dict[str, Any], *, mint: str, quote_mint: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "unknown",
            "verified": False,
            "lp_mint": None,
            "supply_raw": None,
            "incinerator_balance_raw": 0,
            "all_remaining_lp_at_incinerator": False,
            "lock_program_verified": False,
            "reason": "LP mint/lock account not established from the public pool-creation transaction",
            "evidence_source": "Solana public RPC; no inference from pool brand or display liquidity",
        }
        transaction = trace.get("pool_creation_transaction")
        if not isinstance(transaction, dict):
            return result
        candidates = sorted({
            info.get("mint")
            for _, _, info in self._mint_init_rows(transaction)
            if isinstance(info.get("mint"), str) and info.get("mint") not in {mint, quote_mint}
        })
        if len(candidates) != 1:
            result["reason"] = "pool creation transaction did not identify exactly one non-pair LP mint"
            result["lp_mint_candidates"] = candidates
            return result
        lp_mint = candidates[0]
        result["lp_mint"] = lp_mint
        try:
            supply_result = self._call("getTokenSupply", [lp_mint, {"commitment": "finalized"}])
            value = supply_result.get("value") if isinstance(supply_result, dict) else None
            supply_raw = int(str(value.get("amount"))) if isinstance(value, dict) else None
            result["supply_raw"] = supply_raw
            largest = self._largest_accounts(lp_mint)
            addresses = [str(row.get("address")) for row in largest if isinstance(row.get("address"), str)]
            token_values = self._multiple_account_values(addresses)
            owners: list[str] = []
            for account in token_values:
                data = account.get("data") if isinstance(account, dict) and isinstance(account.get("data"), dict) else {}
                parsed = data.get("parsed") if isinstance(data.get("parsed"), dict) else {}
                info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
                if isinstance(info.get("owner"), str):
                    owners.append(info["owner"])
            incinerator_balance = sum(
                int(str(row.get("amount") or 0))
                for row in largest
                if isinstance(row, dict) and row.get("address") in addresses
                and owners[addresses.index(row.get("address"))] == INCINERATOR_ADDRESS
            ) if len(owners) == len(addresses) else 0
            top_sum = sum(int(str(row.get("amount") or 0)) for row in largest if isinstance(row, dict))
            burned_all = bool(supply_raw and supply_raw > 0 and incinerator_balance >= supply_raw and top_sum >= supply_raw)
            result.update({
                "incinerator_balance_raw": incinerator_balance,
                "top_20_supply_sum_raw": top_sum,
                "all_remaining_lp_at_incinerator": burned_all,
                "status": "burned" if burned_all else "unknown",
                "verified": burned_all,
                "reason": "100% of current LP supply is held by the verified incinerator address" if burned_all else "LP mint is identified, but current holder data does not verify a complete burn; lock status has no generic authoritative registry",
            })
        except (SolanaRpcError, TypeError, ValueError) as exc:
            result["reason"] = f"LP supply/holder evidence unavailable: {getattr(exc, 'reason', type(exc).__name__)}"
        return result

    def _volume_facts(self, trace: dict[str, Any], *, mint: str, pair: dict[str, Any] | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "sampled_pool_transactions": 0,
            "sampled_swap_transactions": 0,
            "distinct_observed_buyer_addresses": None,
            "distinct_observed_seller_addresses": None,
            "round_trip_wallet_address_count": None,
            "wash_suspicion_ratio": None,
            "wash_estimate": "unknown; bounded transaction sample and wallet-address heuristic, not proof of common ownership",
            "transaction_sample_limit": 3,
            "sample_source": "getSignaturesForAddress(pool) + getTransaction parsed token-balance changes",
            "unknown_reason": None,
        }
        samples = trace.get("pool_sample_transactions") if isinstance(trace.get("pool_sample_transactions"), list) else []
        buyers: set[str] = set()
        sellers: set[str] = set()
        sampled_pool = 0
        sampled_swaps = 0
        sample_limit = min(3, max(1, int(trace.get("pool_transaction_sample_limit") or 3)))
        result["transaction_sample_limit"] = sample_limit
        for sample in samples:
            transaction = sample.get("transaction") if isinstance(sample, dict) else None
            if not isinstance(transaction, dict) or sampled_pool >= sample_limit:
                continue
            if not isinstance(transaction, dict) or (transaction.get("meta") or {}).get("err") is not None:
                continue
            sampled_pool += 1
            if not _is_swap_transaction(transaction):
                continue
            deltas = _token_deltas(transaction, mint)
            if not deltas:
                continue
            sampled_swaps += 1
            buyers.update(owner for owner, delta in deltas.items() if delta > 0)
            sellers.update(owner for owner, delta in deltas.items() if delta < 0)
        actors = buyers | sellers
        round_trips = buyers & sellers
        if sampled_swaps:
            result.update({
                "sampled_pool_transactions": sampled_pool,
                "sampled_swap_transactions": sampled_swaps,
                "distinct_observed_buyer_addresses": len(buyers),
                "distinct_observed_seller_addresses": len(sellers),
                "round_trip_wallet_address_count": len(round_trips),
                "wash_suspicion_ratio": round(len(round_trips) / max(1, len(actors)), 6),
                "wash_estimate": "heuristic: sampled address was observed both buying and selling the token; addresses do not prove independent people or coordinated wash trading",
            })
        elif result["unknown_reason"] is None:
            result["unknown_reason"] = "no parsed target-mint swap balance changes in the bounded sample"
        return result

    def _scan_mint_static_facts(self, mint: str) -> tuple[dict[str, Any], int | None]:
        with self._mint_static_cache_lock:
            cached = self._mint_static_cache.get(mint)
        now = time.time()
        if isinstance(cached, dict) and now - float(cached.get("cached_at_epoch", 0) or 0) <= 86_400:
            static = cached.get("facts") if isinstance(cached.get("facts"), dict) else {}
            facts = {**static, "rpc_errors": []}
            self.stats["static_cache_hits"] = self.stats.get("static_cache_hits", 0) + 1
            try:
                result = self._call("getTokenSupply", [mint, {"commitment": "finalized"}])
                value = result.get("value") if isinstance(result, dict) else None
                supply_raw = int(str(value.get("amount"))) if isinstance(value, dict) else None
            except (SolanaRpcError, TypeError, ValueError) as exc:
                facts["rpc_errors"].append(getattr(exc, "reason", type(exc).__name__))
                supply_raw = None
            return facts, supply_raw

        self.stats["static_cache_misses"] = self.stats.get("static_cache_misses", 0) + 1
        facts, supply_raw = self._mint_account_facts(mint)
        if facts.get("mint_account_state") == "available":
            static_keys = (
                "source", "token_program", "mint_authority", "freeze_authority",
                "token_extensions", "mint_account_state", "creator_candidates",
            )
            static = {key: facts[key] for key in static_keys if key in facts}
            with self._mint_static_cache_lock:
                self._mint_static_cache[mint] = {"cached_at_epoch": now, "facts": static}
                if self.cache_path is not None:
                    self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    temp = self.cache_path.with_name(self.cache_path.name + f".{threading.get_ident()}.tmp")
                    temp.write_text(json.dumps({"version": 1, "mints": self._mint_static_cache}, sort_keys=True), encoding="utf-8")
                    os.replace(temp, self.cache_path)
        return facts, supply_raw

    def scan_facts(
        self,
        mint: str,
        *,
        pool_address: str | None = None,
        quote_mint: str | None = None,
        pair: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Collect only scan-critical facts; deliberately defers unbounded counts and deep histories."""
        previous = getattr(self._deadline_local, "deadline", None)
        self._deadline_local.deadline = time.monotonic() + self.mint_timeout_seconds
        try:
            return self._scan_facts(mint, pool_address=pool_address, quote_mint=quote_mint, pair=pair)
        finally:
            if previous is None:
                try:
                    del self._deadline_local.deadline
                except AttributeError:
                    pass
            else:
                self._deadline_local.deadline = previous

    def _scan_facts(
        self,
        mint: str,
        *,
        pool_address: str | None = None,
        quote_mint: str | None = None,
        pair: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "source": list(self.rpc_urls),
            "mint_authority": None,
            "freeze_authority": None,
            "token_extensions": None,
            "mint_account_state": "unknown",
            "top_10_token_account_concentration_pct": None,
            "holder_account_snapshot": "unknown",
            "holder_distribution": None,
            "holder_token_account_count": None,
            "developer_history": None,
            "lp_lock_status": "unknown",
            "lp_evidence": {
                "status": "unknown", "verified": False,
                "reason": "deep pool/LP transaction inspection deferred in the latency-bounded scan",
            },
            "volume_facts": {
                "sampled_pool_transactions": 0, "sampled_swap_transactions": 0,
                "distinct_observed_buyer_addresses": None, "distinct_observed_seller_addresses": None,
                "round_trip_wallet_address_count": None, "wash_suspicion_ratio": None,
                "transaction_sample_limit": 0,
                "sample_source": "DexScreener aggregate counts only; on-chain transaction sampling deferred",
                "unknown_reason": "evidence insufficient: on-chain swap sample deferred to keep the 15-minute scan bounded",
            },
            "rpc_errors": [],
        }
        mint_facts, supply_raw = self._scan_mint_static_facts(mint)
        facts.update({key: value for key, value in mint_facts.items() if key != "rpc_errors"})
        facts["rpc_errors"].extend(mint_facts.get("rpc_errors", []))

        metadata_candidates = mint_facts.get("creator_candidates") if isinstance(mint_facts.get("creator_candidates"), list) else []
        metadata_candidate = next((row for row in metadata_candidates if isinstance(row, dict) and isinstance(row.get("address"), str)), None)
        trace: dict[str, Any] = {
            "deployer_identity": metadata_candidate.get("address") if metadata_candidate else None,
            "developer_identity_confidence": "candidate" if metadata_candidate else "unknown",
            "candidate_identity_source": metadata_candidate.get("source") if metadata_candidate else None,
            "confirmed_developer_identity": None,
            "mint_signature_page_at_limit": False,
            "creator_signature_pages_inspected": 0,
            "creator_initializer_transactions_inspected": 0,
            "mint_history_search_complete": False,
            "creator_recent_transaction_sample_count": 0,
            "creator_token_mint_creations_observed": 0,
            "creator_history_sample_complete": False,
            "pool_creator_identity": None,
            "pool_removal_suspected": None,
            "pool_history_sample_count": 0,
            "rapid_dump_suspected": None,
            "rapid_dump_evidence": [],
            "evidence_scope": "bounded public RPC; no deep creator/pool history or complete prior-token enumeration",
            "rpc_errors": [],
        }
        if not metadata_candidate:
            trace.update(self._find_mint_initializer(mint))

        identity = trace.get("deployer_identity")
        if identity:
            identity_reason = None
            identity_category = None
        elif trace["rpc_errors"]:
            identity_reason = str(trace["rpc_errors"][0])
            identity_category = _unknown_reason_category(identity_reason)
        elif trace.get("mint_history_search_complete"):
            identity_reason = "parse failure: searched mint signature history contained no parsed initializeMint instruction for this mint"
            identity_category = "parse_failure"
        elif trace.get("mint_signature_page_at_limit"):
            identity_reason = "evidence insufficient: mint initializer not found within the bounded three-page signature probe; older history may remain"
            identity_category = "evidence_insufficient"
        else:
            identity_reason = "evidence insufficient: no mint signatures were returned by the public RPC"
            identity_category = "evidence_insufficient"
        trace["identity_resolution_reason"] = identity_reason
        trace["identity_resolution_category"] = identity_category
        developer = self._developer_facts(
            trace, mint=mint, supply_raw=supply_raw,
            pool_created_at=str((pair or {}).get("pairCreatedAt") or ""),
            metadata_candidates=metadata_candidates,
        )
        developer["identity_resolution_reason"] = identity_reason
        developer["identity_resolution_category"] = identity_category
        facts["developer_history"] = developer
        facts["rpc_errors"].extend(trace.get("rpc_errors", []))

        holders = self._holders_facts(
            mint, token_program=facts.get("token_program"), supply_raw=supply_raw,
            pool_address=pool_address, pool_program_id=None,
        )
        for key, value in holders.items():
            if key == "rpc_errors":
                facts["rpc_errors"].extend(value)
            else:
                facts[key] = value
        facts["rpc_errors"] = list(dict.fromkeys(str(item) for item in facts["rpc_errors"] if item))
        return facts

    def mint_facts(
        self,
        mint: str,
        *,
        pool_address: str | None = None,
        quote_mint: str | None = None,
        pair: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Collect bounded read-only evidence; any incomplete chain fact remains explicitly unknown."""
        facts: dict[str, Any] = {
            "source": list(self.rpc_urls),
            "mint_authority": None,
            "freeze_authority": None,
            "token_extensions": None,
            "mint_account_state": "unknown",
            "top_10_token_account_concentration_pct": None,
            "holder_account_snapshot": "unknown",
            "holder_distribution": None,
            "holder_token_account_count": None,
            "developer_history": None,
            "lp_lock_status": "unknown",
            "lp_evidence": None,
            "volume_facts": None,
            "rpc_errors": [],
        }
        mint_facts, supply_raw = self._mint_account_facts(mint)
        facts.update({key: value for key, value in mint_facts.items() if key != "rpc_errors"})
        facts["rpc_errors"].extend(mint_facts.get("rpc_errors", []))
        created_at = None
        if isinstance(pair, dict):
            created_at = pair.get("pairCreatedAt")

        trace = self._creation_trace(
            mint,
            pool_address,
            quote_mint,
            supply_raw=supply_raw,
            pair_created_at=created_at,
            metadata_candidate_address=next((row.get("address") for row in mint_facts.get("creator_candidates", []) if isinstance(row, dict) and isinstance(row.get("address"), str)), None),
        )
        facts["developer_history"] = self._developer_facts(
            trace,
            mint=mint,
            supply_raw=supply_raw,
            pool_created_at=str(created_at) if created_at else None,
            metadata_candidates=mint_facts.get("creator_candidates") if isinstance(mint_facts.get("creator_candidates"), list) else [],
        )
        facts["rpc_errors"].extend(trace.get("rpc_errors", []))
        pool_program_id = trace.get("pool_program_id")

        holders = self._holders_facts(
            mint,
            token_program=facts.get("token_program"),
            supply_raw=supply_raw,
            pool_address=pool_address,
            pool_program_id=pool_program_id,
        )
        for key, value in holders.items():
            if key == "rpc_errors":
                facts["rpc_errors"].extend(value)
            else:
                facts[key] = value

        lp = self._lp_status(trace, mint=mint, quote_mint=quote_mint)
        facts["lp_evidence"] = lp
        facts["lp_lock_status"] = lp.get("status", "unknown")
        if lp.get("reason") and not lp.get("verified"):
            facts["rpc_errors"].append(f"liquidity LP status: {lp['reason']}")

        facts["volume_facts"] = self._volume_facts(trace, mint=mint, pair=pair)
        if facts["volume_facts"].get("unknown_reason"):
            facts["rpc_errors"].append(f"volume transaction sample: {facts['volume_facts']['unknown_reason']}")
        facts["rpc_errors"] = list(dict.fromkeys(str(item) for item in facts["rpc_errors"] if item))
        return facts
