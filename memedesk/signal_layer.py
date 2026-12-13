from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import math
import os
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterator

from .challenger import challenge_raw_evidence
from .config import Settings, USDC_SOLANA_MINT
from .dexscreener import DexScreenerClient, MarketDataError, utc_now
from .fees import estimate_priority_fee
from .jupiter import JupiterQuoteError, fetch_quote
from .journal import EventJournal, JournalError, canonical_json
from .onchain import SolanaReadOnlyClient
from .plans import PlanStore
from .risk_manager import calculate_risk

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_DECIMALS = 6
LAMPORTS_PER_SOL = 1_000_000_000
_DISCOVERY_SOURCES = (
    ("latest_profiles", "latest_token_profiles"),
    ("recent_profile_updates", "recent_token_profiles"),
    ("latest_boosts", "latest_token_boosts"),
    ("top_boosts", "top_token_boosts"),
)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 and str(result) == str(value) else None


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _millis_utc(value: Any) -> str | None:
    numeric = _finite_number(value)
    if numeric is None or numeric <= 0:
        return None
    try:
        return datetime.fromtimestamp(numeric / 1000.0, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _nested_number(root: Any, *keys: str) -> float | None:
    value = root
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return _finite_number(value)


def _module(score: float | None, coverage: float, evidence: dict[str, Any], *, unknown_reason: str | None = None) -> dict[str, Any]:
    if score is not None:
        score = max(0.0, min(20.0, float(score)))
    coverage = max(0.0, min(1.0, float(coverage)))
    return {
        "score": round(score, 2) if score is not None else None,
        "status": "unknown" if score is None else ("known" if coverage >= 0.999 else "partial"),
        "evidence_coverage_pct": round(coverage * 100.0, 2),
        "evidence": evidence,
        "unknown_reason": unknown_reason if score is None else None,
    }


def _liquidity_depth_points(liquidity_usd: float | None, minimum_usd: float) -> float | None:
    if liquidity_usd is None or liquidity_usd < 0:
        return None
    if liquidity_usd < minimum_usd:
        return 0.0
    if liquidity_usd < 100_000:
        return 4.0
    if liquidity_usd < 250_000:
        return 8.0
    if liquidity_usd < 500_000:
        return 11.0
    return 14.0


def _score_heat(pair: dict[str, Any], discovery: dict[str, Any]) -> tuple[float | None, float, dict[str, Any]]:
    info = pair.get("info") if isinstance(pair.get("info"), dict) else {}
    profile = discovery.get("profile") if isinstance(discovery.get("profile"), dict) else {}
    profile_links = profile.get("links") if isinstance(profile.get("links"), list) else None
    socials = info.get("socials") if isinstance(info.get("socials"), list) else None
    websites = info.get("websites") if isinstance(info.get("websites"), list) else None
    links_known = profile_links is not None or socials is not None or websites is not None
    link_count = len(profile_links or []) + len(socials or []) + len(websites or [])
    social_points = min(8.0, float(link_count * 2)) if links_known else None

    boost_active = _nested_number(pair, "boosts", "active")
    is_boost_source = bool(discovery.get("boost_sources"))
    if boost_active is not None:
        boost_points = min(6.0, max(0.0, boost_active))
    elif is_boost_source:
        # The source reports a promotion signal, not organic demand or unique reach.
        boost_points = 6.0
    else:
        boost_points = None
    known_points = [point for point in (social_points, boost_points) if point is not None]
    score = sum(known_points) if known_points else None
    known_share = (0.4 if social_points is not None else 0.0) + (0.3 if boost_points is not None else 0.0)
    evidence = {
        "profile_link_count": link_count if links_known else None,
        "active_boosts": boost_active,
        "boost_discovery_sources": list(discovery.get("boost_sources") or []),
        "profile_links_score_points": social_points,
        "promotion_score_points": boost_points,
        "x_engagement": "unknown; no reliable free engagement source used",
        "organic_attention": "unknown; boosts are promotional signals, not organic demand",
    }
    return score, known_share, evidence


def score_candidate(
    pair: dict[str, Any],
    *,
    mint: str,
    discovery: dict[str, Any] | None = None,
    onchain: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Score only observed components; unobserved subcomponents retain their zero-point allocation."""
    settings = settings or Settings()
    settings.validate()
    discovery = discovery or {}
    onchain = onchain or {}

    liquidity = _nested_number(pair, "liquidity", "usd")
    depth_points = _liquidity_depth_points(liquidity, settings.min_quote_depth_usd)
    lp_state = onchain.get("lp_lock_status")
    lp_points: float | None = None
    if lp_state in {"locked", "burned"}:
        lp_points = 6.0
    elif lp_state == "unlocked":
        lp_points = 0.0
    liquidity_score = (depth_points or 0.0) + (lp_points or 0.0) if depth_points is not None or lp_points is not None else None
    liquidity_coverage = (0.7 if depth_points is not None else 0.0) + (0.3 if lp_points is not None else 0.0)
    liquidity_module = _module(
        liquidity_score,
        liquidity_coverage,
        {
            "pool_total_liquidity_usd": liquidity,
            "depth_points_out_of_14": depth_points,
            "lp_lock_or_burn_status": lp_state,
            "lp_status_points_out_of_6": lp_points,
            "depth_is_not_executable_route_depth": True,
        },
        unknown_reason="No verified pool-depth or LP status evidence.",
    )

    holder_distribution = onchain.get("holder_distribution")
    concentration = _finite_number(holder_distribution.get("top10_concentration_pct")) if isinstance(holder_distribution, dict) else None
    growth_pct = _finite_number(holder_distribution.get("holder_count_growth_pct")) if isinstance(holder_distribution, dict) else None
    distribution_verified = (
        isinstance(holder_distribution, dict)
        and holder_distribution.get("pool_and_escrow_exclusions_verified") is True
        and concentration is not None
        and 0 <= concentration <= 100
    )
    top_account_concentration = _finite_number(onchain.get("top_10_token_account_concentration_pct"))
    if distribution_verified:
        holder_points = 12.0 if concentration <= 10 else 8.0 if concentration <= 20 else 4.0 if concentration <= 35 else 0.0
        growth_points = min(8.0, max(0.0, 4.0 + growth_pct / 10.0)) if growth_pct is not None else None
        holder_score = holder_points + (growth_points or 0.0)
        holder_coverage = 0.6 + (0.4 if growth_points is not None else 0.0)
        holder_evidence = {
            "verified_top10_holder_concentration_pct": concentration,
            "holder_count_growth_pct": growth_pct,
            "growth_points_out_of_8": growth_points,
            "pool_and_escrow_exclusions_verified": True,
        }
        holder_unknown = None
    else:
        holder_score = None
        holder_coverage = 0.0
        holder_evidence = {
            "verified_top10_holder_concentration_pct": None,
            "top_10_token_account_concentration_lower_bound_pct": top_account_concentration,
            "holder_count_growth_pct": growth_pct,
            "wallet_aggregation": "unknown; token accounts are not proven unique holders",
            "pool_and_escrow_exclusions_verified": False,
        }
        holder_unknown = "Verified holder concentration with pool/escrow exclusions is absent; account-level lower bounds do not earn points."
    holders_module = _module(holder_score, holder_coverage, holder_evidence, unknown_reason=holder_unknown)

    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    volume_obj = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    window = "h1" if isinstance(txns.get("h1"), dict) or "h1" in volume_obj else "h6"
    buys = _nested_number(txns, window, "buys")
    sells = _nested_number(txns, window, "sells")
    volume_usd = _finite_number(volume_obj.get(window))
    transaction_score: float | None = None
    if buys is not None and sells is not None and buys >= 0 and sells >= 0:
        total_swaps = buys + sells
        activity_points = min(8.0, total_swaps / 30.0 * 8.0)
        buy_share = buys / total_swaps if total_swaps > 0 else 0.0
        balance_points = max(0.0, 7.0 * (1.0 - abs(buy_share - 0.5) / 0.5)) if total_swaps > 0 else 0.0
        volume_points = 0.0
        if volume_usd is not None and volume_usd > 0:
            volume_points = 8.0 if volume_usd >= 100_000 else 6.0 if volume_usd >= 50_000 else 4.0 if volume_usd >= 10_000 else 2.0 if volume_usd >= 1_000 else 1.0
        transaction_score = min(15.0, activity_points + balance_points + volume_points)
    transaction_coverage = 0.75 if transaction_score is not None else 0.0
    volume_module = _module(
        transaction_score,
        transaction_coverage,
        {
            "window": window,
            "reported_buys": buys,
            "reported_sells": sells,
            "reported_volume_usd": volume_usd,
            "observable_activity_points_out_of_8": round(activity_points, 2) if transaction_score is not None else None,
            "buy_sell_balance_points_out_of_7": round(balance_points, 2) if transaction_score is not None else None,
            "volume_points_out_of_8": volume_points if transaction_score is not None else None,
            "independent_buyer_count": None,
            "wallet_to_wallet_wash_estimate": "unknown; aggregate swap counts do not identify distinct wallets",
        },
        unknown_reason="DexScreener transaction counts/volume are absent.",
    )

    heat_score, heat_coverage, heat_evidence = _score_heat(pair, discovery)
    heat_module = _module(heat_score, heat_coverage, heat_evidence, unknown_reason="No DexScreener profile/social/boost field was available.")

    developer_module = _module(
        None,
        0.0,
        {
            "deployer_identity": None,
            "prior_dump_or_rug_history": None,
            "evidence_source": "unknown; no reliable deployer-history feed was available",
            "mint_authority_is_not_deployer_history": onchain.get("mint_authority") is not None,
        },
        unknown_reason="Public sources used here do not establish deployer identity and cross-token history.",
    )
    modules = {
        "developer": developer_module,
        "liquidity": liquidity_module,
        "holders": holders_module,
        "volume": volume_module,
        "heat": heat_module,
    }
    score = 0.0
    known_weight = 0.0
    for name, module in modules.items():
        weight = float(settings.signal_weights[name])
        module_score = module["score"]
        coverage = float(module["evidence_coverage_pct"]) / 100.0
        if module_score is not None:
            # Module points already use a fixed 0..20 allocation; missing subcomponents
            # have no points, so applying coverage again would double-penalize them.
            score += weight * (float(module_score) / 20.0)
            known_weight += weight * coverage
    score = round(max(0.0, min(100.0, score)), 2)
    coverage_pct = round(known_weight, 2)
    return {
        "score_schema_version": 1,
        "mint": mint,
        "total_score": score,
        "threshold": float(settings.signal_score_threshold),
        "threshold_met": score >= settings.signal_score_threshold,
        "known_weight_pct": coverage_pct,
        "weights_pct": dict(settings.signal_weights),
        "modules": modules,
        "score_basis": "fixed 100-point denominator; earned module points × configured weight; unknown subcomponents earn no points, coverage is diagnostic only, and scores are never re-normalized",
        "score_is_conservative_lower_bound": True,
        "execution_enabled": False,
    }


def screen_pool(pair: dict[str, Any], *, mint: str, settings: Settings | None = None, now_utc: str | None = None) -> dict[str, Any]:
    settings = settings or Settings()
    settings.validate()
    current = _parse_utc(now_utc or utc_now())
    reasons: list[str] = []
    base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
    quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
    if str(pair.get("chainId") or "").lower() != "solana":
        reasons.append("not_solana")
    if base.get("address") != mint:
        reasons.append("mint_not_base_token")
    pair_address = pair.get("pairAddress")
    if not isinstance(pair_address, str) or not pair_address:
        reasons.append("pool_address_unknown")
    created_at = _millis_utc(pair.get("pairCreatedAt"))
    age_seconds = None
    if created_at is None:
        reasons.append("pool_age_unknown")
    else:
        age_seconds = (current - _parse_utc(created_at)).total_seconds()
        if age_seconds < 0:
            reasons.append("pool_created_in_future")
        elif age_seconds < settings.min_pool_age_seconds:
            reasons.append("pool_younger_than_minimum")
    liquidity = _nested_number(pair, "liquidity", "usd")
    if liquidity is None or liquidity < 0:
        reasons.append("liquidity_unknown")
    elif liquidity < settings.min_quote_depth_usd:
        reasons.append("liquidity_below_minimum")
    return {
        "passed": not reasons,
        "reasons": reasons,
        "mint": mint,
        "pool_address": pair_address,
        "pool_created_at_utc": created_at,
        "pool_age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
        "pool_liquidity_usd": liquidity,
        "quote_mint": quote.get("address"),
        "ticker_display_only": base.get("symbol"),
    }


def build_observation(
    pair: dict[str, Any],
    *,
    mint: str,
    source_url: str,
    observed_at_utc: str,
    onchain: dict[str, Any] | None = None,
) -> dict[str, Any]:
    onchain = onchain or {}
    base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
    quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
    info = pair.get("info") if isinstance(pair.get("info"), dict) else {}
    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    volume = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    price_change = pair.get("priceChange") if isinstance(pair.get("priceChange"), dict) else {}
    created_at = _millis_utc(pair.get("pairCreatedAt"))
    age_seconds = (_parse_utc(observed_at_utc) - _parse_utc(created_at)).total_seconds() if created_at else None

    def authority_value(key: str) -> str | None:
        value = onchain.get(key)
        if onchain.get("mint_account_state") == "available" and key in onchain:
            return str(value) if value else "none_verified"
        return None

    social_links = info.get("socials") if isinstance(info.get("socials"), list) else None
    websites = info.get("websites") if isinstance(info.get("websites"), list) else None
    return {
        "chain_id": "solana",
        "mint": mint,
        "pool_address": pair.get("pairAddress"),
        "ticker_display_only": base.get("symbol"),
        "token_name_display_only": base.get("name"),
        "venue": pair.get("dexId"),
        "source": "DexScreener public discovery API",
        "source_url": source_url,
        "observed_at_utc": observed_at_utc,
        "provider_updated_at_utc": None,
        "timestamp_kind": "collector_retrieval_time; DexScreener pair response does not expose a per-pair source update timestamp",
        "pair_created_at_utc": created_at,
        "pool_age_seconds_at_observation": round(age_seconds, 3) if age_seconds is not None else None,
        "pool_liquidity_usd": _nested_number(pair, "liquidity", "usd"),
        "quote_mint": quote.get("address"),
        "quote_symbol_display_only": quote.get("symbol"),
        "price_usd": pair.get("priceUsd"),
        "volume_usd": {key: _finite_number(value) for key, value in volume.items()},
        "swaps": {
            f"{window}_{side}": _nested_number(txns, window, side)
            for window in ("m5", "h1", "h6", "h24")
            for side in ("buys", "sells")
        },
        "price_change_pct": {key: _finite_number(value) for key, value in price_change.items()},
        "token_program": onchain.get("token_program"),
        "mint_authority": authority_value("mint_authority"),
        "freeze_authority": authority_value("freeze_authority"),
        "token_extensions": onchain.get("token_extensions"),
        "holder_distribution": onchain.get("holder_distribution"),
        "holder_count_growth": onchain.get("holder_count_growth"),
        "holder_account_snapshot": onchain.get("holder_account_snapshot"),
        "top_10_token_account_concentration_lower_bound_pct": onchain.get("top_10_token_account_concentration_pct"),
        "developer_history": None,
        "lp_lock_status": onchain.get("lp_lock_status"),
        "social_links": social_links,
        "websites": websites,
        "active_boosts": _nested_number(pair, "boosts", "active"),
        "executable_depth_verified": False,
        "entry_quote": None,
        "exit_quote": None,
        "execution_enabled": False,
    }


def _quote_to_challenger(envelope: dict[str, Any], *, side: str, mint: str, quote_mint: str = USDC_SOLANA_MINT) -> dict[str, Any]:
    if not isinstance(envelope, dict) or envelope.get("provider") != "Jupiter":
        raise JupiterQuoteError("not a Jupiter quote-only envelope")
    if envelope.get("transaction_requested") is not False or envelope.get("execution_enabled") is not False:
        raise JupiterQuoteError("quote is not marked quote-only")
    response = envelope.get("response") if isinstance(envelope.get("response"), dict) else {}
    request = envelope.get("request") if isinstance(envelope.get("request"), dict) else {}
    if response.get("transaction") not in (None, "") or response.get("taker") not in (None, "") or request.get("taker") not in (None, ""):
        raise JupiterQuoteError("quote contains transaction/taker data")
    in_raw = _positive_int(response.get("inAmount"))
    out_raw = _positive_int(response.get("outAmount"))
    minimum_raw = _positive_int(response.get("otherAmountThreshold"))
    if in_raw is None or out_raw is None or minimum_raw is None or minimum_raw > out_raw:
        raise JupiterQuoteError("quote amounts or minimum output are absent/invalid")
    if str(request.get("amount")) != str(in_raw):
        raise JupiterQuoteError("quote input amount does not match its request")
    expected_input = quote_mint if side == "buy" else mint
    expected_output = mint if side == "buy" else quote_mint
    if response.get("inputMint") != expected_input or response.get("outputMint") != expected_output:
        raise JupiterQuoteError("quote direction does not match the requested side")
    if request.get("inputMint") != expected_input or request.get("outputMint") != expected_output:
        raise JupiterQuoteError("quote request direction does not match the requested side")

    router = response.get("router")
    route_plan = response.get("routePlan") or response.get("routePlanSummary") or response.get("marketInfos")
    route_source = router or route_plan
    if isinstance(route_source, str) and route_source:
        route_id = route_source
    elif route_source:
        route_id = hashlib.sha256(canonical_json(route_source).encode("utf-8")).hexdigest()[:24]
    else:
        route_id = None
    impact = _finite_number(response.get("priceImpactPct"))
    impact_bps = impact * 10_000.0 if impact is not None and impact >= 0 else None
    if side == "buy":
        input_amount: float | int = in_raw / (10 ** USDC_DECIMALS)
        output_amount: float | int = out_raw
        minimum_output: float | int = minimum_raw
    else:
        input_amount = in_raw
        output_amount = out_raw / (10 ** USDC_DECIMALS)
        minimum_output = minimum_raw / (10 ** USDC_DECIMALS)
    return {
        "source": "Jupiter quote-only",
        "quote_time_utc": envelope.get("retrieved_at_utc"),
        "side": side,
        "input_mint": expected_input,
        "output_mint": expected_output,
        "input_amount": input_amount,
        "output_amount": output_amount,
        "minimum_output_amount": minimum_output,
        "price_impact_bps": impact_bps,
        "route_id": route_id,
        "route_available": bool(route_id),
        "transaction_requested": False,
        "execution_enabled": False,
    }


def _quote_output_usdc(envelope: dict[str, Any], *, input_mint: str, output_mint: str, amount: int) -> tuple[int, str]:
    if not isinstance(envelope, dict) or envelope.get("provider") != "Jupiter":
        raise JupiterQuoteError("not a Jupiter quote-only envelope")
    response = envelope.get("response") if isinstance(envelope.get("response"), dict) else {}
    request = envelope.get("request") if isinstance(envelope.get("request"), dict) else {}
    if envelope.get("transaction_requested") is not False or envelope.get("execution_enabled") is not False:
        raise JupiterQuoteError("quote is not marked quote-only")
    if response.get("transaction") not in (None, "") or response.get("taker") not in (None, ""):
        raise JupiterQuoteError("quote contains transaction/taker data")
    if response.get("inputMint") != input_mint or response.get("outputMint") != output_mint:
        raise JupiterQuoteError("quote mint direction is invalid")
    if request.get("inputMint") != input_mint or request.get("outputMint") != output_mint or str(request.get("amount")) != str(amount):
        raise JupiterQuoteError("quote request does not match the requested amount/direction")
    in_raw = _positive_int(response.get("inAmount"))
    out_raw = _positive_int(response.get("outAmount"))
    retrieved = envelope.get("retrieved_at_utc")
    if in_raw != amount or out_raw is None or not isinstance(retrieved, str):
        raise JupiterQuoteError("quote response is incomplete")
    return out_raw, retrieved


def _quote_age_seconds(envelope: dict[str, Any], now_utc: str) -> float | None:
    try:
        return max(0.0, (_parse_utc(now_utc) - _parse_utc(str(envelope.get("retrieved_at_utc")))).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _quote_slippage_bps(facts: dict[str, Any]) -> float | None:
    out_amount = _finite_number(facts.get("output_amount"))
    minimum = _finite_number(facts.get("minimum_output_amount"))
    if out_amount is None or minimum is None or out_amount <= 0 or minimum < 0 or minimum > out_amount:
        return None
    return round((1.0 - minimum / out_amount) * 10_000.0, 8)


def _fee_price_usdc_per_sol(envelope: dict[str, Any]) -> float:
    out_raw, _ = _quote_output_usdc(envelope, input_mint=SOL_MINT, output_mint=USDC_SOLANA_MINT, amount=LAMPORTS_PER_SOL)
    return out_raw / (10 ** USDC_DECIMALS)


def _fresh_fee_price_usdc_per_sol(envelope: dict[str, Any], *, now_utc: str, settings: Settings) -> float:
    age = _quote_age_seconds(envelope, now_utc)
    if age is None or age > settings.max_quote_age_seconds:
        raise JupiterQuoteError("SOL-to-USDC fee quote is stale or its timestamp is unknown")
    return _fee_price_usdc_per_sol(envelope)


def _fee_usdc(lamports_per_signature: int, sol_price_usdc: float, settings: Settings) -> float:
    lamports = settings.paper_signature_fee_lamports_per_signature + lamports_per_signature
    return lamports * sol_price_usdc / LAMPORTS_PER_SOL


def _priority_fee_lamports(estimate: dict[str, Any], settings: Settings) -> int:
    value = estimate.get("lamports_per_signature", settings.paper_priority_fee_fallback_lamports_per_signature)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise JupiterQuoteError("priority-fee estimate is not a non-negative integer")
    return value


def _is_fixture_event(event: dict[str, Any]) -> bool:
    payload = event.get("payload") or {}
    return (
        payload.get("data_classification") == "SYNTHETIC_FIXTURE_ONLY"
        or str(payload.get("source_url") or "").startswith("fixture://")
        or "SYNTHETIC_FIXTURE_ONLY" in str(payload.get("source") or "")
        or "SYNTHETIC_FIXTURE_ONLY" in str(payload.get("label") or "")
    )


def _active_positions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    positions: dict[str, dict[str, Any]] = {}
    for event in events:
        if _is_fixture_event(event):
            continue
        payload = event.get("payload") or {}
        position_id = payload.get("position_id")
        if not isinstance(position_id, str):
            continue
        if event.get("event_type") == "paper_position_opened":
            positions[position_id] = {**payload, "latest_mark": None}
        elif event.get("event_type") == "paper_position_mark" and position_id in positions:
            positions[position_id] = {**positions[position_id], "latest_mark": payload}
        elif event.get("event_type") == "paper_position_closed":
            positions.pop(position_id, None)
    return list(positions.values())


def evaluate_position_mark(
    position: dict[str, Any],
    *,
    current_exit_value_usdc: float,
    expected_exit_fee_usdc: float,
    stop_loss_pct: float = -14.0,
    take_profit_pct: float = 20.0,
) -> dict[str, Any]:
    entry = _finite_number(position.get("entry_debit_usdc"))
    open_fee = _finite_number(position.get("entry_fee_usdc"))
    current = _finite_number(current_exit_value_usdc)
    close_fee = _finite_number(expected_exit_fee_usdc)
    if entry is None or entry <= 0 or open_fee is None or current is None or close_fee is None or close_fee < 0:
        return {"status": "unknown", "floating_pnl_usdc": None, "return_pct": None, "exit_reason": None}
    gross = current - entry
    total_estimated_fee = open_fee + close_fee
    net = gross - total_estimated_fee
    return_pct = net / entry * 100.0
    reason = "STOP_LOSS" if return_pct <= stop_loss_pct else "TAKE_PROFIT" if return_pct >= take_profit_pct else None
    return {
        "status": "triggered" if reason else "open",
        "current_exit_value_usdc": round(current, 8),
        "gross_pnl_usdc": round(gross, 8),
        "entry_fee_usdc": round(open_fee, 8),
        "expected_exit_fee_usdc": round(close_fee, 8),
        "floating_pnl_usdc": round(net, 8),
        "return_pct": round(return_pct, 6),
        "exit_reason": reason,
        "stop_loss_pct": stop_loss_pct,
        "take_profit_pct": take_profit_pct,
        "execution_enabled": False,
    }


def dashboard_signal_payload(events: list[dict[str, Any]], *, settings: Settings | None = None, limit: int = 10) -> dict[str, Any]:
    settings = settings or Settings()
    settings.validate()
    last_scan = next((event for event in reversed(events) if event.get("event_type") == "signal_scan"), None)
    latest_candidates: list[dict[str, Any]] = []
    for event in reversed(events):
        if event.get("event_type") != "signal_score" or _is_fixture_event(event):
            continue
        latest_candidates.append(event.get("payload") or {})
        if len(latest_candidates) >= limit:
            break
    positions = _active_positions(events)
    valued = [
        _finite_number(((position.get("latest_mark") or {}).get("floating_pnl_usdc")))
        for position in positions
    ]
    total_float = None if any(value is None for value in valued) else round(sum(float(value) for value in valued), 8)
    return {
        "latest_scan": (last_scan or {}).get("payload"),
        "recent_candidates": latest_candidates,
        "open_positions": positions,
        "open_position_count": len(positions),
        "floating_pnl_usdc": total_float,
        "unvalued_open_positions": sum(value is None for value in valued),
        "stop_loss_pct": settings.signal_stop_loss_pct,
        "take_profit_pct": settings.signal_take_profit_pct,
        "read_only": True,
        "execution_enabled": False,
    }


class SignalScanner:
    """One bounded DexScreener scan round; journal-backed and quote-only for simulation."""

    def __init__(
        self,
        journal: EventJournal,
        settings: Settings | None = None,
        *,
        dex_client: DexScreenerClient | None = None,
        rpc_client: SolanaReadOnlyClient | None = None,
        quote_fetcher: Callable[..., dict[str, Any]] = fetch_quote,
        priority_fee_estimator: Callable[..., dict[str, Any]] = estimate_priority_fee,
    ):
        self.journal = journal
        self.settings = settings or Settings()
        self.settings.validate()
        self.dex = dex_client or DexScreenerClient()
        self.rpc = rpc_client or SolanaReadOnlyClient()
        self.quote_fetcher = quote_fetcher
        self.priority_fee_estimator = priority_fee_estimator
        self.lock_path = journal.path.with_name(journal.path.name + ".signal.lock")

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _discover(self) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]], dict[str, str]]:
        lists: dict[str, list[dict[str, Any]]] = {}
        source_status: dict[str, dict[str, Any]] = {}
        source_errors: dict[str, str] = {}
        for source_name, method_name in _DISCOVERY_SOURCES:
            method = getattr(self.dex, method_name)
            try:
                result = method()
                items = [item for item in result.pairs if str(item.get("chainId") or "").lower() == "solana"]
                lists[source_name] = items
                source_status[source_name] = {
                    "status": "ok",
                    "http_status": result.http_status,
                    "solana_items": len(items),
                    "source_url": result.source_url,
                    "response_ms": result.response_ms,
                }
            except (MarketDataError, OSError, ValueError) as exc:
                lists[source_name] = []
                source_status[source_name] = {"status": "error", "error_type": type(exc).__name__}
                source_errors[source_name] = type(exc).__name__
        return lists, source_status, source_errors

    @staticmethod
    def _discovery_rows(lists: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        for source_name, items in lists.items():
            for item in items:
                mint = item.get("tokenAddress")
                if not isinstance(mint, str) or not mint.strip():
                    continue
                row = rows.setdefault(mint, {"mint": mint, "sources": [], "profile": None, "boost_sources": []})
                if source_name not in row["sources"]:
                    row["sources"].append(source_name)
                if source_name in {"latest_profiles", "recent_profile_updates"}:
                    row["profile"] = item
                if source_name in {"latest_boosts", "top_boosts"}:
                    row["boost_sources"].append(source_name)
        ordered: list[dict[str, Any]] = []
        source_order = [name for name, _ in _DISCOVERY_SOURCES]
        positions = {name: 0 for name in source_order}
        while True:
            added = False
            for source_name in source_order:
                items = lists.get(source_name, [])
                while positions[source_name] < len(items):
                    item = items[positions[source_name]]
                    positions[source_name] += 1
                    mint = item.get("tokenAddress")
                    row = rows.get(mint) if isinstance(mint, str) else None
                    if row is None or row in ordered:
                        continue
                    ordered.append(row)
                    added = True
                    break
            if not added:
                break
        return ordered

    @staticmethod
    def _active_plan_count(events: list[dict[str, Any]]) -> int:
        state_by_plan: dict[str, str] = {}
        for event in events:
            if event.get("event_type") != "plan_state_transition":
                continue
            payload = event.get("payload") or {}
            plan_id = payload.get("plan_id")
            state = payload.get("to_state")
            if isinstance(plan_id, str) and isinstance(state, str):
                state_by_plan[plan_id] = state
        active = {"SIZED", "AWAITING_OPERATOR_APPROVAL", "SUBMITTING", "UNRESOLVED"}
        return sum(state in active for state in state_by_plan.values())

    def _daily_net_loss(self, events: list[dict[str, Any]], now_utc: str) -> tuple[float, float, float]:
        now = _parse_utc(now_utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        net_total = 0.0
        fees_total = 0.0
        for event in events:
            if event.get("event_type") != "paper_result":
                continue
            if _is_fixture_event(event):
                continue
            payload = event.get("payload") or {}
            try:
                recorded = _parse_utc(str(event.get("timestamp_utc")))
            except (TypeError, ValueError):
                continue
            if recorded < day_start:
                continue
            net = _finite_number(payload.get("net_pnl_usdc"))
            if net is None:
                before = _finite_number(payload.get("realized_pnl_before_fees_usdc"))
                fees = _finite_number(payload.get("fee_debit_usdc"))
                if before is None or fees is None:
                    continue
                net = before - fees
            fees = _finite_number(payload.get("fee_debit_usdc")) or 0.0
            net_total += net
            fees_total += fees
        return max(0.0, -net_total), fees_total, net_total

    def _mark_open_positions(self, positions: list[dict[str, Any]], *, now_utc: str) -> int:
        closed = 0
        for position in positions:
            position_id = str(position.get("position_id") or "")
            mint = str(position.get("mint") or "")
            amount = _positive_int(position.get("token_amount_raw"))
            if not position_id or not mint or amount is None:
                continue
            try:
                exit_quote = self.quote_fetcher(mint, USDC_SOLANA_MINT, amount)
                exit_facts = _quote_to_challenger(exit_quote, side="sell", mint=mint)
                output_raw, _ = _quote_output_usdc(exit_quote, input_mint=mint, output_mint=USDC_SOLANA_MINT, amount=amount)
                sol_quote = self.quote_fetcher(SOL_MINT, USDC_SOLANA_MINT, LAMPORTS_PER_SOL)
                sol_price = _fresh_fee_price_usdc_per_sol(sol_quote, now_utc=now_utc, settings=self.settings)
                priority = self.priority_fee_estimator(self.settings)
                priority_lamports = _priority_fee_lamports(priority, self.settings)
                exit_fee = _fee_usdc(priority_lamports, sol_price, self.settings)
                mark = evaluate_position_mark(
                    position,
                    current_exit_value_usdc=output_raw / (10 ** USDC_DECIMALS),
                    expected_exit_fee_usdc=exit_fee,
                    stop_loss_pct=self.settings.signal_stop_loss_pct,
                    take_profit_pct=self.settings.signal_take_profit_pct,
                )
                age = _quote_age_seconds(exit_quote, now_utc)
                if age is None or age > self.settings.max_quote_age_seconds:
                    raise JupiterQuoteError("exit quote is stale or timestamp is unknown")
                mark.update({
                    "position_id": position_id,
                    "mark_at_utc": now_utc,
                    "quote_time_utc": exit_quote.get("retrieved_at_utc"),
                    "quote_input_amount_raw": amount,
                    "quote_output_amount_raw": output_raw,
                    "quote_price_impact_bps": exit_facts.get("price_impact_bps"),
                    "priority_fee_estimate": priority,
                    "fee_conversion_sol_price_usdc": sol_price,
                    "data_classification": "PAPER_POSITION_QUOTE_SIMULATION",
                })
                self.journal.append("paper_position_mark", mark, role="RISK MANAGER")
                if mark.get("exit_reason"):
                    close_fee = exit_fee
                    entry_fee = float(position.get("entry_fee_usdc") or 0.0)
                    entry_debit = float(position.get("entry_debit_usdc") or 0.0)
                    exit_value = output_raw / (10 ** USDC_DECIMALS)
                    gross = exit_value - entry_debit
                    total_fees = entry_fee + close_fee
                    net = gross - total_fees
                    close_payload = {
                        "position_id": position_id,
                        "signal_id": position.get("signal_id"),
                        "mint": mint,
                        "pool_address": position.get("pool_address"),
                        "closed_at_utc": now_utc,
                        "exit_reason": mark["exit_reason"],
                        "exit_quote_time_utc": exit_quote.get("retrieved_at_utc"),
                        "exit_quote_output_usdc": round(exit_value, 8),
                        "gross_pnl_usdc": round(gross, 8),
                        "entry_fee_usdc": round(entry_fee, 8),
                        "exit_fee_usdc": round(close_fee, 8),
                        "fee_debit_usdc": round(total_fees, 8),
                        "net_pnl_usdc": round(net, 8),
                        "return_pct": round(net / entry_debit * 100.0, 6) if entry_debit > 0 else None,
                        "priority_fee_estimate": priority,
                        "fee_conversion_sol_price_usdc": sol_price,
                        "quote_output_used_verbatim": True,
                        "transaction_requested": False,
                        "execution_enabled": False,
                        "real_signature_present": False,
                        "real_fill_recorded": False,
                        "data_classification": "PAPER_POSITION_QUOTE_SIMULATION",
                    }
                    self.journal.append("paper_position_closed", close_payload, role="ORDER OPERATOR")
                    self.journal.append("paper_result", {
                        "position_id": position_id,
                        "realized_pnl_before_fees_usdc": round(gross, 8),
                        "fee_debit_usdc": round(total_fees, 8),
                        "net_pnl_usdc": round(net, 8),
                        "data_classification": "PAPER_POSITION_QUOTE_SIMULATION",
                        "execution_enabled": False,
                        "real_fill_recorded": False,
                    }, role="RECORDER")
                    closed += 1
            except (JupiterQuoteError, OSError, ValueError, TypeError, KeyError) as exc:
                self.journal.append("paper_position_mark", {
                    "position_id": position_id,
                    "mark_at_utc": now_utc,
                    "status": "unknown",
                    "floating_pnl_usdc": None,
                    "return_pct": None,
                    "exit_reason": None,
                    "reason": f"quote_or_fee_data_unavailable:{type(exc).__name__}",
                    "execution_enabled": False,
                    "data_classification": "PAPER_POSITION_QUOTE_SIMULATION",
                }, role="RISK MANAGER")
        return closed

    def _attempt_open(
        self,
        candidate: dict[str, Any],
        observation: dict[str, Any],
        *,
        active_positions: list[dict[str, Any]],
        current_events: list[dict[str, Any]],
        allow_new_positions: bool,
        now_utc: str,
    ) -> dict[str, Any]:
        score = candidate["score"]
        mint = candidate["mint"]
        pool = candidate["pool_address"]
        signal_id = candidate["signal_id"]
        output: dict[str, Any] = {
            "challenger_decision": "not_run_below_score_threshold",
            "challenger_failed_checks": [],
            "risk_decision": "not_run",
            "position_opened": False,
            "position_id": None,
        }
        if score < self.settings.signal_score_threshold:
            return output
        if not allow_new_positions:
            output["risk_decision"] = "BLOCKED"
            output["risk_blockers"] = ["desk is paused or journal halt latch exists; no new paper position"]
            return output
        if active_positions:
            output["risk_decision"] = "BLOCKED"
            output["risk_blockers"] = ["maximum one open paper position is already occupied"]
            return output

        plan_status = PlanStore(self.journal, self.settings).status(now_utc=now_utc)
        active_plan_count = self._active_plan_count(current_events)
        if active_plan_count:
            output["risk_decision"] = "BLOCKED"
            output["risk_blockers"] = ["an existing Stage 3 plan still reserves the single desk slot"]
            return output

        entry_env: dict[str, Any] | None = None
        exit_env: dict[str, Any] | None = None
        entry_facts: dict[str, Any] | None = None
        exit_facts: dict[str, Any] | None = None
        try:
            daily_loss, daily_fees, daily_net = self._daily_net_loss(current_events, now_utc)
            closed_pnl = sum(
                _finite_number((event.get("payload") or {}).get("net_pnl_usdc")) or 0.0
                for event in current_events if event.get("event_type") == "paper_result"
                and not _is_fixture_event(event)
            )
            current_balance = max(0.0, self.settings.paper_starting_balance_usdc + closed_pnl)
            status_reserved = _finite_number(plan_status.get("open_reservation_usdc")) or 0.0
            committed = status_reserved
            same_token_exposure = 0.0
            for position in active_positions:
                debit = _finite_number(position.get("entry_debit_usdc")) or 0.0
                committed += debit
                if position.get("mint") == mint:
                    same_token_exposure += debit
            pre_cap = min(
                max(0.0, self.settings.max_order_debit_usdc - committed),
                max(0.0, self.settings.max_token_exposure_usdc - same_token_exposure),
                max(0.0, self.settings.daily_loss_limit_usdc - daily_loss),
                max(0.0, current_balance - self.settings.paper_fee_reserve_usdc - self.settings.paper_network_reserve_usdc),
            )
            target_usdc = min(self.settings.max_order_debit_usdc, pre_cap)
            if target_usdc <= 0:
                output["risk_decision"] = "BLOCKED"
                output["risk_blockers"] = ["existing paper balance, loss, order or exposure limits leave no sizing headroom"]
                return output
            amount_raw = int(round(target_usdc * (10 ** USDC_DECIMALS)))
            entry_env = self.quote_fetcher(USDC_SOLANA_MINT, mint, amount_raw)
            entry_facts = _quote_to_challenger(entry_env, side="buy", mint=mint)
            token_amount = _positive_int((entry_env.get("response") or {}).get("outAmount"))
            if token_amount is None:
                raise JupiterQuoteError("entry quote has no positive token outAmount")
            exit_env = self.quote_fetcher(mint, USDC_SOLANA_MINT, token_amount)
            exit_facts = _quote_to_challenger(exit_env, side="sell", mint=mint)
            observation["entry_quote"] = entry_facts
            observation["exit_quote"] = exit_facts
            checked_at = utc_now()
            challenge = challenge_raw_evidence(
                {"signal_id": signal_id, "chain_id": "solana", "mint": mint, "pool_address": pool, "observed_at_utc": observation.get("observed_at_utc")},
                observation,
                settings=self.settings,
                now_utc=checked_at,
            )
            challenge_event = self.journal.append("challenge_decision", {
                **challenge,
                "candidate_score": score,
                "candidate_event_id": candidate.get("event_id"),
                "execution_enabled": False,
            }, role="CHALLENGER")
            output.update({
                "challenger_decision": challenge["decision"],
                "challenger_failed_checks": challenge["failed_checks"],
                "challenger_event_id": challenge_event.get("event_id"),
            })
            quote_age_values = [
                age for age in (_quote_age_seconds(entry_env, checked_at), _quote_age_seconds(exit_env, checked_at))
                if age is not None
            ]
            impact_values = [
                value for value in (_finite_number(entry_facts.get("price_impact_bps")), _finite_number(exit_facts.get("price_impact_bps")))
                if value is not None
            ]
            slippage_values = [value for value in (_quote_slippage_bps(entry_facts), _quote_slippage_bps(exit_facts)) if value is not None]
            risk = calculate_risk(
                challenge,
                signal_id=signal_id,
                settings=self.settings,
                requested_debit_usdc=target_usdc,
                paper_balance_usdc=current_balance,
                committed_order_reservations_usdc=status_reserved,
                current_token_exposure_usdc=same_token_exposure,
                daily_realized_loss_usdc=daily_loss,
                daily_fee_debits_usdc=daily_fees,
                open_plans_count=active_plan_count + len(active_positions),
                entry_quote_verified=challenge["decision"] == "PASS",
                exit_quote_verified=challenge["decision"] == "PASS",
                quote_age_seconds=max(quote_age_values) if quote_age_values else None,
                price_impact_bps=max(impact_values) if impact_values else None,
                slippage_bps=max(slippage_values) if slippage_values else None,
            )
            risk["mint"] = mint
            risk["daily_net_pnl_usdc"] = round(daily_net, 8)
            risk_event = self.journal.append("risk_decision", {
                **risk,
                "candidate_score": score,
                "execution_enabled": False,
            }, role="RISK MANAGER")
            output.update({"risk_decision": risk["decision"], "risk_blockers": risk["blockers"], "risk_event_id": risk_event.get("event_id")})
            if challenge["decision"] != "PASS" or risk["decision"] != "SIZED" or risk["paper_plan_size_usdc"] <= 0:
                return output

            sol_quote = self.quote_fetcher(SOL_MINT, USDC_SOLANA_MINT, LAMPORTS_PER_SOL)
            sol_price = _fresh_fee_price_usdc_per_sol(sol_quote, now_utc=utc_now(), settings=self.settings)
            priority = self.priority_fee_estimator(self.settings)
            priority_lamports = _priority_fee_lamports(priority, self.settings)
            entry_fee = _fee_usdc(priority_lamports, sol_price, self.settings)
            response = entry_env.get("response") if isinstance(entry_env.get("response"), dict) else {}
            entry_input = _positive_int(response.get("inAmount"))
            entry_token_amount = _positive_int(response.get("outAmount"))
            if entry_input is None or entry_token_amount is None:
                raise JupiterQuoteError("entry quote amounts became invalid before position journaling")
            if entry_input > int(round(risk["paper_plan_size_usdc"] * 10 ** USDC_DECIMALS)):
                raise JupiterQuoteError("entry quote debit exceeds the final Risk Manager size")
            position_id = "paper-position-" + hashlib.sha256(f"{signal_id}|{now_utc}".encode()).hexdigest()[:20]
            opened = self.journal.append("paper_position_opened", {
                "position_id": position_id,
                "signal_id": signal_id,
                "mint": mint,
                "pool_address": pool,
                "ticker_display_only": candidate.get("ticker_display_only"),
                "opened_at_utc": now_utc,
                "score": score,
                "score_modules": candidate.get("modules"),
                "entry_debit_usdc": round(entry_input / 10 ** USDC_DECIMALS, 8),
                "token_amount_raw": entry_token_amount,
                "entry_quote_time_utc": entry_env.get("retrieved_at_utc"),
                "entry_quote_output_used_verbatim": True,
                "entry_fee_usdc": round(entry_fee, 8),
                "priority_fee_estimate": priority,
                "fee_conversion_sol_price_usdc": sol_price,
                "risk_manager_decision": risk["decision"],
                "risk_manager_size_usdc": risk["paper_plan_size_usdc"],
                "stop_loss_pct": self.settings.signal_stop_loss_pct,
                "take_profit_pct": self.settings.signal_take_profit_pct,
                "exit_policy_basis": "fresh Jupiter quote-only net liquidation value; no 2% haircut",
                "data_classification": "PAPER_POSITION_QUOTE_SIMULATION",
                "transaction_requested": False,
                "execution_enabled": False,
                "real_signature_present": False,
                "real_fill_recorded": False,
            }, role="ORDER OPERATOR")
            output.update({"position_opened": True, "position_id": position_id, "position_event_id": opened.get("event_id"), "risk_decision": "SIZED"})
            return output
        except (JupiterQuoteError, MarketDataError, OSError, ValueError, TypeError, KeyError, JournalError) as exc:
            output["risk_decision"] = "BLOCKED"
            output["risk_blockers"] = [f"quote_or_evidence_unavailable:{type(exc).__name__}"]
            if entry_env is None or exit_env is None:
                # Record the hard veto using raw candidate evidence; the absent quote remains null.
                checked_at = utc_now()
                challenge = challenge_raw_evidence(
                    {"signal_id": signal_id, "chain_id": "solana", "mint": mint, "pool_address": pool, "observed_at_utc": observation.get("observed_at_utc")},
                    observation,
                    settings=self.settings,
                    now_utc=checked_at,
                )
                challenge_event = self.journal.append("challenge_decision", {
                    **challenge,
                    "candidate_score": score,
                    "candidate_event_id": candidate.get("event_id"),
                    "execution_enabled": False,
                }, role="CHALLENGER")
                output.update({"challenger_decision": challenge["decision"], "challenger_failed_checks": challenge["failed_checks"], "challenger_event_id": challenge_event.get("event_id")})
            output["gate_error"] = type(exc).__name__
            return output

    def scan_once(self, *, max_mints: int | None = None) -> dict[str, Any]:
        self.settings.validate()
        configured_limit = self.settings.signal_max_mints_per_scan
        if max_mints is not None and (not isinstance(max_mints, int) or isinstance(max_mints, bool) or max_mints <= 0):
            raise ValueError("max_mints must be a positive integer")
        limit = configured_limit if max_mints is None else min(max_mints, configured_limit)
        with self._exclusive():
            started = utc_now()
            initial_events = self.journal.read_events()
            plan_store = PlanStore(self.journal, self.settings)
            plan_status = plan_store.status(now_utc=started)
            paused = bool(plan_status.get("paused")) or plan_store.halt_path.exists()
            active = _active_positions(initial_events)
            existing_closed = self._mark_open_positions(active, now_utc=started) if active else 0
            current_events = self.journal.read_events()
            active = _active_positions(current_events)

            lists, source_status, source_errors = self._discover()
            discovery_rows = self._discovery_rows(lists)
            mints_selected = discovery_rows[:limit]
            discovery_truncated = max(0, len(discovery_rows) - len(mints_selected))
            filter_reasons: Counter[str] = Counter()
            pools_received = 0
            pools_scanned = 0
            pools_passed = 0
            candidates: list[dict[str, Any]] = []
            seen_pools: set[str] = set()
            onchain_cache: dict[str, dict[str, Any]] = {}
            rpc_errors: Counter[str] = Counter()

            for row in mints_selected:
                mint = row["mint"]
                try:
                    result = self.dex.token_pairs(mint)
                except (MarketDataError, OSError, ValueError) as exc:
                    filter_reasons["token_pair_lookup_error"] += 1
                    continue
                pools_received += len(result.pairs)
                for pair in result.pairs:
                    if str(pair.get("chainId") or "").lower() != "solana":
                        filter_reasons["not_solana"] += 1
                        continue
                    if (pair.get("baseToken") or {}).get("address") != mint:
                        filter_reasons["mint_not_base_token"] += 1
                        continue
                    pool_address = pair.get("pairAddress")
                    if not isinstance(pool_address, str) or not pool_address or pool_address in seen_pools:
                        filter_reasons["duplicate_or_missing_pool_address"] += 1
                        continue
                    seen_pools.add(pool_address)
                    pools_scanned += 1
                    checked = screen_pool(pair, mint=mint, settings=self.settings, now_utc=result.response_received_at_utc)
                    if not checked["passed"]:
                        filter_reasons.update(checked["reasons"])
                        continue
                    pools_passed += 1
                    if mint not in onchain_cache:
                        try:
                            onchain_cache[mint] = self.rpc.mint_facts(mint)
                        except (OSError, ValueError, RuntimeError) as exc:
                            onchain_cache[mint] = {"rpc_errors": [type(exc).__name__]}
                    facts = onchain_cache[mint]
                    for error in facts.get("rpc_errors", []) if isinstance(facts.get("rpc_errors"), list) else []:
                        rpc_errors[str(error)] += 1
                    observation = build_observation(
                        pair,
                        mint=mint,
                        source_url=result.source_url,
                        observed_at_utc=result.response_received_at_utc,
                        onchain=facts,
                    )
                    scored = score_candidate(pair, mint=mint, discovery=row, onchain=facts, settings=self.settings)
                    signal_id = "signal-" + hashlib.sha256(f"solana|{mint}|{pool_address}|{result.response_received_at_utc}".encode()).hexdigest()[:24]
                    candidate = {
                        "candidate_id": signal_id,
                        "signal_id": signal_id,
                        "mint": mint,
                        "pool_address": pool_address,
                        "ticker_display_only": observation.get("ticker_display_only"),
                        "pair_created_at_utc": checked.get("pool_created_at_utc"),
                        "pool_age_seconds": checked.get("pool_age_seconds"),
                        "pool_liquidity_usd": checked.get("pool_liquidity_usd"),
                        "quote_mint": checked.get("quote_mint"),
                        "discovery_sources": row.get("sources", []),
                        "observed_at_utc": observation.get("observed_at_utc"),
                        "source_url": result.source_url,
                        "score": scored["total_score"],
                        "threshold": scored["threshold"],
                        "threshold_met": scored["threshold_met"],
                        "known_weight_pct": scored["known_weight_pct"],
                        "weights_pct": scored["weights_pct"],
                        "modules": scored["modules"],
                        "score_basis": scored["score_basis"],
                        "score_is_conservative_lower_bound": True,
                        "challenger_decision": "not_run_below_score_threshold",
                        "challenger_failed_checks": [],
                        "risk_decision": "not_run",
                        "position_opened": False,
                        "position_id": None,
                        "execution_enabled": False,
                    }
                    if candidate["threshold_met"]:
                        # Share Stage 3's state lock and re-read its reservations immediately
                        # before the quote/gate sequence so concurrent plan changes cannot
                        # consume the same single paper-desk slot unnoticed.
                        with plan_store._exclusive():
                            locked_events = self.journal.read_events()
                            locked_status = plan_store.status(now_utc=utc_now())
                            locked_active = _active_positions(locked_events)
                            gate = self._attempt_open(
                                candidate,
                                observation,
                                active_positions=locked_active,
                                current_events=locked_events,
                                allow_new_positions=(not paused and not locked_status.get("paused") and not plan_store.halt_path.exists()),
                                now_utc=utc_now(),
                            )
                            candidate.update(gate)
                    candidates.append(candidate)
                    self.journal.append("signal_score", candidate, role="SPOTTER")
                    if candidate.get("position_opened"):
                        current_events = self.journal.read_events()
                        active = _active_positions(current_events)

            score_values = [float(candidate["score"]) for candidate in candidates]
            bins = {"0-19": 0, "20-39": 0, "40-54": 0, "55-64": 0, "65-74": 0, "75-84": 0, "85-100": 0}
            for value in score_values:
                key = "0-19" if value < 20 else "20-39" if value < 40 else "40-54" if value < 55 else "55-64" if value < 65 else "65-74" if value < 75 else "75-84" if value < 85 else "85-100"
                bins[key] += 1
            score_eligible = sum(bool(candidate.get("threshold_met")) for candidate in candidates)
            challenger_passed = sum(candidate.get("challenger_decision") == "PASS" for candidate in candidates)
            shortlist = sum(candidate.get("threshold_met") and candidate.get("challenger_decision") == "PASS" for candidate in candidates)
            opened = sum(bool(candidate.get("position_opened")) for candidate in candidates)
            finished = utc_now()
            summary = {
                "scan_id": "scan-" + hashlib.sha256(f"{started}|{finished}".encode()).hexdigest()[:20],
                "started_at_utc": started,
                "completed_at_utc": finished,
                "source": "DexScreener public token profiles / profile updates / boosts; not a full chain-wide new-pair feed",
                "source_status": source_status,
                "source_errors": source_errors,
                "discovery_mints_found": len(discovery_rows),
                "discovery_mints_selected": len(mints_selected),
                "discovery_mints_truncated": discovery_truncated,
                "pools_received": pools_received,
                "pools_scanned": pools_scanned,
                "pools_passed_age_liquidity": pools_passed,
                "candidates_scored": len(candidates),
                "score_eligible_count": score_eligible,
                "challenger_pass_count": challenger_passed,
                "shortlist_count": shortlist,
                "paper_positions_opened": opened,
                "existing_positions_closed": existing_closed,
                "score_distribution": bins,
                "score_min": min(score_values) if score_values else None,
                "score_median": round(median(score_values), 2) if score_values else None,
                "score_max": max(score_values) if score_values else None,
                "filter_reasons": dict(filter_reasons),
                "onchain_rpc_issue_counts": dict(rpc_errors),
                "min_pool_age_seconds": self.settings.min_pool_age_seconds,
                "min_pool_liquidity_usd": self.settings.min_quote_depth_usd,
                "signal_score_threshold": self.settings.signal_score_threshold,
                "signal_weights_pct": dict(self.settings.signal_weights),
                "stop_loss_pct": self.settings.signal_stop_loss_pct,
                "take_profit_pct": self.settings.signal_take_profit_pct,
                "paused_new_positions": paused,
                "execution_enabled": False,
                "wallet_present": False,
                "signer_present": False,
                "transaction_requested": False,
                "note": "DexScreener discovery feeds seed a bounded candidate sample; no documented chain-wide new-pair listing endpoint was used. Unknown evidence earns no score and is not re-normalized.",
            }
            event = self.journal.append("signal_scan", summary, role="SPOTTER")
            summary["journal_event_id"] = event.get("event_id")
            return summary
