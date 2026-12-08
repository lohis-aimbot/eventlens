<p align="center">
  <a href="blueprint-v3-multi-asset.md">English</a> · <a href="blueprint-v3-multi-asset_CN.md"><strong>简体中文</strong></a> &nbsp;|&nbsp;
  <a href="../README_CN.md">返回中文主页</a> &nbsp;·&nbsp;
  <a href="blueprint-v2_CN.md">研究蓝图 v2</a> &nbsp;·&nbsp;
  <a href="research/2026-12-multi-asset-small-account-benchmark.md">2年基准评测报告</a> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/">在线实时看板 ↗</a>
</p>

# EventLens 多品种小资金演进与工程架构蓝图 v3

> **对齐资金目标：** 当前约 `$160 USD` Pepperstone Demo 验证 → 后续 **`$125 USD`** 真实小资金启动（严格以小搏大）  
> **实证数据底座：** 7 品种 2 年真实 Pepperstone M5 K 线（`2025-01` → `2026-12`，共 **`1,043,423`** 根）+ `233/233` 条去时间泄露 `gemini-4-hydrogen` 盲测判定  
> **安全边界声明：** 在 Milestone 4 实盘准入门槛通过前，代码与桥接器继续保持 `!Account.IsLive` 物理锁死；本蓝图不修改当前云端实盘。

---

## 1. 预期对齐：为什么单靠 `EUR/USD` 或第一天就做黄金，在 `$125` 上都跑不通？

小资金账户的长期复利倍数严格服从离散复利公式：

> `Terminal_Multiple ≈ (1 + f * E[R]) ^ N`

其中 `f` 是单笔风险占比、`E[R]` 是扣除全部真实成本后的单笔净期望盈亏比、`N` 是年化有效开单次数。2 年全量实盘数据揭示了两个直接决定 `$125 / $160` 成败的物理事实：

