from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
import json
import math
from pathlib import Path
from typing import Any


USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SIGNAL_MODULES = ("developer", "liquidity", "holders", "volume", "heat")


@dataclass(frozen=True)
class Settings:
    """Conservative paper-only defaults; Stage 4 never enables execution."""

    quote_asset_mint: str = USDC_SOLANA_MINT
    pool_allowlist: tuple[str, ...] = ()
    watchlist_mints: tuple[str, ...] = ()

    min_pool_age_seconds: int = 900
    min_quote_depth_usd: float = 50_000.0
    max_spread_bps: int = 100
    max_quote_age_seconds: int = 30
    max_price_impact_bps: int = 100
    max_slippage_bps: int = 50
    max_order_debit_usdc: float = 5.0
    max_token_exposure_usdc: float = 10.0
    daily_loss_limit_usdc: float = 10.0
    max_open_plans: int = 1
    paper_starting_balance_usdc: float = 10.0
    paper_fee_reserve_usdc: float = 0.10
    paper_network_reserve_usdc: float = 0.10
    paper_signature_fee_lamports_per_signature: int = 5_000
    paper_priority_fee_fallback_lamports_per_signature: int = 10_000
    paper_priority_fee_compute_unit_limit: int = 200_000
    approval_ttl_seconds: int = 60

    spotter_min_m5_swap_increase: int = 1
    spotter_min_m5_volume_increase_usd: float = 100.0
    spotter_min_liquidity_change_pct: float = 20.0
    spotter_min_abs_m5_price_change_pct: float = 5.0

    signal_weights: dict[str, float] = field(default_factory=lambda: {name: 20.0 for name in SIGNAL_MODULES})
    signal_score_threshold: float = 65.0
    signal_stop_loss_pct: float = -14.0
    signal_take_profit_pct: float = 20.0
    signal_max_mints_per_scan: int = 30

    execution_enabled: bool = False
    order_preview_only: bool = True
    report_channel: str = "stdout/local"

    def validate(self) -> None:
        positive_ints = {
            "min_pool_age_seconds": self.min_pool_age_seconds,
            "max_quote_age_seconds": self.max_quote_age_seconds,
            "max_open_plans": self.max_open_plans,
            "approval_ttl_seconds": self.approval_ttl_seconds,
            "paper_signature_fee_lamports_per_signature": self.paper_signature_fee_lamports_per_signature,
            "paper_priority_fee_fallback_lamports_per_signature": self.paper_priority_fee_fallback_lamports_per_signature,
            "paper_priority_fee_compute_unit_limit": self.paper_priority_fee_compute_unit_limit,
            "signal_max_mints_per_scan": self.signal_max_mints_per_scan,
        }
        for name, value in positive_ints.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.signal_max_mints_per_scan > 50:
            raise ValueError("signal_max_mints_per_scan must not exceed 50")

        nonnegative_ints = {
            "max_spread_bps": self.max_spread_bps,
            "max_price_impact_bps": self.max_price_impact_bps,
            "max_slippage_bps": self.max_slippage_bps,
            "spotter_min_m5_swap_increase": self.spotter_min_m5_swap_increase,
        }
        for name, value in nonnegative_ints.items():
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

        positive_floats = {
            "min_quote_depth_usd": self.min_quote_depth_usd,
            "max_order_debit_usdc": self.max_order_debit_usdc,
            "max_token_exposure_usdc": self.max_token_exposure_usdc,
            "daily_loss_limit_usdc": self.daily_loss_limit_usdc,
            "paper_starting_balance_usdc": self.paper_starting_balance_usdc,
            "paper_fee_reserve_usdc": self.paper_fee_reserve_usdc,
            "paper_network_reserve_usdc": self.paper_network_reserve_usdc,
        }
        for name, value in positive_floats.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")

        nonnegative_floats = {
            "spotter_min_m5_volume_increase_usd": self.spotter_min_m5_volume_increase_usd,
            "spotter_min_liquidity_change_pct": self.spotter_min_liquidity_change_pct,
            "spotter_min_abs_m5_price_change_pct": self.spotter_min_abs_m5_price_change_pct,
        }
        for name, value in nonnegative_floats.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a non-negative finite number")

        if not isinstance(self.signal_score_threshold, (int, float)) or isinstance(self.signal_score_threshold, bool) or not math.isfinite(self.signal_score_threshold) or not 0 <= self.signal_score_threshold <= 100:
            raise ValueError("signal_score_threshold must be between 0 and 100")
        if not isinstance(self.signal_stop_loss_pct, (int, float)) or isinstance(self.signal_stop_loss_pct, bool) or not math.isfinite(self.signal_stop_loss_pct) or not -100 < self.signal_stop_loss_pct < 0:
            raise ValueError("signal_stop_loss_pct must be between -100 and 0")
        if not isinstance(self.signal_take_profit_pct, (int, float)) or isinstance(self.signal_take_profit_pct, bool) or not math.isfinite(self.signal_take_profit_pct) or self.signal_take_profit_pct <= 0:
            raise ValueError("signal_take_profit_pct must be a positive finite number")
        if not isinstance(self.signal_weights, dict) or set(self.signal_weights) != set(SIGNAL_MODULES):
            raise ValueError(f"signal_weights must contain exactly: {', '.join(SIGNAL_MODULES)}")
        weight_values = list(self.signal_weights.values())
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0 for v in weight_values):
            raise ValueError("signal_weights values must be non-negative finite numbers")
        if not math.isclose(sum(weight_values), 100.0, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("signal_weights must sum to 100")

        if self.execution_enabled:
            raise ValueError("this release is paper-only; execution_enabled must remain false")
        if not self.order_preview_only:
            raise ValueError("this release does not submit orders; order_preview_only must remain true")

    def as_dict(self) -> dict[str, object]:
        self.validate()
        result = asdict(self)
        result["pool_allowlist"] = list(self.pool_allowlist)
        result["watchlist_mints"] = list(self.watchlist_mints)
        result["signal_weights"] = dict(self.signal_weights)
        return result


def load_settings(path: str | Path | None = None) -> Settings:
    """Load optional JSON settings while rejecting unrecognized operational keys."""
    if path is None:
        settings = Settings()
        settings.validate()
        return settings
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read config JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("config JSON must contain an object")
    allowed = {item.name for item in fields(Settings)}
    metadata = {"network", "market_data_source"}
    unknown = set(raw) - allowed - metadata
    if unknown:
        raise ValueError(f"unknown config key(s): {', '.join(sorted(unknown))}")
    values: dict[str, Any] = {key: value for key, value in raw.items() if key in allowed}
    for key in ("pool_allowlist", "watchlist_mints"):
        if key in values:
            if not isinstance(values[key], list) or any(not isinstance(v, str) for v in values[key]):
                raise ValueError(f"{key} must be an array of strings")
            values[key] = tuple(values[key])
    if "signal_weights" in values and isinstance(values["signal_weights"], dict):
        values["signal_weights"] = dict(values["signal_weights"])
    settings = replace(Settings(), **values)
    settings.validate()
    return settings
