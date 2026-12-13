# 第二阶段报告：RESEARCHER、CHALLENGER 与 RISK MANAGER

## 结论

Stage 2 已在 `/workspace/meme-desk-stage1` 完成，并继续保持纸面模拟。新增了三类相互隔离的角色处理器和 `stage2-review` 命令。真实实时 SPOTTER 信号进入完整审查；研究员给出可证伪论点和退出条件，质疑员因关键证据缺失否决，风控将最终模拟仓位设为 **0 USDC**。没有钱包、私钥/助记词、签名、真实下单、付费服务或 API key 注册。

## 真实案例

使用 DexScreener 免费公开接口对 BONK 的 Solana mint `DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263` 查询，采集响应时间为 `2026-12-12T20:13:04.416Z`（澳门时间 `2026-12-13 04:13:04.416`）。SPOTTER 输出真实信号 `spotter-629c620d00abb9a3ead3`，对应 Orca 池 `5zpyutJu9ee6jFymDGoK7F6S5Kczqtc9FomP3ueKuyA9`。这是实际市场快照，不是合成夹具；观察日志记录池总流动性 USD 181,450.03、采集器检索年龄 0.146 秒、对比基线的 m5 swaps 变化 `+1`，信号触发项为 `m5_swap_count_increase`。DexScreener 没有提供逐池 `updated_at`，所以这个时间只能证明采集时间，不能证明供应商数据的链上更新时间。

RESEARCHER 论点：m5 swaps 相对所存基线增加 1，仅支持短时活跃度延续假设，不是价格预测。失效条件为：连续两次后续五分钟快照中的 m5 swaps 不高于此前基线；报告池总流动性跌破 USD 50,000 筛选值；或价格触及 USD `0.0000017955`（记录价格下方 5%）。计划 15 分钟后到期（`2026-12-12T20:28:04Z`）。退出触发条件清晰，但卖出路由、最小可接受输出和同规模退出报价均未验证，因此退出计划明确标记为 `UNVERIFIED_EXIT_REMAINS_UNDER_REVIEW`，只允许提醒/复核。

CHALLENGER 结论为 **VETO**。身份核对通过，池龄和显示流动性筛选通过；但池 quote mint 是 Wrapped SOL，与配置的 USDC quote mint 不一致。此外缺少供应商源时间、token program、mint/freeze 权限、Token Extension/转账行为、排除池/托管地址后的持币分布，以及同规模 entry 与 exit 路由报价。总池流动性只用于筛选，不能代替可执行深度。质疑员结果只读取原始观测，研究员摘要不能覆盖否决。

RISK MANAGER 仓位计算：虚拟余额 USD 10.00 − 手续费预留 USD 0.10 − 网络费预留 USD 0.10 = 可用 USD 9.80。单笔剩余额度 USD 5.00、同 token 敞口余量 USD 10.00、当日亏损额度 USD 10.00、开放计划数 0；市场校验前风险上限为四项与请求额的最小值，即 **USD 5.00**。但质疑员否决、进出报价/价格冲击/滑点未验证，故最终 `paper_plan_size_usdc=0`，决定 `BLOCKED`。研究员不能覆盖否决，风险经理权限只能减仓或拦截。

## 可复现命令与本次实际结果

实时行情与 Stage 1 信号：

```bash
python3 -m memedesk --journal data/events.jsonl observe \
  --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --limit 5
```

本次结果：HTTP 200，收到 30 个 API 池，记录 5 个 Solana 池，创建 1 个信号、去重 0 个。审查同一已记录信号：

```bash
python3 -m memedesk --journal data/events.jsonl stage2-review \
  --signal-id spotter-629c620d00abb9a3ead3
```

本次结果：研究 `UNDER_REVIEW` → 质疑 `VETO` → 风控 `BLOCKED`，模拟计划额 USD 0.00；订单提交适配器缺席，执行保持关闭。校验日志：

```bash
python3 -m memedesk --journal data/events.jsonl verify
```

本次结果：`ok=true`、`record_count=25`、`last_sequence=25`、末尾哈希 `35b6bb336d475e6efb6d1d4110614534ad67632469206ab4091ae7df76b079aa`。

运行完整离线测试：

```bash
python3 -m unittest discover -s tests -v
```

本次结果：**13 项通过**（Stage 1 的 7 项 + Stage 2 的 6 项）；另有 `compileall` 语法检查、CLI `--help` 和 `config.example.json` 格式校验通过。Stage 2 测试覆盖完整否决案例、缺失退出报价时否决、质疑否决不可越过、余额不足缩量至 USD 2.80、开放计划上限、坏输入拒绝、日志写失败后不推进后续角色。

## 默认限额

| 参数 | 默认值 |
|---|---:|
| 最小池龄 | 900 秒 |
| 最小 quote-depth 筛选代理 | USD 50,000 池总流动性（非可执行深度） |
| 最大价差 | 100 bps |
| 最大 quote 年龄 | 30 秒（目前只能核对采集器时间） |
| 最大价格冲击 | 100 bps |
| 最大滑点 | 50 bps |
| 单笔最大扣款 | 5 USDC |
| 单 token 最大敞口 | 10 USDC |
| 日亏损上限 | 10 USDC，按 UTC 00:00 重置，记录实际亏损和费用扣款 |
| 同时开放计划数 | 1 |
| 虚拟纸面余额 | 10 USDC |
| 费用 / 网络费预留 | 每次计算各 0.10 USDC |
| 执行 | 永久关闭；无下单适配器 |

虚拟账户和预留只用于本地模拟计算，不对应真实资金或钱包。

## 阻塞点与下一步

当前阻塞是数据覆盖，而非代码或测试：Stage 1 的 DexScreener 读源没有 route quote、供应商逐池更新时间、权限/扩展或持币分布数据。只有补齐匹配 quote mint 的新鲜进场与同规模退出报价，以及可允许的免费来源所提供的权限、扩展和持仓证据后，CHALLENGER 才能重新评估；若某免费服务注册需要 API key，需先向 Alan 报告。日志或关键数据失败时保持暂停。

本次仅修改本地仓库；未配置远端、未推送。第三阶段的状态机、五个运维命令扩展和提示词列出的全套异常验收仍待后续实施。
