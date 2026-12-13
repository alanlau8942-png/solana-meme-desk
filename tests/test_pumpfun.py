from __future__ import annotations

from email.message import Message
from io import BytesIO
import json
import unittest
from urllib.error import HTTPError

from memedesk.pumpfun import PumpFunClient


MINT = "PumpMintFixture111111111111111111111111111111111"
CREATOR = "PumpCreatorFixture111111111111111111111111111111"


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body.read()


class PumpFunCreatorLookupTests(unittest.TestCase):
    def test_requires_exact_mint_and_labels_creator_as_platform_candidate(self) -> None:
        payload = [
            {"mint": "different-mint", "creator": "WrongCreator"},
            {"mint": MINT, "creator": CREATOR},
        ]
        urls: list[str] = []

        def opener(request, timeout):
            urls.append(request.full_url)
            self.assertEqual(timeout, 8.0)
            return FakeResponse(json.dumps(payload).encode())

        result = PumpFunClient(opener=opener).lookup_creator(MINT)
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["candidate_address"], CREATOR)
        self.assertEqual(result["confidence"], "candidate")
        self.assertIn("not chain-confirmed deployer", result["source"])
        self.assertIn("searchTerm=PumpMintFixture", urls[0])

    def test_no_exact_match_is_evidence_insufficient_not_parse_failure(self) -> None:
        client = PumpFunClient(opener=lambda request, timeout: FakeResponse(b'{"coins": []}'))
        result = client.lookup_creator(MINT)
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["reason_category"], "evidence_insufficient")

    def test_invalid_json_is_parse_failure(self) -> None:
        client = PumpFunClient(opener=lambda request, timeout: FakeResponse(b"not-json"))
        result = client.lookup_creator(MINT)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason_category"], "parse_failure")

    def test_http_429_is_classified_as_rate_limit(self) -> None:
        headers = Message()
        def opener(request, timeout):
            raise HTTPError(request.full_url, 429, "rate limited", headers, None)
        result = PumpFunClient(opener=opener).lookup_creator(MINT)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason_category"], "rate_limit")


if __name__ == "__main__":
    unittest.main()
