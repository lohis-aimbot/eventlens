<p align="center">
  <img src="docs/assets/eventlens-banner.svg" alt="EventLens — 从宏观事件到可审计的日内决策" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/lohis-aimbot/eventlens/actions/workflows/tests.yml"><img src="https://github.com/lohis-aimbot/eventlens/actions/workflows/tests.yml/badge.svg?branch=main" alt="CI Checks" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-4D6BFE?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Tests-202_Passing-10b981?style=flat-square" alt="202 项测试通过" />
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/"><img src="https://img.shields.io/badge/实时看板-Live_PWA-2563eb?style=flat-square" alt="在线实时看板" /></a>
  <a href="https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb"><img src="https://colab.research.google.com/assets/colab-badge.svg" alt="Open In Colab" /></a>
  <img src="https://img.shields.io/badge/云端实跑-EUR%2FUSD_Strategy_v5.4-2563eb?style=flat-square" alt="云端实跑 EUR/USD Strategy v5.4" />
  <img src="https://img.shields.io/badge/Execution-Demo_Only_Locked-0f172a?style=flat-square" alt="实盘物理阻断" />
</p>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/"><strong>在线实时看板 ↗</strong></a> &nbsp;·&nbsp;
  <a href="docs/blueprint-v3-multi-asset_CN.md"><strong>多品种小资金蓝图 v3</strong></a> &nbsp;·&nbsp;
  <a href="docs/research/2026-12-multi-asset-small-account-benchmark.md">2年基准评测</a> &nbsp;·&nbsp;
  <a href="docs/blueprint-v2_CN.md">研究蓝图 v2</a> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/">项目可视化概览 ↗</a>
</p>

<p align="center">
  <a href="#1-项目简介">项目简介</a> ·
  <a href="#2-系统架构与安全边界">系统架构</a> ·
  <a href="#3-实测评估与法医复盘">实测评估</a> ·
  <a href="#4-多品种小资金架构蓝图-v3">蓝图 v3</a> ·
  <a href="#5-在线双语实时看板">实时看板</a> ·
  <a href="#6-快速上手与复现验证">快速上手</a> ·
  <a href="#7-仓库结构与文档索引">仓库索引</a>
</p>

---

## 最新进展与研究日志

- **`[2026/12/18–22]`** **纯 `EUR/USD` 云端自动打擂晋升 `v5.0 → v5.4` + 全阶段实盘战绩结算（截至 `12/22`）**：
  - **自动进化真实打擂晋升**：`12/18 22:07 UTC` 云端 `Meta-Optimizer` 凭反缩头乌龟评分显著改善（`-3.828 → -1.938`、合格机会捕获率 `66.7%`）将线上策略无感热更新至 **`Strategy v5.4`**（参数：`SL 13p / TP 25p / +11p 激活移动止盈回撤 5.5p / 持仓上限 4.5h / 5m 追单 5.0p / 4h 逆势 36p`，单笔风险 `2.0%`，日熔断 `$8`）。
  - **纯 `EUR/USD v5.x` 前向正期望验证（`11/30–12/18`）**：`16` 笔闭环 **`10 胜 6 负`（胜率 `62.5%`）、净盈亏 `+$9.78`、利润因子 `PF 1.67`**（剔除 `12/16` 被 `USD/JPY` 熔断连坐强平的 `-$0.64` 后为 **`15` 笔 `10 胜 5 负`、`66.7%` 胜率、`+$10.42`、`PF 1.74`**）；`12/16` 停用多品种后，纯欧元 `12/17–12/18` 运行 `3` 笔（含欧央行拉加德讲话 `+12.7p / +$2.42` 移动止盈锁利与 `2` 笔 `14p` 硬止损），`12/21–12/22` 圣诞清淡周评估 `8` 条新闻全员克制空仓（当前净值 `$161.22`，累计接收 `4,280` 条快讯，过滤掉 `77.9%` 噪音）。
- **`[2026/12/16]`** **回归专注单品种 `EUR/USD Strategy v5.0` + 精简单页 K 线看板 + 云端存储自动化治理**（`0167605` → `6f01a3e`，**`202/202` 测试通过**）：
  - **多品种实盘首秀法医复盘与果断停用**：`EUR/USD Strategy v5.0` 自 12 月 4 日至 12 月 16 日中午连续斩获 **6 连胜**（净值推升至 `$178.36`）；但 12 月 16 日 `14:53–15:06 UTC` 美国 PMI 后，多品种外挂 `MultiAssetV3Orchestrator` 上线以来首次触发下单即暴露 3 项实盘缺陷（`USD/JPY` 6.8p 窄 ATR 止损反推出 `0.18` 手单笔亏 `-$8.75` 直接击穿 `$8` 日熔断、`NAS100` 未同步券商成交后真实止损 35 秒误平亏 `-$4.29`、连带强平 `EUR/USD` 多单 `-$0.64`）。经法医复盘后已决定**停止云端多品种实跑**，关闭 `--enable-v3-multi-asset` 并将 `.NET 6` 桥接切回单品种 `EURUSD`（`v3_enabled=false`），全面聚焦经多轮实盘打磨的 **`EUR/USD Strategy v5.0`**（保留 `14:00 NY` FOMC 白名单、2% 单笔硬风控与每日 `$8` 熔断）。
  - **单页复盘看板与专属 K 线图**：重构 `docs/dashboard/index.html` 为精简单页看板，支持按日分组查看成交、盈亏筛选、点击柱状图聚焦单日交易、每笔成交交互式 `M5/M1` K 线图（含入场/出场/止损/止盈标注与 `MFE/MAE`）以及折叠式自动进化与重点决策抽屉；解耦耗时 `export-research` 解决看板同步超时，并新增 `04:15 UTC` 云端 SQLite 滚动清理与 `git gc` 定时任务（分批 `10k` 行清理，消除 `database is locked`，云端磁盘稳定在 `39%`）。
