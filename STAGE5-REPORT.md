# Solana Meme Desk Stage 5：数据层返工验收报告

**评审日期：2026-12-20**  
**结论：扫描时限与评分样本指标通过；开发者证据仅为平台报告的候选身份，holders 仍为 unknown。**

## 最终真实扫描

运行命令：

```bash
python3 -m memedesk --config config.example.json --journal data/events.jsonl scan --max-mints 30
```

本轮完整结束并写入 `signal_scan` summary，scan ID 为 `scan-ef424d9da7704c3f300f`。扫描记录时间为 **2026-12-13 08:55:35.195–08:56:25.207 UTC**，summary 计时 **50.012 秒**，含进程启动及退出的实测耗时 **50.197 秒**，低于 5 分钟上限。

| 指标 | 本轮结果 |
|---|---:|
| 发现 mint / 获得池对数据 | 89 / 89 |
| 检查池 | 89 |
| 通过池龄与流动性硬筛的池 | 32 |
| 实际评分候选 | 30 |
| 评分分布 | 0–19：7；20–39：23；40–64：0 |
| 分数范围 / 中位数 | 10–38.26 / 27 |
| 达到 65 分 | 0 |

最终评分数超过至少 5 个的要求。Developer 为 **30/30 partial、0 unknown**：每个候选均有 Pump.fun 搜索接口对**精确 mint**返回的 `creator` 字段；它只是平台报告的候选身份，不是链上确认的部署者，故没有计作 `known`。Holders 为 **30/30 unknown**。按“developer 或 holders 至少一项在过半候选上非 unknown”的计数口径，本轮通过；若要求链上确认身份，则该项仍未完成。

## Unknown 原因与根因

本轮 holders unknown 按 journal 分类为：

| 分类 | 候选数 | 具体原因 |
|---|---:|---|
| 证据不足 | 24 | 为保证扫描有界，按每轮最多 6 个候选的链上查询预算跳过；明确记录为预算跳过，不当作零 holders 或安全结论 |
| 端点拒绝 | 1 | HTTP 403 RPC error |
| 传输失败 | 5 | 2 次 RPC timeout、1 次 URLError、2 次单币时间预算耗尽 |
| 限流 / 解析失败 | 0 / 0 | 本轮没有以这两类结束的 holder 记录；相应分类由测试覆盖 |

RPC 统计另记录 **16 次** `RPC method blocked by public endpoint` 响应。Solana 官方 `getTokenLargestAccounts` 文档说明公共端点禁用该方法，并会以 `Too many requests for a specific RPC call` 返回 HTTP 429；它是方法级限制，不是普通瞬时限流，重复请求不会解决。其余 fallback 在本轮仍遇到传输错误或 403。因此 holders 不能据此还原 owner 集中度。[Solana 方法说明](https://solana.com/developers/docs/rpc/http/gettokenlargestaccounts)、[公共 RPC 限制说明](https://solana.com/rpc)。

creator 旧路径只检查最新签名页，若 mint 初始化记录早于该页就无法解析；另外，fee payer/first signer 只能作为候选线索，不能证明其为实际部署者。现已用 `before` 最多翻阅 3 页，并限制每个满页只检查最旧边界签名、短页最多检查 3 条；交易查询声明支持 version 1，并严格要求交易内的 `initializeMint` 指令 mint 与目标地址一致。测试覆盖在较旧页找到 initializer。历史 6 个失败样本没有保留逐 mint 的原始响应，故不能事后断言每一个都由同一种情况造成。本轮改以 Pump.fun exact-mint creator 字段补足候选线索；采用的 API 路径见[社区实现参考](https://github.com/nirholas/three.ws/blob/main/pump-fun-skills/coin-fees/scripts/lib/coin-api.mjs)，属于非官方实现线索，不把平台字段称为链上证据。

owner 映射代码保持保守：必须逐个解析 top token account 的 owner；缺行、数量不符或 owner account 分类证据不完整时不计算集中度。完整映射但无法证明 escrow/custodian 排除时也只允许 partial。最终扫描中 24 个候选未发起 holder 查询，另 6 个查询受 RPC 拒绝或传输失败影响，**没有足够成功的 account rows 可判定这轮的 owner 映射解析是否完整**；这不是把映射不完整误报成零集中度。可能无界等待的全量 `getProgramAccounts` holder 计数已从周期扫描路径移除。

## 扫描提速与安全边界

DexScreener token-pairs 接口支持每批最多 30 个 mint；本轮先完成发现与池龄/流动性筛选，再评分，最多对 6 个通过硬筛的候选进入链上路径。RPC 共记录 52 次逻辑调用、67 次 HTTP 尝试、17 次 failover、16 次 retry；静态缓存命中 6 次、miss 0 次。来源：[DexScreener 官方 API 参考](https://docs.dexscreener.com/api/reference)。

硬阈值未调整：池龄 **900 秒**、流动性 **$50,000**、评分门槛 **65**、止损 **−14%**、止盈 **+20%**。本轮最高分 38.26，没有信号达到交易门槛。保持纯模拟：`execution_enabled=false`、`wallet_present=false`、`signer_present=false`、`transaction_requested=false`；未签名、未发起交易，数据源为 $0 公开接口。

## 验证与交付

- `python3 -m py_compile memedesk/*.py tests/*.py`：通过。
- `python3 -m unittest discover -s tests -v`：82 项通过。
- `git diff --check`：通过。
- Journal hash-chain：134 条记录通过验证；末条 hash：`9ee1658fbdc0173816e5593886f2a22c33ba55cb3d9ef962a5248257b40a907`。
- 原有 journal 历史保留；最终 ZIP 排除 `data/events.rpc-static-cache.json` 与 `.signal.lock` 运行产物。
- 本地修改未推送远端、未部署；线上状态不因本次返工改变。
