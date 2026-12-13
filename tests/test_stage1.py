from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from memedesk.config import Settings
from memedesk.journal import EventJournal, JournalError
from memedesk.spotter import Spotter


MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
POOL = "5zpyutJu9ee6jFymDGoK7F6S5Kczqtc9FomP3ueKuyA9"


def fixture_pair(*, mint: str = MINT, pool: str = POOL, m5_buys: int = 1, m5_sells: int = 1,
                 volume_m5: float = 20.0, liquidity: float = 120_000.0,
                 price_change_m5: float = 0.2, symbol: str = "BONK") -> dict:
    created = datetime.now(timezone.utc) - timedelta(days=100)
    return {
        "chainId": "solana",
        "dexId": "fixture-dex",
        "pairAddress": pool,
        "baseToken": {"address": mint, "name": "fixture token", "symbol": symbol},
        "quoteToken": {"address": "So11111111111111111111111111111111111111112", "name": "Wrapped SOL", "symbol": "SOL"},
        "priceUsd": "0.00000123",
        "pairCreatedAt": int(created.timestamp() * 1000),
        "volume": {"m5": volume_m5, "h1": 500.0, "h24": 10_000.0},
        "txns": {"m5": {"buys": m5_buys, "sells": m5_sells}, "h1": {"buys": 10, "sells": 9}},
        "priceChange": {"m5": price_change_m5, "h1": 0.5},
        "liquidity": {"usd": liquidity, "base": 1_000_000.0, "quote": 100.0},
        "url": "https://example.invalid/fixture",
    }


class JournalTests(unittest.TestCase):
    def test_append_chain_verifies_and_sequences(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            first = journal.append("fixture_observation", {"label": "SYNTHETIC_FIXTURE"})
            second = journal.append("fixture_result", {"label": "SYNTHETIC_FIXTURE"})
            self.assertEqual(first["sequence"], 1)
            self.assertEqual(second["sequence"], 2)
            self.assertEqual(journal.verify()["record_count"], 2)

    def test_tampered_journal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            journal = EventJournal(path)
            journal.append("fixture_observation", {"label": "SYNTHETIC_FIXTURE"})
            record = json.loads(path.read_text(encoding="utf-8"))
            record["payload"]["label"] = "tampered"
            path.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with self.assertRaises(JournalError):
                journal.read_events()

    def test_sensitive_payload_fields_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            with self.assertRaises(JournalError):
                journal.append("fixture", {"nested": {"api_key": "should-never-be-written"}})


class SpotterTests(unittest.TestCase):
    def test_first_snapshot_has_no_baseline_second_creates_signal_third_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            spotter = Spotter(journal, Settings())
            t0 = datetime.now(timezone.utc)
            first = spotter.process([fixture_pair()], source_url="fixture://synthetic", observed_at_utc=t0.isoformat().replace("+00:00", "Z"))
            self.assertEqual(first["signals_created"], 0)
            self.assertFalse(first["observations"][0]["baseline_available"])

            active_snapshot = fixture_pair(m5_buys=4, m5_sells=3, volume_m5=240.0, price_change_m5=6.2)
            t1 = t0 + timedelta(seconds=30)
            second = spotter.process([active_snapshot], source_url="fixture://synthetic", observed_at_utc=t1.isoformat().replace("+00:00", "Z"))
            self.assertEqual(second["signals_created"], 1)
            self.assertIn("m5_swap_count_increase", second["signals"][0]["trigger_types"])
            self.assertEqual(second["signals"][0]["actual_changes"]["m5_swaps"], 5.0)

            t2 = t1 + timedelta(seconds=30)
            third = spotter.process([active_snapshot], source_url="fixture://synthetic", observed_at_utc=t2.isoformat().replace("+00:00", "Z"))
            self.assertEqual(third["signals_created"], 0)
            self.assertEqual(third["signals_deduplicated"], 1)
            self.assertEqual(sum(event["event_type"] == "spotter_signal" for event in journal.read_events()), 1)

    def test_same_ticker_different_mint_is_not_same_instrument(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            spotter = Spotter(journal, Settings())
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            first = fixture_pair(mint=MINT, pool=POOL, symbol="BONK")
            second = fixture_pair(mint="DifferentMint111111111111111111111111111111", pool="DifferentPool11111111111111111111111111111", symbol="BONK")
            result = spotter.process([first, second], source_url="fixture://synthetic", observed_at_utc=now)
            self.assertEqual(result["observations_written"], 2)
            self.assertEqual(result["signals_created"], 0)
            self.assertTrue(all(not item["baseline_available"] for item in result["observations"]))

    def test_thin_pool_does_not_create_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = EventJournal(Path(directory) / "events.jsonl")
            spotter = Spotter(journal, Settings())
            t0 = datetime.now(timezone.utc)
            pair = fixture_pair(liquidity=2_000.0)
            spotter.process([pair], source_url="fixture://synthetic", observed_at_utc=t0.isoformat().replace("+00:00", "Z"))
            pair["volume"]["m5"] = 500.0
            pair["txns"]["m5"] = {"buys": 20, "sells": 20}
            pair["priceChange"]["m5"] = 10.0
            result = spotter.process([pair], source_url="fixture://synthetic", observed_at_utc=(t0 + timedelta(seconds=30)).isoformat().replace("+00:00", "Z"))
            self.assertEqual(result["signals_created"], 0)

    def test_execution_cannot_be_enabled_in_stage_one(self) -> None:
        with self.assertRaises(ValueError):
            Settings(execution_enabled=True).validate()


if __name__ == "__main__":
    unittest.main()
