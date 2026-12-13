from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any

from .config import Settings


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def _finite_positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _quote_facts(
    quote: Any,
    *,
    name: str,
    expected_side: str,
    mint: Any,
    quote_mint: Any,
    now: datetime,
    max_age_seconds: int,
    max_impact_bps: int,
    max_slippage_bps: int,
) -> dict[str, Any]:
    if not isinstance(quote, dict):
        return {"present": False, "fresh": False, "route_ok": False, "terms_ok": False,
                "impact_ok": False, "slippage_ok": False, "age_seconds": None, "reason": f"{name} quote is absent."}
    stamp = quote.get("quote_time_utc")
    age: float | None = None
    try:
        age = (now - _utc(str(stamp))).total_seconds()
    except (TypeError, ValueError, OverflowError):
        pass
    fresh = age is not None and 0 <= age <= max_age_seconds
    if expected_side == "buy":
        expected_input, expected_output = quote_mint, mint
    else:
        expected_input, expected_output = mint, quote_mint
    terms_ok = (
        quote.get("side") == expected_side
        and quote.get("input_mint") == expected_input
        and quote.get("output_mint") == expected_output
        and _finite_positive(quote.get("input_amount"))
        and _finite_positive(quote.get("output_amount"))
        and _finite_positive(quote.get("minimum_output_amount"))
        and float(quote.get("minimum_output_amount")) <= float(quote.get("output_amount"))
    )
    route_ok = quote.get("route_available") is True and isinstance(quote.get("route_id"), str) and bool(quote.get("route_id"))
    impact = quote.get("price_impact_bps")
    impact_ok = isinstance(impact, (int, float)) and not isinstance(impact, bool) and math.isfinite(impact) and 0 <= impact <= max_impact_bps
    slippage_bps = None
    if terms_ok:
        slippage_bps = (1.0 - float(quote["minimum_output_amount"]) / float(quote["output_amount"])) * 10_000.0
    slippage_ok = slippage_bps is not None and 0 <= slippage_bps <= max_slippage_bps + 1e-9
    return {
        "present": True,
        "fresh": fresh,
        "route_ok": route_ok,
        "terms_ok": terms_ok,
        "impact_ok": impact_ok,
        "slippage_ok": slippage_ok,
        "age_seconds": round(age, 3) if age is not None else None,
        "input_amount": quote.get("input_amount"),
        "output_amount": quote.get("output_amount"),
        "minimum_output_amount": quote.get("minimum_output_amount"),
        "price_impact_bps": impact,
        "slippage_bps": round(slippage_bps, 6) if slippage_bps is not None else None,
        "route_id": quote.get("route_id"),
        "quote_time_utc": stamp,
        "reason": "Quote terms are checked against the intended side and mint pair.",
    }


