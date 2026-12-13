# Stage 4 信号层交付报告

## 结果摘要

Stage 4 已完成：DexScreener 公共发现源扫描、五模块评分、严格证据门控、单仓位纸面风控与止盈止损、只读看板、测试和本地 journal 记录均已接入。交易功能仍为纯模拟：无钱包、私钥、签名或真实下单器。

本轮真实扫描发现 57 个不同 mint，按 12 个上限取样；收到 64 个池数据，28 个池进入有效 mint 方向的龄期/流动性筛选，1 个通过并获评分 26.91/100。65 分门槛、CHALLENGER 及后续风控均未放行，本轮没有入围候选、没有纸面开仓，也没有请求 Jupiter 开仓/平仓报价。

## 实际扫描

执行时间为 2026-12-13 07:27:05–07:27:42 UTC（约 37 秒），扫描 ID：`scan-30d7dac25461c8463249`。四个公开发现端点全部返回 HTTP 200：最新 profile、近期 profile 更新、最新 boosts、top boosts。源返回的 Solana 条目数依次为 24、22、22、18；它们有重复，合并去重后发现 57 个 mint。

| 指标 | 实测 |
|---|---:|
| 发现 mint / 选取 / 超出采样上限 | 57 / 12 / 45 |
| 收到池数据 / 扫描池数 | 64 / 28 |
| 龄期与显示流动性筛选通过 | 1 |
| 获评分候选 | 1 |
| 评分中位数（仅一枚） | 26.91 |
| 达到 65 分 | 0 |
| CHALLENGER 通过 / 入围 / 开立纸面仓 | 0 / 0 / 0 |

分数分布：0–19 分 0 枚；20–39 分 1 枚；40–54、55–64、65–74、75–84、85–100 分各 0 枚。唯一获评分候选显示代号 `CBUCKS`，五项为：developer unknown（0 分贡献）、liquidity 8/20、holders unknown（0 分贡献）、volume 8.91/20、heat 10/20，总分 26.91；已知权重覆盖诊断为 43%。Boost 只作为推广信号，不等同自然关注度。

筛选统计中有 20 个池的报告流动性低于 50,000 美元，7 个池流动性未知，36 个池里发现的 mint 位于 quote token 一侧（方向不用于该 mint 的评分）。这些类别是池级筛选原因，不代表独立 mint 数。

Solana 只读 RPC 有 1 次 HTTP 429 限流；相关链上证据留为 unknown。账户级 top-10 结果即使可用，也只是 token account 下限，不能证明独立持有人或排除池/托管地址，因此不计入 holders 分数。DexScreener 的发现 feed 是有界候选样本，不是覆盖全链的新池目录；页面上的总流动性也不是可执行交易深度。

本轮没有候选达到 65 分，因此未触发 CHALLENGER/风控开仓流程、未请求 Jupiter 交易报价，也未发生模拟签名费用计算。扫描命令会向 journal 追加新记录；实时市场变化意味着重复运行不会得到相同候选或分数。

## 评分、风控与退出

五个模块各自为 0–20 分，默认权重均为 20%，权重可配置且须合计 100。总分使用固定 100 分分母：未知项不获分，已有子项按其分配得分；覆盖率仅作诊断，不通过重新归一化抬高总分。缺少可靠部署者历史、已验证 LP 锁仓/销毁、排除池与托管地址的持仓分布、独立买家及洗量证据时，相关字段保持 unknown。

达到可配置的 65 分后才会进入现有 CHALLENGER 原始证据检查；任一否决都阻止开仓。纸面风险继续沿用已有日损、余额、暂停及 Stage 3 计划占用约束，单笔最多 5 USDC、单币敞口最多 10 USDC、同时最多一个模拟仓。

止损设为 **净收益率 −14%**，止盈设为 **净收益率 +20%**；按入场扣款、估算入场/退出费用后的净值触发。+20% 目标刻意宽于 −14% 止损，以减少报价噪声和模型费用造成的频繁退出；这是纸面实验参数，不是收益承诺。

开/平仓结算使用 Jupiter quote-only 返回的 `outAmount`，不再额外扣 2% 折损。费用模型为每个模拟签名 5,000 lamports 基础网络费；优先费采用近期 `getRecentPrioritizationFees` 样本中位数，并按 200,000 CU 假设换算；无有效样本时使用并记录 10,000 lamports/签名的回退假设。报价、优先费和费用换算只用于模拟，绝不签名或广播交易。

## 看板与日志

本地看板新增最近扫描统计、近期候选的五项得分、当前纸面仓位和浮动盈亏，仍只读并绑定本机。HTTP GET 返回 200，变更类 POST 返回 405；内嵌 JavaScript 通过 Node 语法检查。`signals` CLI 可读取最近扫描和评分候选，本轮输出为零仓位、零浮动盈亏，且 `execution_enabled=false`。

`data/events.jsonl` 现有 27 条记录。Stage 1–3 原有 25 条与旧交付包中的 `ledger.json` 逐条相同；新增两条为本轮 `signal_score` 与 `signal_scan`。journal 哈希链校验通过，最后序号 27、最后哈希 `b7446c893c194d57fb68eae9b6f314bede144d3dc034e2678cb470a4ec3cf01c`。

## 测试结果

最终完整测试命令：

```bash
python3 -m py_compile memedesk/*.py tests/*.py
python3 -m json.tool config.example.json >/dev/null
python3 -m unittest discover -s tests -v
git diff --check
```

结果：**52 项测试全部通过**（原 Stage 1–3 的 40 项均通过，Stage 4 有 12 项）；测试末尾输出 `Ran 52 tests in 0.174s`、`OK`。新增覆盖五模块评分边界、可配置权重及固定分母、unknown 证据、−14% 止损、+20% 止盈、单仓限制、池龄/流动性门槛、扫描上限、journal 计数、看板及纯纸面报价开仓闭环。

看板 JavaScript 语法检查可复现如下：

```bash
python3 - <<'PY'
from pathlib import Path
import re
html = Path('dashboard/index.html').read_text()
scripts = re.findall(r'<script\b[^>]*>(.*?)</script\s*>', html, re.I | re.S)
Path('/tmp/stage4-dashboard.js').write_text('\n'.join(scripts))
PY
node --check /tmp/stage4-dashboard.js
```

## 本地复现

在项目根目录执行：

```bash
# 验证 27 条记录的哈希链
python3 -m memedesk --config config.example.json --journal data/events.jsonl verify

# 查看最近扫描与最多 10 个评分候选
python3 -m memedesk --config config.example.json --journal data/events.jsonl signals --limit 10

# 再执行一轮最多 12 个 mint 的实时发现扫描（会向 journal 追加记录）
python3 -m memedesk --config config.example.json --journal data/events.jsonl scan --max-mints 12

# 启动仅本机可访问的只读看板
python3 -m memedesk --config config.example.json --journal data/events.jsonl dashboard --port 8765
```

发现端点与筛选 API 参考：[DexScreener API Reference](https://docs.dexscreener.com/api/reference)。Solana 只读账户接口参考：[getTokenLargestAccounts](https://solana.com/docs/rpc/http/gettokenlargestaccounts)。Jupiter quote-only 的约束与旧阶段交易模拟说明见项目 README。

评审日期：**2026-12-20**。本地 HEAD 仍为 `cf187dd946a3632520a8078dd46ed7468b102b14`，仓库没有配置 Git remote；未推送或改动远端，后续由 Alan 自行推送。
