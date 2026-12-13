from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import time
from typing import Any

from .config import Settings, load_settings
from .dashboard import serve_dashboard
from .dexscreener import DexScreenerClient, MarketDataError, utc_now
from .fees import estimate_priority_fee
from .jupiter import JupiterQuoteError, fetch_quote
from .journal import EventJournal, JournalError
from .plans import PlanStore
from .spotter import Spotter
from .stage2 import review_signal
from .signal_layer import SignalScanner, dashboard_signal_payload


def _json_line(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meme-desk", description="Paper-only Solana meme desk; no wallet or real execution path")
    parser.add_argument("--journal", default="data/events.jsonl", help="append-only event journal path")
    parser.add_argument("--config", default=None, help="optional JSON settings file")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_market_args(subparser: argparse.ArgumentParser) -> None:
        source = subparser.add_mutually_exclusive_group(required=True)
        source.add_argument("--mint", help="Solana mint address; ticker is never an identity")
        source.add_argument("--query", help="DexScreener search text; results are filtered to Solana")
        subparser.add_argument("--limit", type=int, default=10, help="maximum pools to observe per poll")

    observe = subparsers.add_parser("observe", help="fetch one public snapshot and run SPOTTER")
    add_market_args(observe)
    monitor = subparsers.add_parser("monitor", help="poll the public source with a conservative interval")
    add_market_args(monitor)
    monitor.add_argument("--interval-seconds", type=int, default=30)
    monitor.add_argument("--iterations", type=int, default=0, help="0 means continue until interrupted")

    scan = subparsers.add_parser("scan", help="scan bounded DexScreener discovery sources and score paper-only candidates")
    scan.add_argument("--max-mints", type=int, default=None, help="maximum unique discovered mints to inspect (capped by config default)")
    signals = subparsers.add_parser("signals", help="show latest Stage 4 scan, scored candidates and paper positions")
    signals.add_argument("--limit", type=int, default=10)

    subparsers.add_parser("verify", help="verify the append-only journal hash chain")
    dashboard = subparsers.add_parser("DASHBOARD", aliases=["dashboard"], help="serve the local read-only paper dashboard")
    dashboard.add_argument("--port", type=int, default=8765)
    quote = subparsers.add_parser("JUPITER-QUOTE", help="fetch a public quote-only Jupiter response; no taker or transaction")
    quote.add_argument("--input-mint", required=True)
    quote.add_argument("--output-mint", required=True)
    quote.add_argument("--amount", type=int, required=True, help="input token smallest units")

    status = subparsers.add_parser("STATUS", aliases=["status"], help="show desk, feed, journal and plan status")
    status.add_argument("--show-settings", action="store_true")
    candidates = subparsers.add_parser("CANDIDATES", aliases=["candidates"], help="list signal candidates and current plan state")
    candidates.add_argument("--limit", type=int, default=20)
    history = subparsers.add_parser("HISTORY", aliases=["history"], help="print recent immutable journal events")
    history.add_argument("--limit", type=int, default=20)
    pause = subparsers.add_parser("PAUSE", aliases=["pause"], help="pause progression or explicitly resume it")
    pause.add_argument("--resume", action="store_true", help="resume new plan progression")
    pause.add_argument("--reason", default=None)

    review = subparsers.add_parser("REVIEW", aliases=["review"], help="review a signal, inspect a plan, or operate its local paper lifecycle")
    action = review.add_mutually_exclusive_group(required=True)
    action.add_argument("--signal-id", help="run RESEARCHER, CHALLENGER and RISK MANAGER, then journal plan state")
    action.add_argument("--plan-id", help="show a plan")
    action.add_argument("--approve", metavar="PLAN_ID", help="approve the exact local paper preview (not a wallet signature)")
    action.add_argument("--paper-submit", metavar="PLAN_ID", help="record one local paper intent; makes no network request")
    action.add_argument("--paper-settle", metavar="PLAN_ID", help="record a local paper result from quote-only Jupiter JSON files")
    action.add_argument("--reconcile", metavar="PLAN_ID", help="inspect an unresolved local paper claim without retrying")
    action.add_argument("--reject", metavar="PLAN_ID", help="reject a plan")
    review.add_argument("--simulate-lost-response", action="store_true", help="acceptance fault injection only; no external request")
    review.add_argument("--reason", default="")
    review.add_argument("--entry-quote-json", help="path to quote-only Jupiter JSON for the entry leg")
    review.add_argument("--exit-quote-json", help="path to quote-only Jupiter JSON for the exit leg")
    review.add_argument("--sol-usdc-quote-json", help="path to quote-only Jupiter SOL-to-USDC quote for fee conversion")

    stage2_review = subparsers.add_parser("stage2-review", help="legacy stage-2 role review for a journaled signal")
    stage2_review.add_argument("--signal-id", required=True)
    return parser


def _filtered_pairs(pairs: list[dict[str, Any]], mint: str | None, limit: int) -> list[dict[str, Any]]:
    if limit <= 0:
        raise ValueError("limit must be greater than zero")
    selected = []
    for pair in pairs:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        if mint:
            base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
            quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
            if mint not in {base.get("address"), quote.get("address")}:
                continue
        selected.append(pair)
    selected.sort(key=lambda pair: float(((pair.get("liquidity") or {}).get("usd") or 0)), reverse=True)
    return selected[:limit]


def _observe_once(args: argparse.Namespace, journal: EventJournal, settings: Settings) -> dict[str, Any]:
    client = DexScreenerClient()
    try:
        result = client.token_pairs(args.mint) if args.mint else client.search(args.query)
    except MarketDataError as exc:
        journal.append(
            "feed_error",
            {
                "source": "DexScreener",
                "source_url": exc.source_url,
                "error_type": type(exc).__name__,
                "http_status": exc.status_code,
                "recorded_at_utc": utc_now(),
                "progression_paused": True,
            },
            role="SPOTTER",
        )
        raise

    pairs = _filtered_pairs(result.pairs, args.mint, args.limit)
    spotter_result = Spotter(journal, settings).process(
        pairs,
        source_url=result.source_url,
        observed_at_utc=result.response_received_at_utc,
    )
    summary = {
        "status": "ok",
        "source": "DexScreener",
        "data_classification": "PUBLIC_MARKET_OBSERVATION; not an executable quote",
        "http_status": result.http_status,
        "source_url": result.source_url,
        "request_started_at_utc": result.request_started_at_utc,
        "response_received_at_utc": result.response_received_at_utc,
        "response_ms": result.response_ms,
        "api_pairs_received": len(result.pairs),
        "solana_pools_observed": spotter_result["observations_written"],
        "signals_created": spotter_result["signals_created"],
        "signals_deduplicated": spotter_result["signals_deduplicated"],
        "pairs_skipped": spotter_result["pairs_skipped"],
        "observations": spotter_result["observations"],
        "signals": spotter_result["signals"],
        "execution_enabled": False,
        "note": "retrieval timestamp is recorded; DexScreener response does not expose per-pair updated_at",
    }
    _json_line(summary)
    return summary


def _run_observe(args: argparse.Namespace, journal: EventJournal, settings: Settings) -> int:
    _observe_once(args, journal, settings)
    return 0


def _run_monitor(args: argparse.Namespace, journal: EventJournal, settings: Settings) -> int:
    if args.interval_seconds < 15:
        raise ValueError("interval-seconds must be at least 15 to keep polling conservative")
    if args.iterations < 0:
        raise ValueError("iterations cannot be negative")
    count = 0
    while args.iterations == 0 or count < args.iterations:
        _observe_once(args, journal, settings)
        count += 1
        if args.iterations == 0 or count < args.iterations:
            time.sleep(args.interval_seconds)
    return 0


def _run_status(journal: EventJournal, settings: Settings, show_settings: bool) -> int:
    result = PlanStore(journal, settings).status()
    result["journal_integrity"] = journal.verify()
    result["public_feed_source"] = "DexScreener; retrieval time only"
    if show_settings:
        result["settings"] = settings.as_dict()
    _json_line(result)
    return 0


def _run_history(journal: EventJournal, limit: int) -> int:
    if limit <= 0:
        raise ValueError("limit must be greater than zero")
    events = journal.read_events()
    for event in events[-limit:]:
        _json_line(event)
    return 0


def _run_review(args: argparse.Namespace, store: PlanStore) -> int:
    if args.simulate_lost_response and not args.paper_submit:
        raise ValueError("--simulate-lost-response is valid only with --paper-submit")
    settlement_files = (args.entry_quote_json, args.exit_quote_json, args.sol_usdc_quote_json)
    if args.paper_settle and any(value is None for value in settlement_files):
        raise ValueError("--paper-settle requires --entry-quote-json, --exit-quote-json and --sol-usdc-quote-json")
    if not args.paper_settle and any(value is not None for value in settlement_files):
        raise ValueError("paper settlement quote files require --paper-settle")
    if args.signal_id:
        result = store.review_signal(args.signal_id)
    elif args.plan_id:
        result = {"status": "ok", "plan": store.get_plan(args.plan_id)}
    elif args.approve:
        plan = store.approve(args.approve)
        result = {
            "status": "approved_for_local_paper_only" if plan.get("state") == "AWAITING_OPERATOR_APPROVAL" else str(plan.get("state", "unknown")).lower(),
            "plan": plan,
        }
    elif args.paper_submit:
        result = store.paper_submit(args.paper_submit, simulate_lost_response=args.simulate_lost_response)
    elif args.paper_settle:
        def load_quote(path: str) -> dict[str, Any]:
            try:
                value = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"cannot read quote JSON {path}: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"quote JSON must contain an object: {path}")
            return value

        priority_fee = estimate_priority_fee(store.settings)
        result = store.settle_paper(
            args.paper_settle,
            entry_quote=load_quote(args.entry_quote_json),
            exit_quote=load_quote(args.exit_quote_json),
            sol_usdc_quote=load_quote(args.sol_usdc_quote_json),
            priority_fee_estimate=priority_fee,
        )
    elif args.reconcile:
        result = store.reconcile(args.reconcile)
    elif args.reject:
        result = {"status": "rejected", "plan": store.reject(args.reject, args.reason)}
    else:
        raise ValueError("a REVIEW action is required")
    _json_line(result)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _make_parser()
    args = parser.parse_args(argv)
    journal = EventJournal(args.journal)
    try:
        settings = load_settings(args.config)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    store = PlanStore(journal, settings)
    try:
        if args.command == "observe":
            return _run_observe(args, journal, settings)
        if args.command == "monitor":
            return _run_monitor(args, journal, settings)
        if args.command == "scan":
            result = SignalScanner(journal, settings).scan_once(max_mints=args.max_mints)
            _json_line(result)
            return 0
        if args.command == "signals":
            if args.limit <= 0:
                raise ValueError("limit must be greater than zero")
            _json_line(dashboard_signal_payload(journal.read_events(), settings=settings, limit=args.limit))
            return 0
        if args.command == "verify":
            _json_line(journal.verify())
            return 0
        if args.command in {"DASHBOARD", "dashboard"}:
            serve_dashboard(journal, settings=settings, port=args.port)
            return 0
        if args.command == "JUPITER-QUOTE":
            _json_line(fetch_quote(args.input_mint, args.output_mint, args.amount))
            return 0
        if args.command in {"STATUS", "status"}:
            return _run_status(journal, settings, args.show_settings)
        if args.command in {"CANDIDATES", "candidates"}:
            items = store.list_candidates(args.limit)
            _json_line({"status": "ok", "count": len(items), "candidates": items, "execution_enabled": False})
            return 0
        if args.command in {"HISTORY", "history"}:
            return _run_history(journal, args.limit)
        if args.command in {"PAUSE", "pause"}:
            result = store.set_pause(not args.resume, args.reason)
            _json_line(result)
            return 0
        if args.command in {"REVIEW", "review"}:
            return _run_review(args, store)
        if args.command == "stage2-review":
            _json_line(store.run_legacy_stage2_review(args.signal_id))
            return 0
        parser.error("unknown command")
    except (JournalError, MarketDataError, JupiterQuoteError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