- **`[2026/12/14]`** **多品种架构蓝图 v3（M1–M3）上线比利时云端 Demo 主机测试（`eventlens-demo-01`，账户 `#5298703`）**（`fb2f402` → `18a4e6c`）：完成 `.NET 6` 多品种桥接编译、`MultiAssetV3Orchestrator` 上线、云端生效 `14:00 NY` (`late_ny`) FOMC 白名单、排除非外汇综述误触发进化回滚、根治线上遗留 `runtime_reviews.dedup_key` 死循环阻塞，并安全压缩 `observer.sqlite`（`15.8 GB → 379 MB`，根分区 `97% → 44%`）。（多品种调度模块已于 `12/16` 首单复盘后在云端关闭，保留上述所有主干热修复。）
- **`[2026/12/08]`** 发布 **[多品种小资金演进与工程蓝图 v3](docs/blueprint-v3-multi-asset_CN.md)**（[English](docs/blueprint-v3-multi-asset.md)）与 **[2 年 7 品种基准评测报告](docs/research/2026-12-multi-asset-small-account-benchmark.md)**：基于 7 品种 2 年真实 Pepperstone M5 数据（`2025-01` → `2026-12`，共 **`1,043,423`** 根），证实 `XAUUSD` `09:30–09:45 NY 15m-ORB`（`319` 笔/`165` 笔每年，`+73.9R`，`PF 1.40`）与 `NAS100` / `USDJPY` / `EURUSD` 宏观引擎日收益近零相关（`r = -0.004..-0.034`）；证伪淘汰 `BTCUSD`（`-1.6R..-8.0R`）、`SpotCrude`（`30.4%` 点差摩擦，`-5.6R..-16.4R`）与 `XAGUSD`（最小保证金 `112.74 USD` 占 69% 资金）；并针对 **`160 USD` Demo → `125 USD` 实盘** 锁定 **三阶段自动资金阶梯**（`220 USD` 以下锁定黄金、先跑细颗粒度宏观三件套，突破 `220 USD` 自动解锁黄金，2026 高波冷启动实现 `125 USD → 262.8 USD`、2 年跑至 `955.8 USD`）。
- **`[2026/12/07]`** 完成 `EUR/USD` 2 年 **`233/233` 条去时间泄露 `gemini-4-hydrogen` 盲测**（`thinkingLevel="low"`，`0` 报错，`142 SKIP / 46 SHORT / 45 LONG`）：Gemini 4 语义过滤 + `-35%` 回踩入场配合 Qullamaggie `1.5×ATR` 动态止损与 `M15 10 EMA` 出场将 `PF` 推升至 **`1.39`（`QM_Split10E`，胜率 `60.0%`）–`1.55`（`QM_Full10E`，`+9.75R`）**，最大回撤较纯机械入场骤降 **`66%`**（`12.74R → 4.37R`）；证伪 `EUR/USD` `5m-ORB`、小样本机器学习筛选与连胜加倍反马丁；同时定位到云端 [`risk.py`](src/eventlens/trading/risk.py#L223-L227) 将 `allowed_entry_sessions` 写死为 `("london", "overlap")`，意外拦截了 `100%` 的 `14:00 NY` (`late_ny`) FOMC 决议（占回测总利润的 `69%–82%`）。
- **`[2026/12/05]`** 发布线上热修复 `b6a4e69` 并部署至 `eventlens-demo-01`：根治 `12h` 报价文件轮转导致的观察线冻结、修正复盘延迟时间戳归因、保护去重重试逻辑并清理 `evolution.sqlite` 误判 NFP 踏空回滚（`188/188` 测试通过）。
- **`[2026/12/01]`** 根治 `observer.sqlite` 全表慢查询卡死主循环（`11.3s → < 10ms`）并加固半开连接快速断流恢复：重写 `src/eventlens/observer.py` 中的 `evaluate_observer_stream_health`，采用递归 CTE 索引跳跃扫描、`observer_sightings` 关联及 B-Tree 仅索引计数（新增 `idx_observer_polls_health`、`provider` 按需过滤及 `WAL` `synchronous=NORMAL`）；在 `src/eventlens/runtime.py` 中将 `source_health_provider` 下放至 `asyncio.to_thread` 线程池并在快照 `post_market` **之前** 执行，彻底杜绝健康检查把新鲜盘口拖成 `stale_market_quote`；同步为 `libtcpkeepalive.so` 注入 `TCP_USER_TIMEOUT = 25000` 并收紧 `15s/5s/3` 探活。期间云端自动进化完成首次真实打擂晋升（**`v5.0` → `v5.1`**，捕获率 `42.9%`）并斩获 `v5.1` 首笔实盘盈利（`+5.6p` / `+1.00 USD`）。
- **`[2026/11/30]`** 加固云端 `24×5` 并发与桥接稳定性：全库统一开启 SQLite `WAL` 模式与 `busy_timeout=15000`（`QuoteStore` 启用 `synchronous=NORMAL` 消除刷盘阻塞），优化 `evolve-tick` 在无新成熟事件时惰性跳过 21 天全表行情扫描，为看板导出脚本增加 `flock` 互斥锁及 `IOSchedulingClass=idle` 后台 I/O 降权，为 `cTrader CLI` 容器注入 `LD_PRELOAD` 内核态 TCP Keepalive（`libtcpkeepalive.so`, `25s/10s/4`）并对齐 `MTU=1460`，同时在看门狗与 `EventLensCliBridge.cs` 中豁免纽约 `16:55–17:15` 日切停盘窗口（`MaxIdleTickSeconds=1200`）。
- **`[2026/11/27]`** 上线 **Auto-Evolution 自动进化与反缩头乌龟奖惩引擎**（`src/eventlens/evolution.py`、`eventlens-shadow evolve-tick`、`eventlens-evolution.timer`）：每 `30 分钟` 对走完 `4 小时` 观察窗的事件做因果结算与严格踏空扣分（`alpha_miss = 1.0x`，漏 `T3 >= 25p` 大单边按 `1.25x` 重罚，躺平奖励压缩至 `+0.05`），设 `>= 40%` 合格机会捕获率一票否决；每满 `6` 个成熟簇或 `48` 小时自动生成候选策略并打擂晋升，无感热更新 `active_strategy.json`；配置**防乱亏 + 防装死双保险自动回滚**（实盘连亏 `2` 单 / `-2.0R` **或** 含踏空奖励总分 `<= -1.5` 立即退回上一稳态版并拉黑废案），并在 Web 看板实时展示进化考评台（`docs/dashboard/index.html`）。
- **`[2026/11/26]`** 正式上线 **Strategy v5**（`single-pass-agent-v5.0`）：新增 `GeminiClient`（`gemini-4-hydrogen`, `thinkingLevel="low"`）主用 + `DeepSeekClient` 自动故障切换（`src/eventlens/gemini.py`）、`london/overlap` 流动性时段门控、因果 `1h/4h` 趋势与 `5m` 防追高硬风控、`T2_mid_swing` 保护（`14p SL / 24p TP / +10p->6p 移动锁盈 / 4h`）、修复 `"market-state-watch"` 复盘按纽约交易日重置并切换纯事件驱动唤醒。已在云端 `eventlens-demo-01` 实网验收后解除 `--kill-switch`，恢复受控 Demo 实测。
- **`[2026/11/25]`** 按照 **[总指挥研究与工程蓝图 v2](docs/blueprint-v2_CN.md)**（[English](docs/blueprint-v2.md)）正式上线 **Stage A 三大工程交付物**：只读云端导出管线 `eventlens-shadow export-research`（`src/eventlens/research_lab.py`）、Web 看板第 3 个主 Tab **`Chart Lab（K 线标注台）`**，以及一键同步云端 14+ 天数据的 **[Google Colab 量化与 Reward 实验室](https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb)**。
- **`[2026/11/24]`** 完成 11 月 11–24 日 Pepperstone Demo 真实前向运行法医复盘（`6` 笔交易，`0` 胜 `6` 负，`-11.62 USD`）。已在 GCP 云主机开启 `--kill-switch` 物理阻断新开仓，同时保持 `24×5` 报价与宏观新闻不间断采集沉淀。
- **`[2026/11/19]`** 上线 `single-pass-agent-v4.1`、`tier1-eurusd-filter-v2`（日均大模型调用从 `80 次/天` 降噪至 `~24–27 次/天`）、收紧 `8.0p/6.0p` 移动锁盈、纽约收盘前禁入保护及主界面直达开仓/CoT 推理链的 Web 看板改版。
- **`[2026/11/11]`** 在 Ubuntu 24.04 云端完成 `.NET 6` 无头桥接 `EventLensCliBridge.algo`（`cTrader.Automate 1.0.21`）编译与断网元数据检查，通过 `demo-reconcile` 与 `1,000 EUR` 有界 `demo-smoke`，启动 `24×5` 连续观测。

---

## 1. 项目简介

**EventLens** 是一个围绕 **EUR/USD（欧元/美元）** 构建的神经符号（Neuro-Symbolic）日内宏观事件研究与决策系统，核心链路简洁透明：

> **精确到达时钟宏观事件 → 持久化观点记忆 → 确定性硬风控把关 → 影子 / 隔离 Demo 执行**

与将大模型当作无约束交易黑盒的做法不同，EventLens 在代码结构上强制隔离 **“语义理解”** 与 **“交易权限 / 资金风控”**：

- **密钥物理隔离：** 大模型（`Gemini 4 Hydrogen` 主引擎 + `DeepSeek` 自动故障切换兜底）仅接收结构化上下文并输出受 Schema 约束的 JSON 提案，永远接触不到券商凭证与下单接口。
- **确定性风控与无模型出场：** 纯 Python 确定性引擎（`DeterministicHardRiskEngine`）独立负责 `london/overlap` 时段门控、`5m` 反追高与 `4h` 逆势硬拦截、单笔 `2%` 风险预算、`8 USD` 日亏熔断、`--kill-switch` 以及完全脱离模型的 `T2_mid_swing` 点数止损/止盈/移动锁盈/超时平仓。
- **严格防前视偏差时钟：** 每条 Tier-1 快讯与盘口报价都在 SQLite 中严格分离 `source_at`、`published_at`、`received_at` 与 `available_at` UTC 时间戳，杜绝回放与评估中的未来信息泄露。
- **反缩头乌龟自动进化：** 云端按 `1.0x–1.25x` 全额倒扣惩罚可交易时段踏空事件，每 `6` 个成熟簇或 `48` 小时自动打擂寻优（捕获率 `< 40%` 直接淘汰），并配备“连亏 2 单或奖励分 `<= -1.5` 立即自动回滚”的双保险机制。

---

## 2. 系统架构与安全边界

```mermaid
flowchart LR
    subgraph LiveRuntime["24x5 云端运行闭环 (GCP Ubuntu 24.04 + Docker)"]
        News["一手英文宏观源<br/>(investingLive, ECB, Fed, BEA, FF)"] --> Filter["tier1-eurusd-filter-v2<br/>去重与同秒聚合"]
        Bridge["EventLensCliBridge (.NET 6)<br/>Pepperstone Demo 实时双边报价"] --> Quotes["QuoteStore<br/>因果 1h/4h 趋势与 Razor 门控"]
        Filter --> Agent["SinglePassTradingAgent v5.0<br/>Gemini 4 Hydrogen + DeepSeek 兜底"]
        Quotes --> Agent
        Agent --> Risk["DeterministicHardRiskEngine<br/>london/overlap · 5m/4h · 2% 预算"]
        Risk --> Ledger["SQLiteShadowLedger / CLI Demo<br/>T2 出场 (14p/24p/+10p/6p/4h)"]
        Ledger --> Dash["脱敏快照与 Chart Lab -> GitHub Pages"]
    end

    subgraph AutoEvo["自动进化与反缩头乌龟闭环 (每 30 分钟)"]
        Ledger --> Settle["4h 成熟因果算分与 -1.0x/-1.25x 踏空重罚"]
        Settle --> Guard{"双保险自动回滚检查<br/>(连亏>=2单 或 分<= -1.5)"}
        Guard -- "正常且满 6 簇 / 48h" --> Arena["Meta-Optimizer & 捕获率>=40% 打擂"]
        Guard -- "触发回滚" --> Hot["回滚上一稳态并拉黑废案"]
        Arena -- "胜出晋升" --> Hot["active_strategy.json 无感热更新"]
        Hot --> Agent
        Hot --> Risk
    end
```

### 核心模块与安全机制

| 系统层级 | 核心源码模块 | 已实现功能与硬性防护 |
|---|---|---|
| **信息采集层** | `src/eventlens/sources/english_tier1.py`、`src/eventlens/observer.py`、`src/eventlens/latency.py` | 持续采集一手英文宏观快讯；`tier1-eurusd-filter-v2` 过滤综述、期权到期与非 G2 噪声；监测 4 维流健康度并严守到达时钟，不伪造缺失发布时间 |
| **LLM 与容灾记忆** | `src/eventlens/gemini.py`、`src/eventlens/deepseek.py`、`src/eventlens/trading/agent.py`、`src/eventlens/memory.py`、`src/eventlens/sqlite_memory.py` | 运行 `GeminiClient`（`gemini-4-hydrogen`, `thinkingLevel="low"`）主引擎与 `DeepSeekClient` 自动故障切换（`FailoverModelClient`）、`single-pass-agent-v5.0` 与可热更新动态实战法则 |
| **报价与高周期特征** | `src/eventlens/quotes.py`、`src/eventlens/sources/ctrader_demo.py`、`ctrader/EventLensCliBridge/` | 采集 `12h` 滚动切分 Pepperstone Demo Tick；夏令时感知 FX 时段分桶、$O(\log N)$ 因果 `1h/4h` 查询与 Razor 佣金核算 |
| **硬风控与 T2 出场** | `src/eventlens/trading/risk.py`、`src/eventlens/trading/portfolio.py`、`src/eventlens/trading/execution.py`、`src/eventlens/trading/ctrader_cli_broker.py` | 执行 `london/overlap` 门控、`5m` 追单与 `4h` 逆势硬拦截、`2%` 风险预算、`8 USD` 日亏熔断、`ClosingDealId` Demo 核验、代码级 `!Account.IsLive` 阻断与 `T2_mid_swing` 保护 |
| **自动进化引擎** | `src/eventlens/evolution.py`、`src/eventlens/research_lab.py` | 每 `30m` 由 `eventlens-evolution.timer` 驱动：`4h` 因果算分与全额踏空惩罚、`>= 40%` 捕获门禁、`6` 簇/`48h` Meta-Optimizer 打擂、热加载及双保险自动回滚 |
| **运行时与 Web 看板** | `src/eventlens/runtime.py`、`src/eventlens/shadow_cli.py`、`src/eventlens/dashboard.py`、`docs/dashboard/index.html` | 单进程 `ShadowRunner`（含按 NY 日重置复盘次数修复）、只读 SQLite 诊断、`Chart Lab` 与自动进化实时考评台 |

---

## 3. 实测评估与法医复盘

EventLens 坚持将**真实基准回测与云端前向结果（包括策略亏损、证伪假说与工程故障）**如实纳入工程证据体系，所有进化均由实盘证据驱动。

### 2026-11-13 至 12-22 · 比利时云端 Demo 前向实盘战绩（Pepperstone `#5298703`，`24` 笔闭环）

账户起始净值 **`176.10 USD`** → 当前 **`161.22 USD`**（全周期 `24` 笔，`10 胜 14 负`，含手续费 `$3.72` 累计净盈亏 **`-14.88 USD`**；吞吐漏斗：`4,280` 条原始事件 → `711` 次大模型评估 → `35` 次提议 → `23` 次放行 / `12` 次硬风控拦截；单页看板已内嵌 `19/24` 笔交互式 `M5/M1` K 线）。按迭代阶段拆解如下：

| 运行阶段 | 时间窗口 | 闭环笔数 | 胜负 / 胜率 | 净盈亏 (USD) | 利润因子 (`PF`) | 阶段定位与闭环处理 |
|---|---|---:|---|---:|---:|---|
| **① 初代探索版 `v3.2–v4.1`** | `11/13–11/24` | `6` | `0W / 6L` (`0.0%`) | **`-11.62`** | `0.00` | 亚盘/追单/综述噪音踩坑，`11/24` 停机复盘后彻底废弃 |
| **② 多品种外挂试跑（`USD/JPY` + `NAS100`）** | `12/16` | `2` | `0W / 2L` (`0.0%`) | **`-13.04`** | `0.00` | 上线首单暴露窄 ATR 重仓与止损同步 bug，当天已停用 |
| **③ 主力纯 `EUR/USD Strategy v5.x`** | `11/30–12/18` | **`16`** | **`10W / 6L` (`62.5%`)** | **`+9.78`** | **`1.67`** | 含 `12/04–12/16` **6 连胜**；剔除 `12/16` 被日熔断连坐平仓的 `-$0.64` 后为 **`10W / 5L`（`66.7%`）、`+$10.42`、`PF 1.74`**；`12/18` 已自动打擂晋升至 **`v5.4`** |

### 2026-12 · `EUR/USD` 2 年 Gemini 4 Hydrogen 去泄露盲测（`233/233` 条）

在 `233` 条精确时间戳 Fed/FOMC 与美国宏观事件（`2025-01` → `2026-12`，扣除 Pepperstone `0.70p` 往返成本、严格单仓不重叠）上，`gemini-4-hydrogen`（`thinkingLevel="low"`，`0` 报错，`142 SKIP / 46 SHORT / 45 LONG`）展现出稳定的**噪音过滤与回撤粉碎**能力——前提是把现行固定点数底盘更换为动态 `1.5×ATR` 与 Qullamaggie 出场：

| 策略组合（入场 + 出场底盘） | 笔数 (`n`) | 胜率 | 净收益 | PF | 最大回撤 | MC 触 `$140` 线 | 核心定量结论 |
|---|---:|---:|---:|---:|---:|---:|---|
| **云端现行基准 (`v5.1`)**：纯机械 + `Fixed14p+v5.1` | 88 | 56.8% | **`-1.32R`** | 0.97 | 8.44R | 42.0% | `25p` 死止盈截断大行情 |
| **云端现行基准 (`v5.1`)**：Gemini 4 共振 + `Fixed14p+v5.1` | 41 | 58.5% | **`-0.18R`** | 0.99 | 3.94R | 20.0% | 仅靠 LLM 无法挽救亏损出场 |
| 对照组（纯机械无 LLM）+ `ATR1.5+QM_Full10E` | 86 | 25.6% | `+11.39R` | 1.29 | **12.74R** | 37.8% | 缺少过滤，回撤极深 (`L9`) |
| **Gemini 4 共振 + `ATR1.5+QM_Split10E`**（`+1R` 平半仓） | **40** | **60.0%** | **`+6.72R`** | **1.39** | **3.91R** | **9.3%** | 稳健平衡：`Fed +4.6R` / `宏观 +2.1R` |
| **Gemini 4 共振 + `ATR1.5+QM_Full10E`**（`M15 10 EMA`） | **40** | 27.5% | **`+9.75R`** | **1.55** | **4.37R** | 17.5% | **回撤骤降 66%**，`PF` 最高 |
| 反证组：Gemini 4 `SKIP` 事件 + `ATR1.5+QM_Full10E` | 45 | 24.4% | `+2.73R` | 1.13 | **11.51R (`L14`)** | 35.5% | 证明被跳过事件确为高风险噪音 |

> [!NOTE]
> **`late_ny` FOMC 白名单已于 M1 上线（`2026/12/14`）：** 旧版 [`src/eventlens/trading/risk.py`](src/eventlens/trading/risk.py) 将 `allowed_entry_sessions` 锁死在 `("london", "overlap")`（`12:00 NY` 前），导致 **100% 拦截了 `14:00 NY`（`late_ny`）发布的 FOMC 利率决议**（含 12 月 9 日 `19:00 UTC`），白白错失 `QM_Split10E` **`82%`**（`+5.54R / +6.72R`）与 `QM_Full10E` **`69%`**（`+6.70R / +9.75R`）利润。M1（`fb2f402` + `132888f`，现已在 `eventlens-demo-01` 实跑）已启用 `allow_late_ny_fomc_events=True` 并保留 `14:55 NY` 闭市截止线。同时，`EUR/USD` `5m-ORB`、`2025 → 2026` 轻量 ML 与连胜加倍反马丁均已在样本外**证伪**淘汰。

### 2026-12 · 7 品种 × 9 引擎小资金竞赛（`1,043,423` 根真实 Pepperstone M5）

完整数据集与评测报告 → **[`docs/research/2026-12-multi-asset-small-account-benchmark.md`](docs/research/2026-12-multi-asset-small-account-benchmark.md)**：

| 评级 | 品种 + 引擎 + 出场底盘 | 成本 / ATR | 笔数 (`年均`) | 2 年净收益 | PF | `2025` → `2026` 战绩 | 与黄金日相关性 |
|---|---|---:|---:|---:|---:|---|---:|
| **PASS** | **`XAUUSD` + `NY_15mORB` (`09:30 NY`) + `QM_Full20E_Pyr`** | **`7.8%`** | **319 (`165/yr`)** | **`+73.9R`** | **1.40** | **`+48.7R (171)` → `+25.2R (148)`** | `1.000` |
| EDGE | `XAUUSD` + `NY_15mORB` + `QM_Full10E`（胜率 `54.2%`） | **`7.8%`** | 319 (`165/yr`) | `+41.1R` | 1.27 | `+32.1R (171)` → `+9.1R (148)` | `1.000` |
| EDGE | **`USDJPY` + `Macro_PB35` + `QM_Full20E_Pyr`** | `16.9%` | 66 (`34/yr`) | **`+52.2R`** | **2.21** | **`+13.5R (20)` → `+38.7R (46)`** | `-0.034` |
| EDGE | **`NAS100` + `Macro_5mORB` + `QM_Full20E_Pyr`** | **`7.8%`** | 148 (`77/yr`) | `+40.8R` | 1.47 | **`+31.8R (49)` → `+9.0R (99)`** | `-0.004` |
| EDGE | `NAS100` + `Macro_PB35` + `QM_Full10E`（胜率 `59.7%`） | **`7.8%`** | 62 (`32/yr`) | `+15.6R` | **1.60** | `+8.4R (17)` → `+7.2R (45)` | `-0.021` |
| EDGE | `NAS100` + `Macro_Gem4` + `QM_Full20E_Pyr` | **`7.8%`** | 29 (`15/yr`) | `+22.6R` | **2.42** | `+18.7R (5)` → `+3.9R (24)` | — |
| 淘汰 | `NAS100 NY_15mORB`、**`BTCUSD`**、**`SpotCrude`**（`30.4%`）、**`XAGUSD`**（保证金 `112.74 USD`） | `21–30%` | — | `-1.6R..-16.4R` | `<0.93` | 双年/单年亏损或保证金超标 | 已淘汰 |

<details>
<summary><strong>历史档案 · 2026-11-11 至 11-24 Pepperstone Demo 初代实况复盘（v3.2–v4.1，6 笔）</strong></summary>

- **整体账面：** 净值由 **`176.10 USD` → `164.48 USD`**（`-6.6%`）；共成交 **`6` 笔（`0` 胜 / `6` 负）**；净盈亏 **`-11.62 USD`**，最大浮盈全落在 `[+0.2p, +8.5p]`。

| 日期 | 版本 | 方向 | 触发新闻与时段 | 净点数 / 平仓 | MFE / MAE | 1h / 4h / 12h 走势 | 法医级根因诊断 |
|---|---|---|---|---|---|---|---|
| `11-13` | `v3.2` | 空 | 美联储 Collins | `-6.7p`（`15m` 超时） | `+0.2p / -8.3p` | `-5.7p / +1.8p / +5.4p` | 在 30 分钟 `-20.3p` 底部追空 |
| `11-18` | `v4.0` | 空 | 欧洲时段综述 | `-14.0p`（`14p` 止损） | `+6.1p / -13.9p` | `-13.1p / -2.8p / -14.5p` | 综述类噪声触发无效信号 |
| `11-19` | `v4.0` | 空 | 美联储纪要 | `-3.7p`（收盘强平） | **`+8.5p`** / `-6.6p` | `+5.5p / -2.1p / +0.9p` | `22p` 移动止盈激活太宽 |
| `11-19` | `v4.0` | 空 | NYT 伊朗空袭（`03:11Z` 亚盘） | `-14.0p`（`14p` 止损） | `+1.0p / -13.7p` | `-4.4p / -15.4p / -32.3p` | 亚盘追空在欧盘开盘反抽打损 |
| `11-19` | `v4.0` | 多 | 费城联储（`6.3` vs `20.0`） | `-14.1p`（`14p` 止损） | **`+8.5p`** / `-13.7p` | `+4.0p / -15.6p / -26.2p` | 次级数据冲高逆美元主趋势失效 |
| `11-24` | `v4.1` | 空 | 美联储 Williams（`23:09Z` 亚盘） | `-2.0p`（`5h` 超时） | `+3.9p / -13.0p` | `+1.3p / -2.5p / +4.6p` | 亚盘低流动性窗口无效消耗 |

- **历史修复闭环：** 已据此激活 `--kill-switch`、解决 `MARKET_STATE_WATCH` 复盘死锁并发布 Strategy v5/v5.1。
</details>

### 验证边界矩阵

| 可信等级 | 当前已覆盖范围 |
|---|---|
| **离线验证（Offline-Verified）** | **`202` 项自动化测试**（`pytest -q`）、严格 `mypy src`（`30 个源码文件`）、`ruff check .` 与 `ruff format --check .`，全面覆盖 Gemini 4 容灾、Strategy v5 单品种硬风控、蓝图 v3 研究模块、自动进化双回滚、在线存储滚动清理及单页 K 线看板导出管线 |
| **真实观测（Live-Observed）** | Ubuntu 24.04 GCP 云端 `gemini-4-hydrogen` 实网调用、**专注单品种 `EURUSD` `.NET 6` 桥接**、`Strategy v5.4` 纯欧元实跑（Demo `#5298703`，`v3_enabled=false`，已激活 `14:00 NY` FOMC 白名单，`11/30–12/18` 跑出 `10W/6L` / `PF 1.67`）、`demo-reconcile`、`24×5` 连续报价与新闻沉淀及单页 K 线实时看板推送 |
| **持续自动进化** | 云端 `eventlens-evolution.timer`（每 `30m` 结算、`-1.0x / -1.25x` T3 踏空倒扣、`>= 40%` 捕获一票否决、`6` 簇/`48h` Meta-Optimizer 打擂、无感热更新及 `2` 连亏 / `-1.5` 分自动回滚） |
| **物理阻断（Hard-Blocked）** | 一切真实资金账户（Live）与实盘券商接口（代码与桥接器双层 `!Account.IsLive` 拦截） |

---

## 4. 多品种小资金架构蓝图 (v3)

基于 2 年 **`1,043,423`** 根真实 Pepperstone M5 K 线与 **`233/233`** 条去泄露 Gemini 4 盲测，**[多品种小资金蓝图 v3](docs/blueprint-v3-multi-asset_CN.md)**（[English](docs/blueprint-v3-multi-asset.md)）将系统从单品种 `EUR/USD`（`~35` 笔/年）扩展为专为 **`160 USD` Demo → `125 USD` 小资金实盘** 设计的双轨正交架构（单笔 `5.0%` 风险上限、`12%` 并发上限、`70%` **保证金钳位缩仓**、`35 USD` 硬底线）：

### 三阶段自动资金阶梯（Capital Ladder）

| 资金阶梯阶段 | 解锁品种与正交引擎 | 为什么必须在 `$125` 分阶段解锁 | 2026 高波冷启动 → 2 年离散实盘 (`5%` 风险) |
|---|---|---|---|
| **第一阶段（`35–220 USD`）** | **轨道 A 宏观 + Gemini 4（`-35%` 回踩）：** `NAS100` + `USDJPY` + `EURUSD`（已修复 `14:00 NY` FOMC 拦截） | 2026 高金价下 `XAUUSD` 最小 `1 oz` 均损达 `11.14 USD`（`125 USD` 直接跑会被拒单 84%）；细手数宏观三件套（`0.49–2.90 USD` 止损）零拒单破局 | 仅第一阶段：**`252.2 USD`**（`108` 笔，`+102%`）→ **`416.1 USD`** |
| **第二阶段（`220–600 USD`）** | 自动解锁 **轨道 B（`XAUUSD` `09:30–09:45 NY` `15m-ORB`）** + `0.5x` 免费滚仓（`qty >= 2 * step`） | 与宏观零相关（`r = -0.004..-0.034`），把高质量年化火力推至 `~215–245` 笔/年 | **`Ladder220 + 滚仓`**：**`262.8 USD`**（`DD 35.2%`）→ **`955.8 USD`**（`160 USD` Demo 2026 冷启动达 **`450.4 USD`**） |
| **第三阶段（`>= 600 USD`）** | 自动降档锁利（`5% → 4%`，`>= 1,500 USD` 再降至 `2.5%`） | 脱离小资金后锁定数倍盈利，严禁 `8%+` 过重仓位（回撤 `86.5%` / 爆仓率 `19.5%`） | 完整基准数据 → **[2 年基准评测](docs/research/2026-12-multi-asset-small-account-benchmark.md)** |

### 四阶段落地里程碑与实盘准入门槛

| 里程碑 | 核心工作内容 | 当前状态 / 交付物 |
|---|---|---|
| **M1 · `EUR/USD` 痛点热修复与底盘升级** | 放通 `late_ny`（`14:00 NY` FOMC，保留 `14:55` 闭市拦截）、排除非外汇综述误回滚并实现 `qullamaggie.py`（`1.5×ATR` + `+1R` 保本/分批/`M15 EMA`） | **✅ 持续运行中**（`fb2f402`, `132888f`） |
| **M2 · 多品种 `.NET 6` 桥接与资金阶梯核心** | 改造 C# 多品种流、`InstrumentSpec`、因果 M5/M15/H1 指标构建、`Margin-Clamp` 缩仓、`CapitalLadderPolicy` 与 `PortfolioHardRiskEngine` | **⏸️ 代码保留 / 云端已停用**（切回纯 `EURUSD` 桥接） |
| **M3 · 多品种调度内核与轨道 B 黄金** | `v3_orchestrator.py`、`structural_orb.py`、`macro_router.py`、多品种 Demo 下单与 `runtime_reviews.dedup_key` 死循环热修 | **⏸️ 已于 12/16 停用**（保留主干 bugfix，回归单品种 `EUR/USD v5.0`） |
| **M4 · 单品种 `EUR/USD` 前向实测与实盘准入门槛** | 专注纯 `EUR/USD Strategy v5.4` 在 Demo 账户（`#5298703`）持续积累正期望闭环成交、稳定复利与 100% `ClosingDealId` 对账 | **⏳ 纯 `EUR/USD v5.4` 运行中**（`10W/6L`, `PF 1.67`, `v3_enabled=false`） |

<details>
<summary><strong>历史档案 · 已完成的蓝图 v2 阶段（第 0–4 关，2026-11-25 至 12-05）</strong></summary>

| 关卡 | 达成状态 | 归档 |
|---|---|---|
| **第 0 关 · 止血沉淀** | 11 月 24 日启用 `--kill-switch`，保持 `24×5` 报价（`live-quotes.sqlite`）与新闻（`observer.sqlite`）持续采集 | 已完成 |
| **第 1–3 关 · Chart Lab 与 Colab** | 发布只读 `export-research`、双语 `Chart Lab` 标注台、`±60m` 双向归因与 `stage_a_quant_reward_lab.ipynb` | 已完成 |
| **第 4 关 · Strategy v5 与自动进化** | 上线 `gemini-4-hydrogen`（`v5.0 → v5.1`）、`30m` 反乌龟打擂、双保险回滚及 `b6a4e69` 热修复 | 云端运行中 |

完整中文工程与量化蓝图 v2 → **[docs/blueprint-v2_CN.md](docs/blueprint-v2_CN.md)**
</details>

---

## 5. 在线双语实时看板

可直接通过浏览器或手机端实时查阅云端净值曲线、历史开平仓与入场理由、大模型反馈与 `v3` 多品种阶梯数据：

- **实时精简单页 Web 看板：** **[https://lohis-aimbot.github.io/eventlens/dashboard/](https://lohis-aimbot.github.io/eventlens/dashboard/)**
- **Stage A Colab 量化实验室：** **[在 Google Colab 一键打开 ↗](https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb)**（`notebooks/stage_a_quant_reward_lab.ipynb`）
- **项目可视化概览：** **[https://lohis-aimbot.github.io/eventlens/](https://lohis-aimbot.github.io/eventlens/)**
- **单页核心交互视图：** 顶部 `EUR/USD` 实时报价与 4 项关键指标卡（净值、持仓、胜率、`EUR/USD Strategy v5.0` 风控档位与 FOMC 白名单状态）、净值曲线与可点击的每日盈亏柱状图、**每日交易复盘与专属交互式 `M5/M1` K 线图**（按日分组、全部/盈利/亏损筛选、展开单笔 K 线与入场/出场/SL/TP/MFE/MAE 及大模型反馈），以及默认收起的自动进化擂台与重点宏观事件抽屉——支持 **`中文 / EN`** 切换、明暗主题与手机 **PWA** 安装。

---

## 6. 快速上手与复现验证

需要 **Python 3.11+**。以下离线测试与静态检查**无需任何券商凭证或大模型密钥**即可一键复现：

```bash
git clone https://github.com/lohis-aimbot/eventlens.git
cd eventlens

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'

# 运行完整 CI 质量门禁（202 项测试通过）
ruff check .
ruff format --check .
mypy src
pytest -q
python -m build
```

### 核心命令行工具（`eventlens-shadow`）

```bash
# 查看全部子命令与风控参数
eventlens-shadow --help
eventlens-shadow start --help

# 只读导出 14+ 天多周期 K 线、3 级机会标记与 ±60m 双向新闻数据包供 Colab 使用
eventlens-shadow export-research --output-dir ./research-bundle

# 执行一轮自动进化成熟算分、双保险回滚巡检与 6 簇打擂检查
eventlens-shadow evolve-tick --no-call-model

# 在本地基于 SQLite 数据库启动只读双语 Web 看板（含实时 Chart Lab、自动进化看板与 /api/chart-lab）
eventlens-shadow dashboard
```

| 子命令 | 用途说明 |
|---|---|
| `start` / `stop` / `recover` | 启动单进程日内 Shadow / 显式 Demo 循环（支持 `--active-strategy` 热加载）、`SIGTERM` 优雅退场或崩溃恢复对账 |
| `evolve-tick` | 结算 `4h` 成熟事件反乌龟奖惩分（`1.0x / 1.25x`）、检查 `>= 2` 连亏或 `<= -1.5` 分自动回滚并驱动 `6` 簇 / `48h` Meta-Optimizer 打擂 |
| `status` / `report` | 强制以只读模式（`?mode=ro`）读取 SQLite 账本、净值统计与延迟诊断报告 |
| `demo-reconcile` / `demo-smoke` / `demo-unlock` | 核对 `EventLensCliBridge` Demo 持仓、执行 `1,000–2,000 EUR` 有界冒烟检验或异常状态解锁 |
| `export-research` | 只读导出脱敏 `chart-lab.json`、`bars_m1.csv.gz`、`M5/M15/H1` K 线、3 级标记与反事实 `events.json` |
| `export-dashboard` / `dashboard` | 导出严格脱敏的静态快照（`dashboard-live`）或本地挂载只读看板与 `/api/chart-lab` |

Ubuntu 24.04 + Docker `.NET 6` 云端无人值守配置手册 → **[docs/cloud-24x5-deployment.md](docs/cloud-24x5-deployment.md)**

---

## 7. 仓库结构与文档索引

<details>
<summary><strong>项目目录结构（30 个核心源码文件与云端部署组件）</strong></summary>

```text
eventlens/
├── src/eventlens/
│   ├── contracts.py                 强类型 Pydantic 契约与严格 UTC 时钟校验
│   ├── observer.py                  一手宏观采集、修订版记录与 4 维流健康度
│   ├── latency.py                   发布/接收/可用时间差分解工具
│   ├── quotes.py                    QuoteStore、DST 时段识别、1h/4h 因果走势与 Razor 成本策略
│   ├── memory.py / sqlite_memory.py 不可变 SQLite 原文证据与多版本观点记忆库
│   ├── gemini.py / deepseek.py      Gemini 4 (thinkingLevel) 主引擎与 DeepSeek 自动容灾客户端
│   ├── evolution.py                 Auto-Evolution 自动进化引擎、反乌龟打擂、热更新与双回滚保护
│   ├── runtime.py                   IntradayEventRuntime、NY 按日重置复盘与 ShadowRunner
│   ├── shadow_cli.py                eventlens-shadow 命令行入口（`start`、`evolve-tick` 等）
│   ├── dashboard.py                 严格脱敏的快照/进化考评导出器与本地只读服务
│   ├── research_lab.py              只读 Stage A 导出器、3 级机会标定、±60m 归因与反乌龟 Net-R 引擎
│   ├── sources/
│   │   ├── english_tier1.py         investingLive、ECB、Fed、BEA、FF 与 v2 降噪过滤器
│   │   ├── ctrader_demo.py          容器化 Demo 报价追踪与桥接文件握手
│   │   └── events.py                通用新闻源与过滤接口定义
│   └── trading/
│       ├── agent.py                 SinglePassTradingAgent（single-pass-agent-v5.0 + 热更新规则）
│       ├── portfolio.py             目标仓位计算、置信度 q 风险预算与 Margin-Clamp 缩仓量化器
│       ├── risk.py                  DeterministicHardRiskEngine、CapitalLadderPolicy 与 PortfolioHardRiskEngine
│       ├── qullamaggie.py           动态 1.5×ATR 止损、+1R 保本、分批减仓、免费滚仓与 M15 EMA 追踪出场
│       ├── structural_orb.py        轨道 B 黄金 NY 09:30–09:45 15m-ORB + H1 EMA(20) 顺势引擎
│       ├── macro_router.py          轨道 A Gemini 4 宏观路由 -> NAS100 / USDJPY / EURUSD 观察线
│       ├── v3_orchestrator.py       SQLite 持久化多品种调度内核 MultiAssetV3Orchestrator
│       ├── execution.py             SQLiteShadowLedger 与脱离模型的 T2 点数 SL/TP/移动止盈
│       └── ctrader_cli_broker.py    多品种小数手数 ClosingDealId 核验 CLI Demo 执行引擎 (!IsLive)
├── ctrader/EventLensCliBridge/      多品种 .NET 6 cBot（cTrader.Automate 1.0.21）与锁包清单
├── deploy/gcp/                      Ubuntu 24.04 初始化、Docker Compose、看门狗、进化定时器与 systemd 单元
├── docs/
│   ├── blueprint-v3-multi-asset_CN.md / .md 多品种小资金蓝图 v3（$160 Demo -> $125 实盘架构与阶梯）
│   ├── blueprint-v2_CN.md / .md     总指挥蓝图 v2（第 0-4 关完整工程与量化设计）
│   ├── dashboard/                   在线双语 PWA Web 看板、自动进化考评台、Chart Lab 与 v3 实验室
│   └── research/                    2 年跨品种与 Gemini 4 基准评测数据、云端审计与 FOMC 研究
├── configs/ & notebooks/            Stage A Colab 量化与 Reward 实验室及诊断 Notebook
└── tests/                           200 项单元、协议、状态机、多品种 v3、云端故障与自动进化测试
```
</details>

### 文档导航

| 文档 | 内容重点 |
|---|---|
| **[多品种小资金架构蓝图 v3 (中文 / EN)](docs/blueprint-v3-multi-asset_CN.md)** | `$160 Demo → $125 实盘` 预期对齐、三阶段资金阶梯、双轨多品种架构与 4 里程碑推进计划 |
| **[2 年多品种与 Gemini 4 基准报告](docs/research/2026-12-multi-asset-small-account-benchmark.md)** | 7 品种 `104 万` 根 M5 实测、`233/233` Gemini 4 盲测、FOMC 漏单审计与 [结构化基准 JSON](docs/research/2026-12-multi-asset-small-account-benchmark.json) |
| **[总指挥研究与工程蓝图 v2 (中文 / EN)](docs/blueprint-v2_CN.md)** | 11 月 11–24 日实况复盘、Phase A/B 路线、`Net-R` 奖惩公式、4 出场模板与 `Chart Lab` 方案 |
| **[系统架构与模块地图](docs/architecture.md)** | 数据契约与神经符号风控职责边界 |
| **[云端 24×5 部署手册](docs/cloud-24x5-deployment.md)** | Ubuntu 24.04 `systemd` + Docker `EventLensCliBridge` 部署与 Demo 验收规范 |
| **[信息采集与实时报价](docs/observer.md)** | 时间戳分类、4 维流健康度（[采集验收](docs/observer-acceptance.md)）与 [Razor 点差成本策略](docs/live-quotes.md) |
| **[观点记忆与安全配置](docs/memory.md)** | 观点生命周期与 [API 密钥安全隔离说明](docs/reasoning.md) |
| **[Shadow 验收与复盘记录](docs/shadow-acceptance.md)** | 早期实测日志、[11 月 4 日跨夜审计](docs/research/overnight-20261104-shadow-audit-and-prompt-draft.md)与 [11 月 11 日云端预检](docs/research/2026-11-11-cloud-preflight-audit.md) |
| **[早期演进路线图](docs/roadmap.md)** | 第 0–5 阶段历史验收记录（附蓝图 v2 衔接指引） |

---

> [!IMPORTANT]
> **研究边界与风险声明：** 本项目仅用于量化系统架构研究与工程展示。真实资金账户（Live）及实盘券商地址已在代码与容器层级永久物理阻断（`!Account.IsLive`）；云端仅运行于隔离的 Pepperstone Demo 账户，并受单笔 `2%` 风险上限、`8 USD` 日亏熔断及自动进化双保险回滚守护；任何历史数据、模拟盘表现或离线指标均不构成收益承诺或投资建议。
