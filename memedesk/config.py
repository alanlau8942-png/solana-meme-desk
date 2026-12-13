from __future__ import annotations

from dataclasses import asdict, dataclass
import math


USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


@dataclass(frozen=True)
class Settings:
    """Conservative paper-only defaults; only observation limits are active in stage 1."""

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
        }
        for name, value in positive_ints.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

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
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")

        nonnegative_floats = {
            "spotter_min_m5_volume_increase_usd": self.spotter_min_m5_volume_increase_usd,
            "spotter_min_liquidity_change_pct": self.spotter_min_liquidity_change_pct,
            "spotter_min_abs_m5_price_change_pct": self.spotter_min_abs_m5_price_change_pct,
        }
        for name, value in nonnegative_floats.items():
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a non-negative finite number")

        if self.execution_enabled:
            raise ValueError("this release is paper-only; execution_enabled must remain false")
        if not self.order_preview_only:
            raise ValueError("stage 1 does not submit orders; order_preview_only must remain true")

    def as_dict(self) -> dict[str, object]:
        self.validate()
        result = asdict(self)
        result["pool_allowlist"] = list(self.pool_allowlist)
        result["watchlist_mints"] = list(self.watchlist_mints)
        return result