def challenge_raw_evidence(
    signal: dict[str, Any],
    observation: dict[str, Any],
    *,
    settings: Settings | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """CHALLENGER reads raw candidate evidence only; no RESEARCHER summary is accepted."""
    settings = settings or Settings()
    settings.validate()
    now = _utc(now_utc) if now_utc else datetime.now(timezone.utc)
    observed = _utc(str(observation.get("observed_at_utc") or signal.get("observed_at_utc") or ""))
    retrieval_age = max(0.0, (now - observed).total_seconds())

    checks: list[dict[str, Any]] = []

    def record(name: str, passed: bool, evidence: Any, reason: str) -> None:
        checks.append({"check": name, "passed": bool(passed), "evidence": evidence, "reason": reason})

    identity_ok = (
        signal.get("chain_id") == observation.get("chain_id") == "solana"
        and signal.get("mint") == observation.get("mint")
        and signal.get("pool_address") == observation.get("pool_address")
        and bool(signal.get("mint"))
        and bool(signal.get("pool_address"))
    )
    record("chain_mint_pool_identity", identity_ok, {
        "signal_chain": signal.get("chain_id"), "observation_chain": observation.get("chain_id"),
        "signal_mint": signal.get("mint"), "observation_mint": observation.get("mint"),
        "signal_pool": signal.get("pool_address"), "observation_pool": observation.get("pool_address"),
        "ticker_is_identity": False,
    }, "Signal and recorded pool must match by chain + mint + pool; ticker is display-only.")

    fresh = retrieval_age <= settings.max_quote_age_seconds
    record("collector_retrieval_age", fresh, {
        "age_seconds": round(retrieval_age, 3), "max_seconds": settings.max_quote_age_seconds,
    }, "Collector retrieval time is within policy." if fresh else "Candidate snapshot exceeded the configured age limit.")

    provider_timestamp = observation.get("provider_updated_at_utc")
    provider_age: float | None = None
    provider_fresh = False
    if isinstance(provider_timestamp, str) and provider_timestamp:
        try:
            provider_age = (now - _utc(provider_timestamp)).total_seconds()
            provider_fresh = 0.0 <= provider_age <= settings.max_quote_age_seconds
        except (TypeError, ValueError, OverflowError):
            provider_fresh = False
    record("provider_source_freshness", provider_fresh, {
        "provider_updated_at_utc": provider_timestamp,
        "provider_age_seconds": round(provider_age, 3) if provider_age is not None else None,
        "max_age_seconds": settings.max_quote_age_seconds,
        "timestamp_kind": observation.get("timestamp_kind"),
    }, "Provider source timestamp is parseable and within policy." if provider_fresh else "Provider source timestamp is absent, invalid, future-dated or stale; retrieval time alone cannot establish source freshness.")

    quote_mint = observation.get("quote_mint")
    quote_matches = quote_mint == settings.quote_asset_mint
    record("quote_asset_alignment", quote_matches, {
        "pool_quote_mint": quote_mint, "configured_quote_asset_mint": settings.quote_asset_mint,
    }, "Pool quote asset matches configured simulation quote." if quote_matches else "Pool quote mint differs from the configured quote asset; do not normalize this as a USDC route.")

    pool_age = observation.get("pool_age_seconds_at_observation")
    age_ok = isinstance(pool_age, (int, float)) and not isinstance(pool_age, bool) and pool_age >= settings.min_pool_age_seconds
    record("minimum_pool_age", age_ok, {"pool_age_seconds": pool_age, "minimum_seconds": settings.min_pool_age_seconds},
           "Pool age meets configured screen." if age_ok else "Pool age is absent or below the configured minimum.")

    displayed_liquidity = observation.get("pool_liquidity_usd")
    displayed_depth_ok = isinstance(displayed_liquidity, (int, float)) and not isinstance(displayed_liquidity, bool) and displayed_liquidity >= settings.min_quote_depth_usd
    record("displayed_liquidity_screen", displayed_depth_ok, {
        "reported_total_pool_liquidity_usd": displayed_liquidity,
        "minimum_screen_usd": settings.min_quote_depth_usd,
        "is_executable_depth": False,
    }, "Displayed pool liquidity clears only the screening proxy; it is not executable quote depth." if displayed_depth_ok else "Displayed total pool liquidity is below the configured screening proxy.")

    for field, label in (
        ("token_program", "token program"),
        ("mint_authority", "mint authority state"),
        ("freeze_authority", "freeze authority state"),
        ("token_extensions", "token extension and transfer behavior"),
        ("holder_distribution", "holder distribution with pool/escrow exclusions"),
    ):
        present = observation.get(field) is not None
        record(field, present, {"present": present, "value": observation.get(field)},
               f"{label} evidence is available." if present else f"Required {label} evidence is not available from the recorded Stage 1 observation.")

    entry = _quote_facts(
        observation.get("entry_quote"), name="entry", expected_side="buy", mint=signal.get("mint"),
        quote_mint=settings.quote_asset_mint, now=now, max_age_seconds=settings.max_quote_age_seconds,
        max_impact_bps=settings.max_price_impact_bps, max_slippage_bps=settings.max_slippage_bps,
    )
    exit_quote = _quote_facts(
        observation.get("exit_quote"), name="exit", expected_side="sell", mint=signal.get("mint"),
        quote_mint=settings.quote_asset_mint, now=now, max_age_seconds=settings.max_quote_age_seconds,
        max_impact_bps=settings.max_price_impact_bps, max_slippage_bps=settings.max_slippage_bps,
    )
    record("entry_quote", entry["present"], entry, "Fresh, size-matched entry route quote is present." if entry["present"] else "Required fresh entry route quote is absent.")
    record("exit_quote", exit_quote["present"], exit_quote, "Separate hypothetical sell route quote is present." if exit_quote["present"] else "Required size-matched hypothetical exit quote is absent.")
    for name, facts in (("entry_quote", entry), ("exit_quote", exit_quote)):
        if facts["present"]:
            record(f"{name}_freshness", facts["fresh"], {"age_seconds": facts["age_seconds"], "max_age_seconds": settings.max_quote_age_seconds},
                   "Quote timestamp is within the configured freshness window." if facts["fresh"] else "Quote is stale, future-dated or has an invalid timestamp.")
            record(f"{name}_route", facts["route_ok"], {"route_available": facts.get("route_ok"), "route_id": facts.get("route_id")},
                   "A route identifier is available." if facts["route_ok"] else "No usable route is available; displayed liquidity is not a substitute.")
            record(f"{name}_terms", facts["terms_ok"], facts,
                   "Quote mint direction and positive amount/minimum-output terms are valid." if facts["terms_ok"] else "Quote direction, mint, amount or minimum-output terms do not match the plan.")
            record(f"{name}_price_impact", facts["impact_ok"], {"price_impact_bps": facts.get("price_impact_bps"), "max_price_impact_bps": settings.max_price_impact_bps},
                   "Quote impact is within policy." if facts["impact_ok"] else "Quote impact is absent, invalid or above the configured cap.")
            record(f"{name}_slippage", facts["slippage_ok"], {"slippage_bps": facts.get("slippage_bps"), "max_slippage_bps": settings.max_slippage_bps},
                   "Minimum-output slippage is within policy." if facts["slippage_ok"] else "Minimum-output slippage is absent, invalid or above the configured cap.")
    entry_debit_ok = entry["present"] and entry["terms_ok"] and float(entry.get("input_amount") or 0) <= settings.max_order_debit_usdc
    record("entry_quote_order_debit", entry_debit_ok, {
        "quoted_debit_usdc": entry.get("input_amount"),
        "max_order_debit_usdc": settings.max_order_debit_usdc,
    }, "Entry quote debit is within the per-plan cap." if entry_debit_ok else "Entry quote debit is absent, invalid or above the per-plan cap.")
    entry_exit_match = (
        entry["present"] and exit_quote["present"] and entry["terms_ok"] and exit_quote["terms_ok"]
        and math.isclose(float(entry.get("output_amount") or 0), float(exit_quote.get("input_amount") or 0), rel_tol=1e-6, abs_tol=1e-9)
    )
    record("exit_quote_size_match", entry_exit_match, {
        "entry_expected_token_amount": entry.get("output_amount"),
        "exit_input_token_amount": exit_quote.get("input_amount"),
    }, "Exit quote uses the exact entry token amount." if entry_exit_match else "Exit quote is missing or does not use the intended entry size.")

    failed = [check["check"] for check in checks if not check["passed"]]
    decision = "PASS" if not failed else "VETO"
    resolution = [
        "Obtain a fresh, independently sourced quote for the exact configured quote mint and intended amount.",
        "Obtain a separate fresh sell quote for the same token amount, including route and minimum-output terms.",
        "Verify mint/freeze authorities, token program and transfer-affecting extensions from an allowed public source.",
        "Obtain holder concentration data and exclude verified pool/escrow balances before concentration checks.",
        "Use a provider/source timestamp or independent current observation that satisfies the freshness policy.",
    ]
    return {
        "schema_version": 1,
        "role": "CHALLENGER",
        "signal_id": signal.get("signal_id"),
        "decision": decision,
        "veto_priority": True,
        "checks": checks,
        "failed_checks": failed,
        "reason": "VETO: required identity, freshness, route, quote-asset or token-risk evidence is missing or failed." if failed else "PASS: all configured hard checks passed.",
        "exact_observations_to_resolve_veto": resolution if failed else [],
        "researcher_can_override": False,
        "raw_evidence_refs": {
            "source": observation.get("source"),
            "source_url": observation.get("source_url"),
            "observed_at_utc": observation.get("observed_at_utc"),
            "ticker_display_only": observation.get("ticker_display_only"),
        },
    }
