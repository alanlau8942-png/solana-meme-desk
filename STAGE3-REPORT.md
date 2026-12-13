# Solana meme 币模拟交易台：第三阶段报告

## 交付结论

第三阶段已实现计划状态机、`STATUS` / `CANDIDATES` / `REVIEW` / `PAUSE` / `HISTORY` 五个操作命令、故障暂停闩、幂等纸面提交/对账，以及绑定 `127.0.0.1` 的只读仪表盘。仪表盘展示余额曲线、净盈亏、胜率、六个角色的日志驱动状态和活动日志，每 5 秒刷新本地日志。

系统仍是纸面模拟：不接钱包，不处理私钥/助记词，不签名、不构建交易、不发真实交易。`PAPER_SIMULATED` 是本地意图记录，不是成交；`CONFIRMED` 不可达。CHALLENGER 否决不能被 RESEARCHER 推翻；风险经理只能缩小风险或拦截；日志校验/写入失败会暂停推进；提交状态不明时只检查日志、不重发。

## 结算口径与费用依据

- 买入和卖出模拟到手数量均直接使用 Jupiter quote-only 响应里的 `outAmount` 原值，不再施加 2% 折损。退出报价的 `inAmount` 必须等于入口 `outAmount`；报价超过 30 秒新鲜度窗口或入口金额超过批准额度时不结算。
- Jupiter 返回的 `feeBps`、`feeMint`、`platformFee` 等字段会写入结算日志。官方说明 `/order` 平台费包含在报价中并自动扣除；`feeMint` 表示费用币种。模拟结算直接使用报价 `inAmount`/`outAmount` 原值，不再另扣一笔路由费；报价缺少费用元数据或独立费用金额也不会阻止结算。日志记下费用字段是否存在、报价金额是否原样使用以及是否重复扣费。由于此流程只读取 quote、不执行交易，执行后的 `totalInputAmount`/`totalOutputAmount`（实际钱包收支）不可得，尤其不能据此核对输入币种收取的平台费；报告的是报价口径纸面损益，不是实际钱包扣款。[Jupiter Swap API](https://developers.jup.ag/docs/swap) · [Order / Execute 字段与费用说明](https://developers.jup.ag/docs/swap/order-and-execute)
- 按任务要求，每个模拟签名固定扣 5,000 lamports；一进一出按两次签名计，共 10,000 lamports。Jupiter quote-only 响应的签名费字段不是实际交易费用；模型仍按指定的固定值扣除。
- 优先费从 Solana `getRecentPrioritizationFees` 读取。RPC 返回的是 micro-lamports/CU，而非每笔交易 lamports；程序取返回样本的中位数，按 200,000 CU 的明示假设换算为每签名 lamports。RPC 不可用或无有效样本时使用每签名 10,000 lamports 的固定假设，并在结算日志中记录回退原因。[Solana RPC 方法](https://solana.com/developers/docs/rpc/http/getrecentprioritizationfees) · [Solana 费用结构](https://solana.com/developers/docs/core/fees/fee-structure)
- 网络费与优先费按 SOL→USDC 的新鲜 Jupiter quote-only 报价换算。净盈亏 = 卖出报价 `outAmount` − 买入报价 `inAmount` − 网络费 − 优先费；日亏损上限同样按费用后的净损益累计，费用拆项另记但不重复扣限额。

上述都是纸面成本模型，不代表真实链上执行、实际签名费或成交结果。

## 实际命令与输出

### Jupiter quote-only 实测

不提供 `taker`、不使用 API key、不请求交易数据，执行了一次 SOL→USDC 只读烟雾测试：

```bash
python3 -m memedesk --journal /tmp/meme-desk-jupiter-smoke.jsonl JUPITER-QUOTE \
  --input-mint So11111111111111111111111111111111111111112 \
  --output-mint EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v \
  --amount 1000000000
```

实测摘要：HTTP 200；1 SOL 报价 `outAmount=57575725`（57.575725 USDC）；`feeBps=2`、`feeMint` 和 `platformFee` 字段存在；`prioritizationFeeLamports=0`、`signatureFeeLamports=0`；`taker=null`、`transaction=null`。这是 2026-12-12T20:33:50Z 的报价快照，不是成交，也不保证后续价格。

### 优先费 RPC 实测

```bash
python3 - <<'PY'
import json
from memedesk.fees import estimate_priority_fee
print(json.dumps(estimate_priority_fee(), sort_keys=True))
PY
```

结果：RPC 返回 150 条有效样本；中位数为 `0.0 micro-lamports/CU`，按 200,000 CU 假设换算为 `0 lamports/signature`；本次 RPC 可用，未使用 10,000 lamports 回退值。这是全局近期样本的中位数快照，不是特定路由保证值。

### CLI 结算端到端实测

在临时目录用明确标记为 `SYNTHETIC_FIXTURE_ONLY` 的报价 JSON，运行了 `REVIEW --paper-settle <PLAN_ID> --entry-quote-json entry.json --exit-quote-json exit.json --sol-usdc-quote-json sol.json`。CLI 成功返回 `paper_settled_no_real_fill`；日志记录入口 2.8 USDC、入口 token `outAmount=100000` 原样入账、退出 2.9 USDC、两次签名共 10,000 lamports、优先费样本估值 0、SOL→USDC 夹具价 100 USDC/SOL，网络费 0.001 USDC、费用合计 0.001 USDC、毛盈亏 0.1 USDC、净盈亏 0.099 USDC。记录 `execution_enabled=false`、`real_fill_recorded=false`，并标记为合成夹具；未写入仓库原始日志。

该临时日志 `verify` 输出：`ok=true`、`record_count=9`、`last_sequence=9`。完整 CLI 结果包含在运行输出中，核心费用字段均落入 `paper_result` 哈希链记录。

### 阶段三命令与仪表盘

此前在仓库日志的临时副本中实测 `STATUS --show-settings`、`CANDIDATES --limit 2`、`REVIEW --signal-id ...`、`PAUSE` 暂停/恢复、`HISTORY --limit 5` 和 `verify`。候选的显示 ticker 仅作标签；新鲜度超限、缺少 mint/权限/扩展/持仓证据、quote mint 不符及缺少入场/等量退出报价的行情候选被 CHALLENGER 否决，计划为 `VETOED`、风险额度 0 USDC。临时演示副本追加后 `verify` 为 34 条记录、哈希链有效。

使用随机空闲端口做了本机 HTTP 验证：`GET /` 返回 200；`GET /api/dashboard` 返回 200，余额 10 USDC、净盈亏 0、胜率 `null`、6 个角色、日志完整性 `true`、刷新间隔 5 秒；`POST /api/dashboard` 返回 405。固定端口曾被占用，随机端口验证通过。首页只读，服务绑定 `127.0.0.1`。

## 全套测试与静态检查

实际执行：

```bash
python3 -m compileall -q memedesk tests
python3 -m unittest discover -s tests -v
python3 -m json.tool config.example.json
node --check /tmp/meme-desk-dashboard-final.js
git diff --check
```

最终结果：**40 项测试全部通过**（`Ran 40 tests in 0.202s — OK`）；Python 编译、示例 JSON、仪表盘内嵌 JavaScript 语法和 diff 空白检查均通过。测试覆盖计划状态机与否决/减仓、重复信号、过期批准、并发提交、丢响应与不重发、暂停闩与日志失败、同名假币/薄池/过期报价/退出受阻，以及 Jupiter 结算费用、净日亏损与仪表盘净盈亏。

<details>
<summary>查看 40 项测试名称</summary>

- `test_complete_ledger_results_include_fees_in_balance_and_win_rate`
- `test_empty_journal_shows_starting_balance_zero_pnl_and_no_win_rate`
- `test_synthetic_fixture_result_is_excluded_from_performance`
- `test_median_micro_lamports_per_cu_is_converted_with_explicit_compute_assumption`
- `test_no_usable_samples_uses_fixed_assumption_and_marks_it`
- `test_rpc_failure_uses_and_marks_configured_fallback`
- `test_zero_recent_fee_sample_is_a_valid_rpc_estimate`
- `test_append_chain_verifies_and_sequences`
- `test_sensitive_payload_fields_are_rejected`
- `test_tampered_journal_is_rejected`
- `test_execution_cannot_be_enabled_in_stage_one`
- `test_first_snapshot_has_no_baseline_second_creates_signal_third_deduplicates`
- `test_same_ticker_different_mint_is_not_same_instrument`
- `test_thin_pool_does_not_create_signal`
- `test_challenger_checks_raw_evidence_and_vetoes_missing_exit`
- `test_daily_loss_limit_uses_net_pnl_and_does_not_double_count_fees`
- `test_full_case_vetoes_missing_facts_and_risk_size_is_zero`
- `test_invalid_risk_inputs_are_rejected`
- `test_journal_failure_stops_before_later_roles`
- `test_risk_reduces_size_to_balance_after_reserves`
- `test_veto_and_open_plan_limit_always_force_zero_size`
- `test_exit_input_must_match_jupiter_entry_out_amount_exactly`
- `test_jupiter_out_amount_is_used_verbatim_and_fees_are_not_double_charged`
- `test_stale_entry_jupiter_quote_is_rejected_before_settlement`
- `test_crash_after_durable_submit_claim_reconciles_without_retry`
- `test_expired_local_approval_is_never_submitted`
- `test_fixture_plan_does_not_claim_a_real_fill_or_confirmation`
- `test_journal_failure_blocks_approval_transition`
- `test_lost_response_restarts_as_same_unresolved_claim_without_retry`
- `test_pause_blocks_new_plan_approval_and_resume_is_audited`
- `test_repeated_signal_is_idempotent_and_veto_cannot_be_approved`
- `test_risk_ledger_releases_finished_plan_but_keeps_unresolved_reservation`
- `test_risk_manager_reduced_size_is_preserved_in_preview`
- `test_two_concurrent_paper_submits_create_one_claim`
- `test_blocked_exit_route_is_vetoed_even_with_a_displayed_price`
- `test_complete_fresh_synthetic_quotes_pass_all_challenger_checks`
- `test_high_displayed_liquidity_without_executable_quotes_is_vetoed`
- `test_quote_minimum_output_cannot_exceed_slippage_cap`
- `test_same_ticker_wrong_mint_is_vetoed_by_identity_not_label`
- `test_stale_entry_quote_is_rejected`

</details>

## 默认限额

| 参数 | 默认值 | 说明 |
|---|---:|---|
| 最小池龄 | 900 秒 | SPOTTER 屏选 |
| 最小显示池流动性 | 50,000 USD | 总池流动性代理，不是可执行深度 |
| 最大点差 | 100 bps | 当前公开行情源无法测量 |
| 最大报价年龄 | 30 秒 | 新鲜度窗口 |
| 最大价格冲击 | 100 bps | 仅有结构化报价时可检查 |
| 最大滑点 | 50 bps | 审核上限；不是额外结算折损 |
| 单笔最大扣款 | 5 USDC | 单计划限额 |
| 单币最大敞口 | 10 USDC | 风险经理不得增仓 |
| 日亏损上限 | 10 USDC | 按扣费后净损益计算；UTC 日切 |
| 最大未结计划 | 1 | 待处理计划占用名额 |
| 虚拟起始余额 | 10 USDC | 纸面账户假设 |
| 风控费用/网络预留 | 各 0.10 USDC | 风控 sizing 缓冲，不是结算实际扣费 |
| 固定网络费 | 5,000 lamports/签名 | 单次往返按两次签名 |
| 优先费换算 | 中位数 × 假设 200,000 CU | RPC 不可用时 10,000 lamports/签名固定假设 |
| 操作批准期限 | 60 秒 | 绑定计划版本与批准额度 |
| 执行 | 禁用 | 无钱包或提交器 |

## 日志校验、数据限制与仓库状态

仓库原始 `data/events.jsonl` 未修改，SHA-256 仍为 `c60a31a4236b6cd431cfcbe8d29458c800f2f0e8882787a16d7dad092b40fa01`。对原日志运行 `verify`：`ok=true`、`record_count=25`、`last_sequence=25`、末哈希 `35b6bb336d475e6efb6d1d4110614534ad67632469206ab4091ae7df76b079aa`。临时命令演示和结算均使用另一个临时日志。

公开 DexScreener 快照提供显示流动性、交易量、swap 和采集时间，不提供可执行深度、可靠的逐池更新时间、权限/扩展、持仓分布或和最终计划金额匹配的独立入场/退出报价。Jupiter quote-only 数据也是时间点路由估算，不是执行承诺。Solana 全局近期优先费样本不绑定具体交易账户；200,000 CU 和离线回退值是模型假设。夹具结果被标为 `SYNTHETIC_FIXTURE_ONLY` 并从仪表盘绩效统计排除；缺失结算结果不按 0 估算。

本地 `git remote -v` 为空，没有配置远端，也没有推送。提交 hash 随交付消息提供。没有使用付费服务、注册账户或绑定卡；Jupiter quote-only 实测无需 API key。
