from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Any

from .config import Settings
from .journal import EventJournal, canonical_json


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _utc_from_millis(value: Any) -> str | None:
    millis = _number(value)
    if millis is None or millis <= 0:
        return None
    try:
        return datetime.fromtimestamp(millis / 1000, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _pair_key(chain_id: str, pair_address: str) -> str:
    return f"{chain_id.lower()}:{pair_address}"


def _pair_observation(pair: dict[str, Any], source_url: str, observed_at: str) -> dict[str, Any] | None:
    chain_id = str(pair.get("chainId") or "").lower()
    base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
    quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
    pair_address = str(pair.get("pairAddress") or "")
    mint = str(base.get("address") or "")
    quote_mint = str(quote.get("address") or "")
    if chain_id != "solana" or not pair_address or not mint:
        return None

    created_at = _utc_from_millis(pair.get("pairCreatedAt"))
    age_seconds: float | None = None
    if created_at:
        age_seconds = max(0.0, (_parse_iso(observed_at) - _parse_iso(created_at)).total_seconds())

    liquidity = pair.get("liquidity") if isinstance(pair.get("liquidity"), dict) else {}
    volume = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    price_change = pair.get("priceChange") if isinstance(pair.get("priceChange"), dict) else {}
    m5_txns = txns.get("m5") if isinstance(txns.get("m5"), dict) else None

    return {
        "source": "DexScreener",
        "source_url": source_url,
        "chain_id": chain_id,
        "mint": mint,
        "ticker_display_only": str(base.get("symbol") or ""),
        "token_name_display_only": str(base.get("name") or ""),
        "pool_address": pair_address,
        "venue": str(pair.get("dexId") or ""),
        "quote_mint": quote_mint or None,
        "quote_symbol_display_only": str(quote.get("symbol") or ""),
        "price_usd": str(pair.get("priceUsd")) if pair.get("priceUsd") is not None else None,
        "pool_liquidity_usd": _number(liquidity.get("usd")),
        "pool_reserves_base_reported": _number(liquidity.get("base")),
        "pool_reserves_quote_reported": _number(liquidity.get("quote")),
        "volume_usd": {key: _number(volume.get(key)) for key in ("m5", "h1", "h6", "h24")},
        "swaps": {
            "m5_buys": _number(m5_txns.get("buys")) if m5_txns else None,
            "m5_sells": _number(m5_txns.get("sells")) if m5_txns else None,
            "h1_buys": _number((txns.get("h1") or {}).get("buys")) if isinstance(txns.get("h1"), dict) else None,
            "h1_sells": _number((txns.get("h1") or {}).get("sells")) if isinstance(txns.get("h1"), dict) else None,
        },
        "price_change_pct": {key: _number(price_change.get(key)) for key in ("m5", "h1", "h6", "h24")},
        "pair_created_at_utc": created_at,
        "pool_age_seconds_at_observation": round(age_seconds, 3) if age_seconds is not None else None,
        "observed_at_utc": observed_at,
        "provider_updated_at_utc": None,
        "timestamp_kind": "collector_retrieval_time; provider does not expose per-pair updated_at in this response",
        "instrument_identity_rule": "solana + mint; ticker is display-only",
    }


def _metrics(observation: dict[str, Any]) -> dict[str, Any]:
    swaps = observation.get("swaps") or {}
    buys = _number(swaps.get("m5_buys"))
    sells = _number(swaps.get("m5_sells"))
    m5_swaps = buys + sells if buys is not None and sells is not None else None
    return {
        "pool_liquidity_usd": _number(observation.get("pool_liquidity_usd")),
        "volume_m5_usd": _number((observation.get("volume_usd") or {}).get("m5")),
        "m5_swaps": m5_swaps,
        "price_usd": _number(observation.get("price_usd")),
        "provider_price_change_m5_pct": _number((observation.get("price_change_pct") or {}).get("m5")),
        "pool_age_seconds": _number(observation.get("pool_age_seconds_at_observation")),
    }


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 6)


