from __future__ import annotations

import unittest
from urllib.error import URLError
from unittest.mock import patch

from memedesk.fees import estimate_priority_fee, estimate_priority_fee_from_samples


class PriorityFeeEstimatorTests(unittest.TestCase):
    def test_median_micro_lamports_per_cu_is_converted_with_explicit_compute_assumption(self) -> None:
        result = estimate_priority_fee_from_samples(
            [
                {"prioritizationFee": 0},
                {"prioritizationFee": 1_000},
                {"prioritizationFee": 2_000},
                {"prioritizationFee": 3_000},
            ],
            compute_unit_limit=200_000,
            fallback_lamports_per_signature=10_000,
        )
        self.assertEqual(result["basis"], "solana_rpc_recent_samples_median")
        self.assertEqual(result["sample_count"], 4)
        self.assertEqual(result["median_micro_lamports_per_compute_unit"], 1_500)
        self.assertEqual(result["compute_unit_limit_assumption"], 200_000)
        self.assertEqual(result["lamports_per_signature"], 300)

    def test_no_usable_samples_uses_fixed_assumption_and_marks_it(self) -> None:
        result = estimate_priority_fee_from_samples(
            [], compute_unit_limit=200_000, fallback_lamports_per_signature=10_000,
        )
        self.assertEqual(result["basis"], "fixed_assumption_fallback")
        self.assertEqual(result["lamports_per_signature"], 10_000)
        self.assertEqual(result["sample_count"], 0)
        self.assertIn("no usable samples", result["assumption"])

    def test_zero_recent_fee_sample_is_a_valid_rpc_estimate(self) -> None:
        result = estimate_priority_fee_from_samples(
            [{"prioritizationFee": 0}], compute_unit_limit=200_000,
            fallback_lamports_per_signature=10_000,
        )
        self.assertEqual(result["basis"], "solana_rpc_recent_samples_median")
        self.assertEqual(result["lamports_per_signature"], 0)

    def test_rpc_failure_uses_and_marks_configured_fallback(self) -> None:
        with patch("memedesk.fees.urlopen", side_effect=URLError("offline")):
            result = estimate_priority_fee(timeout_seconds=0.01)
        self.assertEqual(result["basis"], "fixed_assumption_fallback")
        self.assertEqual(result["lamports_per_signature"], 10_000)
        self.assertEqual(result["rpc_failure"], "URLError")


if __name__ == "__main__":
    unittest.main()