1. **现状单品种 `EUR/USD`（`2%` 风险、年均 ~35 笔）在数学上无法以小搏大：**
   即便叠加上线 Gemini 4 语义过滤 + Qullamaggie 奔跑出场（`QM_Full10E`, `E[R] = +0.24R`, `PF = 1.55`），10,000 次蒙特卡洛模拟下，`$163.82` 跑 1 年中位数也只有 **`$186.8`**（翻倍概率 `1.1%`，5 倍概率 `0%`）。更致命的是，云端当前 `Fixed14p+v5.1` 紧止盈底盘 2 年期望为负（`-0.18R`, `PF 0.99`），且 [`src/eventlens/trading/risk.py`](../src/eventlens/trading/risk.py#L223-L227) 将 `allowed_entry_sessions` 锁死在 `("london", "overlap")`，**直接拦截了 100% 在 `14:00 NY` 发布的 FOMC 利率决议**（误拦了 `QM_Split10E` 82% 和 `QM_Full10E` 69% 的利润）。
2. **`XAUUSD` 虽是高频总冠军，但直接拿 `$125` 在 2026 高金价下冷启动会失败：**
   `XAUUSD` 美股开盘 `09:30–09:45 NY 15m-ORB` 是 7 品种中唯一拿到 `PASS` 的引擎（2 年 `319` 笔/`165` 笔每年，`+73.9R`，`PF 1.40`）。但由于 Pepperstone 黄金最小交易量是 `1 oz`，且 2026 年金价升至 `~$3,800/oz`，`1.5×ATR` 止损宽度中位数从 **2025 年的 `$6.29/oz`** 飙升至 **2026 年的 `$11.14/oz`**（`75` 分位达 `$13.67/oz`）。如果拿 `$125` 从第一天起按 `5%` 风险（`$6.25` 预算）硬交易黄金，**84% 的信号（`125/148` 笔）会因 1 盎司止损超标被迫拒单**，2026 冷启动净值反跌至 `$95.3`。
3. **破局解法：三阶段“自动资金阶梯（Capital Ladder）”**
   在资金低于 `$220` 时，先只用超细手数颗粒度的三大宏观品种（`NAS100` 最小止损 `$2.90`、`USDJPY` `$0.51`、`EURUSD` `$0.49`）做到零拒单冷启动（2026 实测 `0` 跳过、`108` 笔、`$125 → $252.2`，`+102%`）；一旦净值冲破 **`$220`**，系统自动解锁与宏观日收益零相关（`r = -0.004..-0.034`）的 **`XAUUSD` 每日开盘引擎**，把总火力拉升至 `~215–245` 笔/年！

### 三阶段自动资金阶梯规格表

| 阶段 | 账户净值区间 (`USD`) | 解锁引擎与交易品种 | 单笔风险 `f` | 硬性仓位与风控执行法则 |
|---|---|---|---:|---|
| **第一阶段 · `$125` 冷启动期** | `$35 <= Eq < $220` | **轨道 A（宏观 + Gemini 4 `-35%` 回踩）：** `NAS100`、`USDJPY`、`EURUSD`（**锁定 `XAUUSD`**） | **`5.0%`** | 最小阶梯开仓（纳指 `0.1` / 外汇 `0.01`）；**保证金钳位缩手数**（上限 `70%` 可用保证金）；全组合同时敞口上限 `12%`；单品种最多 `1` 仓；默认 `QM_Full10E` |
| **第二阶段 · 黄金火力解锁期** | `$220 <= Eq < $600` | 自动解锁 **轨道 B（`XAUUSD` `09:30–09:45 NY` `15m-ORB`）** + 轨道 A（年均 ~215–245 笔） | **`5.0%`** | 仅当基础手数 `qty >= 2 * volume_step` 且主仓突破 `+1.0R`（止损移保本后），方允许开启 `0.5x` 免费滚仓加码（`QM_Full20E_Pyr`） |
| **第三阶段 · 利润降档锁定** | `Eq >= $600`（`>= $1,500`） | 全品种全引擎并行运行 | **`4.0%`**（`>= $1,500` 降至 `2.5%`） | 随着本金脱离小资金危险区，自动收敛波动率并保护已实现的数倍复利利润 |

> **仓位铁律红线（严禁 `8%+` 重仓赌博）：** 蒙特卡洛与 2 年离散实盘一致证明，单笔风险从 `5%` 硬拉到 `8%` 会让 2 年真实复利终值**不升反降**（`$3,419.6 → $1,927.8`），最大回撤恶化至 `86.5%`，1 年爆仓率从 `2.8%` 暴增 7 倍至 `19.5%`。因此正式架构永久锁定 **单笔上限 `5.0%`、同时敞口上限 `12.0%`、极端熔断底线 `$35 USD`**。

### 收益期望与真实回撤对齐（`$125` 实盘 & `$160` Demo，2 年实盘压力测试）

| 配置方案 | 启动资金 | 2026 高波动冷启动表现 | 2 年全周期表现 | 预期最大回撤 | 1 年爆仓 (`<$30`) 概率 | 适配建议 |
|---|---:|---:|---:|---:|---:|---|
| 仅跑第一阶段 (`NAS_PB + UJ_F10 + EU`) | `$125` | **`$252.2`**（108 笔，`+102%`） | `$416.1`（154 笔） | `39%–42%` | `< 1%` | 不想碰黄金、最稳的纯宏观启动方案 |
| 资金阶梯 `$220`（全 `Full10E` 无加仓） | `$125` | `$228.0`（111 笔） | `$451.1`（205 笔） | `42%–44%` | `1.4%` | **最适合新手的 `$125` 默认实盘档** |
| **资金阶梯 `$220` + 二阶段免费滚仓** | `$125` | **`$262.8`**（110 笔） | **`$955.8`**（245 笔） | **`35%–52%`** | `~2.8%` | **数学复利最优的小资金以小搏大主力架构** |
| Demo `$160` 基准跑（`Ladder220 F10`） | `$160` | **`$450.4`**（157 笔，解锁 49 笔黄金） | `$452.3`（225 笔） | `35%–56%` | `0.5%–1.4%` | **当前 `$160` Demo 账户零改造前向验证预期** |

> **坦诚风险提示：** 任何能在 1–2 年冲刺 `3x–10x` 的小资金策略都不可能走成斜直线——**你必须有心理准备承受 `35%–55%` 的净值回撤**、`25%–55%` 的趋势型胜率（多次 `+1R` 保本小赚熬大行情），以及真实存在的 **`1.5%–3.0%` 年化触线风险**。

---

## 2. 多品种双轨制系统架构（v3）

```mermaid
flowchart LR
    subgraph Broker["Pepperstone cTrader (.NET 6 Bridge v2, !IsLive)"]
        Bridge["EventLensCliBridge v2\nEURUSD / NAS100 / USDJPY / XAUUSD"]
    end

    subgraph MarketLayer["多品种盘口与因果特征层"]
        Bridge --> QS["多品种 QuoteStore\n实时点差 / 保证金 / Razor 成本"]
        QS --> Bars["因果 M5 / M15 / H1 合成器\nM5 ATR14, M15 EMA10/20, 已收盘 H1 EMA20"]
    end

    subgraph TrackA["轨道 A：宏观 + Gemini 4 大脑 (NAS100 / USDJPY / EURUSD)"]
        News["一手美国宏观 + Fed/FOMC\n(已打通 14:00 NY FOMC 时段)"] --> Gem["Gemini 4 Hydrogen + DeepSeek 兜底\nConv >= 3 强催化过滤"]
        Gem --> PB["-35% 回调挂单观察\n首根 5m >= 1.2x ATR 同向共振"]
    end

    subgraph TrackB["轨道 B：纯确定性日内结构突破 (XAUUSD, 零 LLM 延迟)"]
        Bars --> NY15["09:30-09:45 NY 15m-ORB\n振幅 <= 3.5x ATR + H1 EMA20 顺势"]
    end

    subgraph PortfolioGate["组合硬风控 v3 与出场状态机"]
        PB --> Risk["组合级硬风控引擎\nInstrumentSpec + 三阶段资金阶梯"]
        NY15 --> Risk
        Bars --> Risk
        Risk --> Size["5%->4%->2.5% 保证金钳位缩仓\n12% 并发上限 / 70% 保证金 / $35 底线"]
        Size --> Exit["Qullamaggie 动态出场机\n1.5x ATR SL / +1R 保本 / M15 EMA + 二阶滚仓"]
        Exit --> Ledger["多品种 SQLite 账本 + Demo 执行"]
        Ledger --> Dash["双语 PWA 看板 & GitHub Pages 同步"]
    end
```

### 相比现行 v2（单品种 `EUR/USD`）的 3 项本质进化

1. **双正交引擎互补（日收益相关性 `r ≈ 0`）：**
   - **轨道 A（预定宏观 + 大模型语义）：** 彻底打通被拦截的 `14:00 NY` FOMC 决议，保留 Gemini 4 砍掉 61% 噪音、压缩 66% 回撤的核心优势，并按美元传导逻辑路由到 `NAS100`、`USDJPY` 与 `EURUSD`。
   - **轨道 B（纯结构化日内 ORB）：** 零新闻依赖、零 LLM 网络延迟，每晚 `09:30–09:45 NY` 捕捉黄金美股开盘流动性突破，并用资金阶梯在 `$220` 自动解锁，解决小账户开单太少的瓶颈。
2. **券商合约驱动的 `InstrumentSpec` 与“保证金钳位缩仓”：**
   废除硬编码 `EUR/USD` 点值（`0.0001`）与固定 `1000` 单位假设。每当类似 `USDJPY` 的超窄止损单在 `5%` 预算下所需保证金撞上 `70%` 账户保证金上限时，风控不再丢弃好信号，而是**贴着可用保证金上限自动缩减成可成交手数**。
3. **Qullamaggie 动态波动率与奔跑止盈底盘：**
   全面淘汰现行赔率失衡的 `14p SL / 25p TP / +11->6p` 紧跟踪，统一替换为 `max(3 * 成本, 1.5 * pre_ATR14)` 波动率止损、浮盈 `+1.0R` 上移保本、以及基于已收盘 `M15 EMA(10)`（或 Phase 2 `EMA(20)` + `0.5x` `1.0×ATR` 免费滚仓）的趋势追踪出场。

---

## 3. 代码模块级改造落地清单

*本轮文档提交未改动 `src/` 与 `ctrader/` 运行代码；后续按以下精确接口分阶段开发：*

| 目标源码文件 | 改造职责与核心数据结构 / 接口 |
|---|---|
| `ctrader/EventLensCliBridge/EventLensCliBridge.cs` | 支持配置 `Symbols` 列表（`EURUSD,NAS100,USDJPY,XAUUSD`），多品种并发采样并在每条报价/成交帧附加 `symbol` 与合约规格，继续死锁 `!Account.IsLive` |
| `src/eventlens/contracts.py` | 新增 `InstrumentSpec` 不可变合约描述；扩展 `Quote`、`Position`、`TargetPosition`、`ShadowFill` 以承载多品种标识、动态 `SL` 与滚仓腿 `leg_id` |
| `src/eventlens/quotes.py` | 将 `QuoteStore` 与 `M5/M15/H1` 实时合成器改造为按 `instrument` 分桶索引；提供 $O(\log N)$ 因果 `ATR(14)`、`M15 EMA(10/20)` 与 `last_completed_h1_ema()` |
| `src/eventlens/trading/risk.py` | 修复 `allowed_entry_sessions` 加入 `late_ny`（保留 `14:55 NY` 闭市前拦截）；引入 `CapitalLadderPolicy`、`12%` 跨品种总风险上限、`$35` 小资金底线选项与 `70%` 保证金限额 |
| `src/eventlens/trading/portfolio.py` | 实现通用离散手数计算与 **Margin-Clamp 保证金钳位缩仓**、日元交叉盘美元盈亏实时折算、以及二阶段 `qty >= 2 * volume_step` 加仓准入校验 |
| `src/eventlens/trading/execution.py` | 升级 `SQLiteShadowLedger` 支持多品种独立持仓；落地 `QullamaggieExitPolicy`（`+1.0R` 移保本、`M15` 收盘破线平仓、`0.5x` 滚仓腿及美盘 `16:50` 自动日结） |
| `src/eventlens/trading/structural_orb.py` *(新增)* | 实现轨道 B `NY15mOrbEngine`：每日 `09:30–09:45 NY` 自动生成 `15m` 突破盒并校验 `[2 * 成本, 3.5 * pre_ATR14]` 与 `H1 EMA(20)` 顺势过滤 |
| `src/eventlens/runtime.py` | 串联多品种 `QuoteStore`、轨道 A 宏观路由、轨道 B 定时触发引擎，统一汇聚进新版组合风控与执行状态机 |
| `src/eventlens/dashboard.py` & `docs/dashboard/` | 看板新增分品种盈亏拆解、当前资金阶梯阶段徽章（`Phase 1/2/3`）、全组合并发风险水位条（`x% / 12%`） |

---

## 4. 四阶段实施里程碑与实盘准入门槛

1. **Milestone 1 · `EUR/USD` 现网痛点修复与底盘升级（云端 Demo 首推）：**
   - 放通 `late_ny` 时段拦截（解锁 100% FOMC 决议）并保持 `14:55 NY` 收盘停开仓；
   - 经老板拍板确认后，将 `EUR/USD` Demo 出场从 `v5.1`（`14p/25p/+11/6p`）升级为动态 `1.5×ATR [8p, 18p]` + `QM_Full10E`（或 `QM_Split10E`）。
2. **Milestone 2 · 多品种 `.NET 6` 桥接、`InstrumentSpec` 与资金阶梯引擎：**
   - 完成 C# 桥接多品种流、Python 多品种 `QuoteStore`、`Margin-Clamp` 仓位引擎与资金阶梯单元测试，并用 2 年离线 M5 逐笔回归校验数值完全一致。
3. **Milestone 3 · 轨道 B（黄金 `NY_15mORB`）+ 纳指/美日路由 + 看板升级：**
   - 上线 `structural_orb.py`、接通 `NAS100/USDJPY` 宏观策略及多品种看板，整体部署到当前 `$160 USD` 比利时 Demo 主机长期实测。
4. **Milestone 4 · 晋级 `$125 USD` 真实小资金的 4 条硬性铁门槛（缺一不可）：**
   - **`!Account.IsLive` 在 Demo 验收全周期绝不松动**；只有在 `$160` Demo 跑满 **至少 30 笔完整多品种闭环交易（或连续 6 个交易周）** 且同时满足以下 4 项指标后，才由你决定是否投入 `$125` 实盘：
     1. 100% 成交均附带 `ClosingDealId`  broker 对账校验（零异常悬空订单/故障）；
     2. 实盘平均滑点+佣金 `<= 1.5x` 回测模型成本（`NAS100 <= 2.25 点`、`XAUUSD <= $0.45`、`USDJPY <= 1.35p`）；
     3. Demo 前向实际盈亏比 `PF > 1.15`，且资金阶梯与 `Margin-Clamp` 在剧烈波动日零误算；
     4. 单独开设的 `$125 USD` 实盘账户严格从 **Phase 1（锁定黄金，专跑 `NAS100 + USDJPY + EURUSD`）** 起步。
