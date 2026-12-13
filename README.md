# Solana Meme Desk — Stages 1–4

Local paper-only Solana market observer and review desk. Stage 1 reads public DexScreener market snapshots; stage 2 runs isolated RESEARCHER, CHALLENGER and RISK MANAGER logic; stage 3 persists plan states and exposes `STATUS`, `CANDIDATES`, `REVIEW`, `PAUSE` and `HISTORY` plus a local read-only dashboard.

**This build cannot trade.** It has no wallet, key/seed handling, signer, transaction builder, or network submission adapter. An operator approval is only for a local paper preview. `PAPER_SIMULATED` records a local paper intent, not a transaction or fill. `CONFIRMED` is reserved for independent settlement evidence and is unreachable in this build.

## Run

Requirements: Python 3.10+; standard library only.

```bash
# Observe public pools for a mint; ticker is display-only
python3 -m memedesk --journal data/events.jsonl observe \
  --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --limit 5

# Five stage-three commands (lower-case aliases also work)
python3 -m memedesk --journal data/events.jsonl STATUS --show-settings
python3 -m memedesk --journal data/events.jsonl CANDIDATES --limit 20
python3 -m memedesk --journal data/events.jsonl REVIEW --signal-id <SPOTTER_SIGNAL_ID>
python3 -m memedesk --journal data/events.jsonl REVIEW --plan-id <PLAN_ID>
python3 -m memedesk --journal data/events.jsonl PAUSE --reason "operator review"
python3 -m memedesk --journal data/events.jsonl PAUSE --resume
python3 -m memedesk --journal data/events.jsonl HISTORY --limit 20
python3 -m memedesk --journal data/events.jsonl verify

# Local read-only dashboard; open http://127.0.0.1:8765/
python3 -m memedesk --journal data/events.jsonl DASHBOARD --port 8765

# Stage 4: bounded discovery scan and read-only signal/position summary
python3 -m memedesk --config config.example.json --journal data/events.jsonl scan
python3 -m memedesk --config config.example.json --journal data/events.jsonl scan --max-mints 5
python3 -m memedesk --config config.example.json --journal data/events.jsonl signals --limit 10

# Local paper lifecycle, only for a SIZED plan; approval lasts 60 seconds
python3 -m memedesk --journal data/events.jsonl REVIEW --approve <PLAN_ID>
python3 -m memedesk --journal data/events.jsonl REVIEW --paper-submit <PLAN_ID>
python3 -m memedesk --journal data/events.jsonl REVIEW --reconcile <PLAN_ID>

# Deterministic lost-response fault injection for acceptance testing only
python3 -m memedesk --journal data/events.jsonl REVIEW \
  --paper-submit <PLAN_ID> --simulate-lost-response
```

`monitor` polls at a minimum 15-second interval; its default is 30 seconds. DexScreener's official reference documents a 300-request/minute limit for the search and pair lookup endpoints; the default interval uses four requests/minute.

## Stage 4 signal layer

`scan` samples DexScreener's latest token profiles, recent profile updates and latest/top boost feeds, then resolves Solana token pairs for a bounded set of unique mints. These discovery feeds are **not** a complete chain-wide new-pair feed. Pools must be Solana, at least 900 seconds old and show at least USD 50,000 displayed liquidity by default; both screens are configurable. Each scan journals source health, discovered/selected mints, pools received/scanned/passed, candidate count, score histogram, CHALLENGER shortlist and any observed RPC issues.

Candidates have five 0–20 modules (developer, liquidity, holders, volume, heat), with configurable weights that must total 100. The total uses a fixed 100-point denominator: unknown modules/components earn no points, and known subcomponents earn only their allocated points; scores are never renormalized. Evidence coverage is shown separately as a diagnostic and is not applied a second time to already-partial module points. Missing deployer history, verified LP lock/burn, verified holder distribution and independent-wallet/wash-trade evidence stay `unknown`. The top-ten token-account RPC result is only a lower-bound account proxy; because it cannot prove unique holders or exclude pool/escrow accounts, it is displayed as evidence but earns no holder points. DexScreener boosts are labeled promotional evidence, not organic demand.

Only a score at or above the configured 65 threshold enters the existing raw-evidence CHALLENGER and Risk Manager checks. A CHALLENGER veto always blocks. A paper position is capped at 5 USDC per entry, 10 USDC per token, and one open position; Stage 3 reservations, pause state, daily loss, balance and fee/network reserves are also respected. Entry/exit are Jupiter quote-only estimates and never transactions. Exit marks use the quoted liquidation `outAmount` with fixed 5,000 lamports plus the logged priority-fee estimate per simulated signature, converted through a fresh SOL→USDC quote; no extra 2% haircut is applied.