class Spotter:
    def __init__(self, journal: EventJournal, settings: Settings | None = None):
        self.journal = journal
        self.settings = settings or Settings()
        self.settings.validate()

    def process(self, pairs: list[dict[str, Any]], *, source_url: str, observed_at_utc: str) -> dict[str, Any]:
        prior_events = self.journal.read_events()
        previous_by_pair: dict[str, dict[str, Any]] = {}
        existing_signal_keys: set[str] = set()
        for event in prior_events:
            payload = event.get("payload") or {}
            if event.get("event_type") == "market_observation":
                key = _pair_key(str(payload.get("chain_id") or ""), str(payload.get("pool_address") or ""))
                if key != ":":
                    previous_by_pair[key] = payload
            elif event.get("event_type") == "spotter_signal":
                dedupe_key = payload.get("dedupe_key")
                if isinstance(dedupe_key, str):
                    existing_signal_keys.add(dedupe_key)

        observations_written = 0
        signals_created = 0
        signals_deduplicated = 0
        skipped_pairs = 0
        observation_summaries: list[dict[str, Any]] = []
        signal_summaries: list[dict[str, Any]] = []

        for pair in pairs:
            observation = _pair_observation(pair, source_url, observed_at_utc)
            if observation is None:
                skipped_pairs += 1
                continue
            key = _pair_key(observation["chain_id"], observation["pool_address"])
            previous = previous_by_pair.get(key)
            observation["baseline_available"] = previous is not None
            observation["baseline_observed_at_utc"] = previous.get("observed_at_utc") if previous else None

            record = self.journal.append("market_observation", observation, role="SPOTTER")
            observations_written += 1
            observation_summaries.append({
                "event_id": record["event_id"],
                "sequence": record["sequence"],
                "mint": observation["mint"],
                "pool_address": observation["pool_address"],
                "venue": observation["venue"],
                "quote_mint": observation["quote_mint"],
                "observed_at_utc": observation["observed_at_utc"],
                "pool_liquidity_usd": observation["pool_liquidity_usd"],
                "volume_m5_usd": observation["volume_usd"].get("m5"),
                "baseline_available": observation["baseline_available"],
            })

            if previous is None:
                previous_by_pair[key] = observation
                continue

            current_metrics = _metrics(observation)
            previous_metrics = _metrics(previous)
            deltas = {
                "m5_swaps": _delta(current_metrics["m5_swaps"], previous_metrics["m5_swaps"]),
                "volume_m5_usd": _delta(current_metrics["volume_m5_usd"], previous_metrics["volume_m5_usd"]),
                "pool_liquidity_usd": _delta(current_metrics["pool_liquidity_usd"], previous_metrics["pool_liquidity_usd"]),
                "price_usd": _delta(current_metrics["price_usd"], previous_metrics["price_usd"]),
            }
            prior_liquidity = previous_metrics["pool_liquidity_usd"]
            current_liquidity = current_metrics["pool_liquidity_usd"]
            liquidity_change_pct = None
            if prior_liquidity is not None and prior_liquidity > 0 and current_liquidity is not None:
                liquidity_change_pct = round((current_liquidity - prior_liquidity) / prior_liquidity * 100, 6)

            age = current_metrics["pool_age_seconds"]
            liquidity_pass = (
                current_liquidity is not None
                and current_liquidity >= self.settings.min_quote_depth_usd
            )
            age_pass = age is not None and age >= self.settings.min_pool_age_seconds
            trigger_types: list[str] = []
            if deltas["m5_swaps"] is not None and deltas["m5_swaps"] >= self.settings.spotter_min_m5_swap_increase:
                trigger_types.append("m5_swap_count_increase")
            if (
                deltas["volume_m5_usd"] is not None
                and deltas["volume_m5_usd"] >= self.settings.spotter_min_m5_volume_increase_usd
            ):
                trigger_types.append("m5_volume_increase")
            if (
                liquidity_change_pct is not None
                and abs(liquidity_change_pct) >= self.settings.spotter_min_liquidity_change_pct
            ):
                trigger_types.append("pool_liquidity_change")
            m5_price_change = current_metrics["provider_price_change_m5_pct"]
            if (
                m5_price_change is not None
                and abs(m5_price_change) >= self.settings.spotter_min_abs_m5_price_change_pct
            ):
                trigger_types.append("provider_m5_price_change_threshold")

            if age_pass and liquidity_pass and trigger_types:
                snapshot_metrics = {
                    metric: current_metrics[metric]
                    for metric in (
                        "pool_liquidity_usd",
                        "volume_m5_usd",
                        "m5_swaps",
                        "price_usd",
                        "provider_price_change_m5_pct",
                    )
                }
                snapshot = {
                    "pair_key": key,
                    "mint": observation["mint"],
                    "current_metrics": snapshot_metrics,
                }
                dedupe_key = hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()
                if dedupe_key in existing_signal_keys:
                    signals_deduplicated += 1
                else:
                    signal_payload = {
                        "signal_id": f"spotter-{dedupe_key[:20]}",
                        "dedupe_key": dedupe_key,
                        "chain_id": observation["chain_id"],
                        "mint": observation["mint"],
                        "pool_address": observation["pool_address"],
                        "venue": observation["venue"],
                        "source": "DexScreener snapshot comparison",
                        "observed_at_utc": observed_at_utc,
                        "baseline_observed_at_utc": previous.get("observed_at_utc"),
                        "trigger_types": trigger_types,
                        "actual_changes": {
                            **deltas,
                            "pool_liquidity_change_pct": liquidity_change_pct,
                            "provider_price_change_m5_pct": m5_price_change,
                        },
                        "minimum_pool_age_seconds": self.settings.min_pool_age_seconds,
                        "minimum_pool_liquidity_usd_proxy": self.settings.min_quote_depth_usd,
                        "eligibility_note": "watch signal only; this is not a trade approval or order",
                    }
                    signal_record = self.journal.append("spotter_signal", signal_payload, role="SPOTTER")
                    signals_created += 1
                    existing_signal_keys.add(dedupe_key)
                    signal_summaries.append({
                        "event_id": signal_record["event_id"],
                        "signal_id": signal_payload["signal_id"],
                        "mint": signal_payload["mint"],
                        "pool_address": signal_payload["pool_address"],
                        "trigger_types": trigger_types,
                        "actual_changes": signal_payload["actual_changes"],
                    })

            previous_by_pair[key] = observation

        return {
            "observations_written": observations_written,
            "signals_created": signals_created,
            "signals_deduplicated": signals_deduplicated,
            "pairs_skipped": skipped_pairs,
            "observations": observation_summaries,
            "signals": signal_summaries,
            "execution_enabled": False,
        }
