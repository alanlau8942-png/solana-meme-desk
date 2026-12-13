# 第一阶段报告：Solana Meme Desk（模拟盘）

## 结论

第一阶段已在本地完成：DexScreener 免费公开池数据接入、哈希链保护的 append-only JSONL 事件日志，以及按跨快照变化发出观察信号的 SPOTTER。没有接入钱包、私钥、助记词、签名或交易提交器；`execution_enabled=false`，本阶段没有订单。

## 真实池观测

通过 DexScreener 的 mint 定向池查询取得 HTTP 200 响应。本次拉取时间是 **2026-12-12 20:06:35.080 UTC**（澳门时间 2026-12-13 04:06:35.080）。接口返回 30 个该 mint 的池，SPOTTER 将流动性最高的 5 个 Solana 池追加到日志。首条真实记录如下：

| 字段 | 值 |
|---|---|
| 来源 | DexScreener public API |
| 链 | Solana |
| mint | `DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263`（BONK） |
| 池地址 | `5zpyutJu9ee6jFymDGoK7F6S5Kczqtc9FomP3ueKuyA9`（Orca） |
| quote mint | `So11111111111111111111111111111111111111112`（Wrapped SOL） |
| 观测时间 | `2026-12-12T20:06:35.080Z`（采集器收到响应的时间） |
| 当时报告的池总流动性 | USD 181,414.57 |
| 当时报告的 m5 成交量 | USD 73.33 |
| 事件日志 | sequence 1；event ID `30377d1f-8438-4631-bdd3-f3093d7c476a` |

本地事件文件 `data/events.jsonl` 保存原始标准化字段和记录哈希。DexScreener 此响应没有提供逐池 `updated_at`，因此上表时间是**采集器响应时间**，不是供应商宣称的链上更新时间。来源：[DexScreener API Reference](https://docs.dexscreener.com/api/reference)；实际请求：[Solana BONK mint 池查询](https://api.dexscreener.com/token-pairs/v1/solana/DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263)。该接口无需 API key 或注册；官方文档为查询端点标注每分钟 300 次限制。

## 实际运行与验收

运行一次真实观测：

```bash
python3 -m memedesk --journal data/events.jsonl observe --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --limit 5
```

实际结果：`HTTP 200`、`api_pairs_received=30`、`solana_pools_observed=5`、首轮 `baseline_available=false`、`signals_created=0`。首轮没有历史基线，所以没有把池快照伪装成变化信号。

用 15 秒间隔执行两轮：

```bash
python3 -m memedesk --journal data/events.jsonl monitor --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --limit 5 --interval-seconds 15 --iterations 2
```

两轮都返回 `HTTP 200`，每轮记录 5 个池；基线均为 `available=true`。窗口内选定池数据没有跨过触发阈值，实际结果为 `signals_created=0`、`signals_deduplicated=0`。因此本次没有实时候选信号；变化信号及重复去重由明确标注为合成夹具的离线测试覆盖。

事件日志校验：

```bash
python3 -m memedesk --journal data/events.jsonl verify
```

实际结果：`ok=true`、`record_count=15`、`last_sequence=15`；末尾哈希 `8a883bd19bbc8ab3982e0cc065dfced614f82fa6b9be7e1b6feab4b97066f723`。全部记录均为市场观测；日志读写错误、断行或哈希/序号不一致都会阻断后续处理。离线命令 `python3 -m unittest discover -s tests -v` 实际运行 **7 项测试，全部通过**；覆盖日志顺序/哈希链、篡改检测、敏感字段拒绝、无基线行为、变化触发、相同快照去重、同 ticker 不同 mint 隔离、薄池过滤及执行开关锁定。代码无钱包签名或交易提交接口引用。

## 本阶段使用的模拟盘默认值

这些是保守的模拟配置；第一阶段只用于观察筛选，不启用下单。`min_quote_depth_usd` 当前以 DexScreener 的**池总 USD 流动性**作代理，不能等同可执行 quote 深度。

| 限额 | 默认值 |
|---|---:|
| Quote asset（未来模拟计划） | Solana USDC mint `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v` |
| 池白名单 / mint 观察名单 | 空 / 空 |
| 最小池龄 | 900 秒（15 分钟） |
| 最小深度代理 | USD 50,000 池总流动性 |
| 最大价差 | 100 bps（1.00%；当前源无法测量） |
| 最大 quote 年龄 | 30 秒（数据源更新时间不可得） |
| 最大价格冲击 | 100 bps（1.00%；当前源无法测量） |
| 最大滑点 | 50 bps（0.50%） |
| 单笔最大扣款 | 5 USDC |
| 单 token 最大敞口 | 10 USDC |
| 日亏损上限 | 10 USDC |
| 同时开放计划数 | 1 |
| SPOTTER 变化阈值 | m5 swaps 增加至少 1；或 m5 成交量增加至少 USD 100；或池流动性变化至少 ±20%；或供应商 m5 价格变化达到 ±5% |
| 执行 | `execution_enabled=false`；订单预览开关为 true；本阶段没有下单实现 |

当前真实观测池的 quote 是 Wrapped SOL；USDC 默认值只是后续模拟计划的预设，不代表这条池观测已建立 USDC 交易计划。

## 限制与阻塞

1. DexScreener 池快照没有链上交易/事件 ID。当前信号去重是基于链、mint、池地址及指标快照的指纹，不是链上事件 ID 去重；需要事件级去重时，须补充免费链上事件来源并验证其频率限制。若免费服务需要 API key，按任务要求先向 Alan 报告再注册。
2. 当前数据源没有逐池更新时间；价差、可执行深度、路由价格和价格冲击也不能从此接口确认。相关数值目前是后续模拟风控配置，不是已验证的市场报价。
3. 工作区未发现合适的模拟盘仓库；其他已有仓库用途不符或有未提交修改。本项目在 `/workspace/meme-desk-stage1` 建为独立本地 Git 仓库，未配置远端、未创建或推送 GitHub/Gitee 仓库。发布前需 Alan 提供目标远端，或明确授权新建仓库并说明公开/私有可见性。
4. 本地文件日志具备追加接口、互斥锁、fsync 和可检测的哈希链；当前没有外部签名/远端备份，因此它不是防止拥有本机文件权限者重写日志的独立不可抵赖存储。

## 下一步

待确认远端仓库及可见性后，再发布代码。第二阶段可在当前只读观察基础上，新增 RESEARCHER、CHALLENGER（否决优先）、RISK MANAGER 和只生成模拟订单预览的 ORDER OPERATOR；期间继续不连接钱包、不签名、不提交真实交易。