The exit policy is **−14% net return stop-loss** and **+20% net return take-profit**, evaluated after the estimated entry and exit fees against the entry debit. The 20% target is a paper-only gain target materially wider than the stop to reduce churn from quote noise and modeled costs; it is an explicit experiment parameter, not a performance claim. A triggered exit is journaled as a paper quote simulation, not a fill. `DASHBOARD` now reads latest scan statistics, five module scores, current paper position marks and floating P&L; it remains local/read-only and does not fetch market data itself.

Use `--config config.example.json` before the subcommand to load JSON settings. Stage 4 fields are `signal_weights`, `signal_score_threshold`, `signal_stop_loss_pct`, `signal_take_profit_pct` and `signal_max_mints_per_scan`; the CLI `--max-mints` value can lower, but not exceed, that configured per-scan cap.

## Jupiter quote-only paper settlement

`JUPITER-QUOTE` requests public Jupiter `/swap/v2/order` data without `taker`; it does not request or expose a transaction. Amounts are raw smallest units (USDC and SOL use 6 and 9 decimals respectively; token input amounts must use that token's mint decimals). Example workflow:

```bash
# Entry: use the approved USDC debit amount in raw units
python3 -m memedesk --journal /tmp/quotes/unused.jsonl JUPITER-QUOTE \
  --input-mint EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v \
  --output-mint <TOKEN_MINT> --amount 2800000 > entry.json

# Exit: use entry.json's response.outAmount as the exact raw input amount
python3 -m memedesk --journal /tmp/quotes/unused.jsonl JUPITER-QUOTE \
  --input-mint <TOKEN_MINT> \
  --output-mint EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v \
  --amount <ENTRY_OUT_AMOUNT> > exit.json

# SOL→USDC conversion quote (1 SOL), then journal the simulated result
python3 -m memedesk --journal /tmp/quotes/unused.jsonl JUPITER-QUOTE \
  --input-mint So11111111111111111111111111111111111111112 \
  --output-mint EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v \
  --amount 1000000000 > sol-usdc.json
python3 -m memedesk --journal data/events.jsonl REVIEW --paper-settle <PLAN_ID> \
  --entry-quote-json entry.json --exit-quote-json exit.json --sol-usdc-quote-json sol-usdc.json
```

The entry and exit `response.outAmount` values are used exactly as simulated quantities/proceeds; no additional 2% haircut is applied. The exit quote must consume exactly the entry `outAmount`; quotes must be fresh within the configured 30-second window, and entry debit may not exceed the approved cap. `feeBps`, `feeMint` and `platformFee` are recorded when returned but are not separately deducted: Jupiter documents `/order` platform fees as included/deducted in the quote. This quote-only model uses the returned `inAmount`/`outAmount` verbatim and does not add a second route-fee debit; missing fee metadata or a separate fee amount does not block settlement. Because no transaction is executed, post-execution wallet totals (`totalInputAmount`/`totalOutputAmount`) are unavailable; this is quote-based paper accounting, not an actual wallet-debit measurement.

The modeled round trip has two signatures (entry and exit) and charges a fixed 5,000 lamports per signature. Priority fee uses the median of valid recent `getRecentPrioritizationFees` samples (up to 150 blocks), converted from micro-lamports/CU using an explicit 200,000-CU assumption. If the RPC is unavailable or returns no usable samples, the configured 10,000 lamports/signature fallback is logged as an assumption. Both lamport costs are converted to USDC using the supplied fresh SOL→USDC quote. Net P&L is quote proceeds minus entry debit and these network/priority costs. This is a paper cost model, not a fee measurement or executed fill.

## State and safety behavior

Plans begin at `OBSERVED`, then move through `REVIEWED` to `VETOED` or `SIZED`. A sized plan can enter `AWAITING_OPERATOR_APPROVAL`, then a local-only intent is recorded as `SUBMITTING` and ends at `PAPER_SIMULATED` (no fill). The acceptance fault-injection path can reach `UNRESOLVED`; it keeps the same idempotency claim and reservation, and `REVIEW --reconcile` reads only the local journal and never retries. `REJECTED` and `EXPIRED` are terminal. `CONFIRMED` is declared but cannot be reached without an external settlement adapter, which is intentionally absent.

A plan is keyed to its SPOTTER signal and the chain/mint/pool identity, never its ticker. Repeated review is idempotent. The CHALLENGER reads raw evidence, has veto priority, and cannot be overruled by RESEARCHER. Risk sizing is accepted only when it is positive, within the requested amount, the configured per-order limit, and both risk caps; risk cannot increase size. Approval binds the plan version, mint and debit cap to a 60-second expiry and a digest. A changed or expired approval is rejected.

`PAUSE` blocks new plan progression and paper intents while public ingestion, reading and local reconciliation remain available. A bad journal or failed append stops progression and writes a local `.halt` latch beside the journal. After repairing/verifying the journal, the operator must explicitly run `PAUSE --resume` to clear the latch. The JSONL log is append-only, file-locked, fsynced and hash-chained; `verify` checks sequence numbers, previous hashes and record hashes. State transitions and pause actions are stored in the same journal. State-changing CLI operations also use a process lock to prevent duplicate concurrent claims.

## Defaults and data limits

All amounts below are paper USDC. They are conservative defaults, not live trading authorization.

| Setting | Default | Meaning / limitation |
|---|---:|---|
| Quote asset | Solana USDC mint `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v` | Configured quote asset |
| Minimum pool age | 900 seconds | SPOTTER screen |
| Minimum displayed pool liquidity | USD 50,000 | Total pool liquidity proxy only; not executable depth |
| Maximum spread | 100 bps | Not measurable from the current public feed |
| Maximum quote age | 30 seconds | Freshness policy; DexScreener response has no per-pair source update timestamp |
| Maximum price impact | 100 bps | Only checkable when a structured quote exists |
| Maximum slippage | 50 bps | Paper review cap; not an extra settlement haircut |
| Maximum order debit | 5 USDC | Per-plan cap |
| Maximum token exposure | 10 USDC | Per-token cap |
| Daily loss limit | 10 USDC | Net paper P&L after fees; UTC-day reset at 00:00 |
| Maximum open plans | 1 | Pending plans count against the limit |
| Virtual starting balance | 10 USDC | Local paper-account assumption |
| Risk-sizing fee / network reserves | 0.10 / 0.10 USDC | Buffers for risk sizing, not the actual settlement-fee calculation |
| Network fee model | 5,000 lamports/signature | Fixed assumption; two signatures per modeled round trip |
| Priority fee model | Recent-sample median × 200,000 CU | Explicit CU assumption; fallback 10,000 lamports/signature when unavailable |
| Operator approval expiry | 60 seconds | Bound to one local preview and plan version |
| Execution | Disabled | No wallet or submission adapter is present |

The public feed provides displayed liquidity, reported volume, swaps and collector retrieval time. It does not supply verified token authorities/extensions, holder distribution, executable depth, or independent entry and exit quotes. Quote checks require fresh timestamps, correct mint direction, a route, positive amounts/minimum output, size-matched exit input, price impact and implied minimum-output slippage within policy. Therefore ordinary Stage 1 observations will be vetoed or blocked until those facts are available; the desk does not fabricate them.

The dashboard API binds to `127.0.0.1` and is read-only. It refreshes its journal view every five seconds; live market data still requires `observe` or `monitor`. Balance, net P&L and win rate use complete `paper_result` / `paper_trade_result` entries only, subtract network and priority fees, exclude fixture-labeled records, and do not estimate missing outcomes. Until a paper result is journaled, the page shows the configured 10 USDC starting paper balance, 0 P&L, zero settled trades and `N/A` win rate. Role cards show the most recent journal-derived handler status, not six always-on agents.

Acceptance examples are marked `SYNTHETIC_FIXTURE_ONLY` and are not market observations. DexScreener data are public market snapshots, not executable quotes. Jupiter quotes are public read-only route estimates, not fills or guarantees. No paid service, API key, account registration or card is used. The Stage 3 acceptance suite covers copied ticker/wrong mint, thin pools, stale quotes, blocked exits, duplicate signals, veto authority, reduced sizing, expired approval, concurrent submits, lost response/restart/reconciliation, journal write failure, exact Jupiter `outAmount` settlement, absent fee metadata, no double route-fee deduction, priority-fee estimation/fallback, and dashboard net P&L.

## Tests and prior stages

```bash
python3 -m unittest discover -s tests -v
```

See `STAGE3-REPORT.md` for actual local commands and outputs, the complete test list, live quote and fee-estimator smoke results, journal validation, limits and local commit hash.
