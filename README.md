<p align="center">
  <img src="docs/assets/eventlens-banner.svg" alt="EventLens — From macro events to auditable intraday decisions" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/lohis-aimbot/eventlens/actions/workflows/tests.yml"><img src="https://github.com/lohis-aimbot/eventlens/actions/workflows/tests.yml/badge.svg?branch=main" alt="CI Checks" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-4D6BFE?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Tests-202_Passing-10b981?style=flat-square" alt="202 Passing Tests" />
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/"><img src="https://img.shields.io/badge/Web_Dashboard-Live_PWA-2563eb?style=flat-square" alt="Live Web Dashboard" /></a>
  <a href="https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb"><img src="https://colab.research.google.com/assets/colab-badge.svg" alt="Open In Colab" /></a>
  <img src="https://img.shields.io/badge/Live_Demo-EUR%2FUSD_Strategy_v5.4-2563eb?style=flat-square" alt="Live Demo EUR/USD Strategy v5.4" />
  <img src="https://img.shields.io/badge/Execution-Demo_Only_Locked-0f172a?style=flat-square" alt="Demo-Only Locked" />
</p>

<p align="center">
  <strong>English</strong> | <a href="README_CN.md">简体中文</a> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/"><strong>Live Web Dashboard ↗</strong></a> &nbsp;·&nbsp;
  <a href="docs/blueprint-v3-multi-asset.md"><strong>Blueprint v3 (Multi-Asset)</strong></a> &nbsp;·&nbsp;
  <a href="docs/research/2026-12-multi-asset-small-account-benchmark.md">Benchmark Report</a> &nbsp;·&nbsp;
  <a href="docs/blueprint-v2.md">Blueprint v2</a> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/">Visual Overview ↗</a>
</p>

<p align="center">
  <a href="#1-introduction">Introduction</a> ·
  <a href="#2-system-architecture--safety-boundaries">Architecture</a> ·
  <a href="#3-empirical-evaluation--live-telemetry">Empirical Evaluation</a> ·
  <a href="#4-multi-asset-small-account-blueprint-v3">Blueprint v3</a> ·
  <a href="#5-live-bilingual-web-dashboard">Web Dashboard</a> ·
  <a href="#6-quickstart--reproducible-verification">Quickstart</a> ·
  <a href="#7-repository-map--documentation">Repository</a>
</p>

---

## News & Research Log

- **`[2026/12/18–22]`** **Cloud Arena Auto-Promotion `v5.0 → v5.4` + Pure `EUR/USD` Forward Track Record Audit (as of Dec 22)**:
  - **Live Meta-Optimizer Promotion (`v5.0 → v5.4`)**: On Dec 18 (`22:07 UTC`), the cloud Auto-Evolution arena promoted **`Strategy v5.4`** via hot-reload after improving anti-turtle reward score (`-3.828 → -1.938`, `66.7%` qualified capture rate), refining parameters to `SL 13p / TP 25p / +11p→5.5p trailing / 4.5h max hold / 5.0p 5m chase cap / 36p 4h countertrend cap` under strict `2.0%` risk/trade and `$8` daily loss protection.
  - **Pure `EUR/USD v5.x` Live Forward Expectancy (`Nov 30 – Dec 18`)**: **`16` closed trades, `10W / 6L` (`62.5%` WR), `+$9.78` net, `PF 1.67`** (or **`15` trades, `10W / 5L`, `66.7%` WR, `+$10.42`, `PF 1.74`** excluding the Dec 16 `-$0.64` collateral daily-cap close caused by `USD/JPY`). Following the Dec 16 single-asset refocus, Dec 17–18 executed `3` trades (including a `+12.7p / +$2.42` trailing-stop win on ECB Lagarde remarks and `2` bounded `14p` stops), while Dec 21–22 remained flat through thin Christmas-week tape (`8` items evaluated, all cleanly ignored; equity `$161.22`; `4,280` raw events processed with `77.9%` noise filtered).
- **`[2026/12/16]`** **Refocused Live Demo on Pure `EUR/USD Strategy v5.0` + Single-Page Per-Trade K-Line Dashboard + Cloud Storage Hygiene** (`0167605` → `6f01a3e`, **`202/202` tests passing**):
  - **Multi-Asset Post-Mortem & Rollback to Single-Asset `EUR/USD`**: Between Dec 4 and Dec 16 midday, pure **`EUR/USD Strategy v5.0`** delivered a **6-trade winning streak** (lifting equity to `$178.36`). On Dec 16 (`14:53–15:06 UTC`), the very first live Demo execution of the `MultiAssetV3Orchestrator` side-engine exposed 3 production flaws (`USD/JPY` tight `6.8p` ATR stop sized to `0.18` lots lost `-$8.75`, tripping the `$8` daily loss cap; `NAS100` missed broker-fill SL sync and exited in 35s for `-$4.29`; collateral daily-cap liquidation closed `EUR/USD` long for `-$0.64`). Disabled `--enable-v3-multi-asset` and reverted the `.NET 6` bridge to single-symbol **`EURUSD`** (`v3_enabled=false`), focusing 100% on the battle-tested **`EUR/USD Strategy v5.0`** (retaining the `14:00 NY` FOMC whitelist, `2%` risk sizing, and `$8` daily loss cap).
  - **Single-Page K-Line Dashboard & Automated Storage Hygiene**: Rebuilt `docs/dashboard/index.html` into a streamlined single-page dashboard featuring daily trade grouping, win/loss filters, clickable daily PnL bars, interactive per-trade `M5/M1` candlesticks with entry/exit/SL/TP & `MFE/MAE`, and collapsible evolution/decision drawers; decoupled heavy `export-research` from the 2m dashboard sync; and shipped a daily `04:15 UTC` batched SQLite retention + `git gc` maintenance timer (eliminating `database is locked` warnings and keeping VM disk at `39%`).
- **`[2026/12/14]`** **Blueprint v3 Milestones M1–M3 Trialed on Belgium Demo VM (`eventlens-demo-01`, `#5298703`)** (`fb2f402` → `18a4e6c`): compiled multi-symbol `.NET 6` `EventLensCliBridge.algo`, activated `14:00 NY` (`late_ny`) FOMC whitelist, excluded non-FX wraps from anti-turtle rollback, fixed a live legacy `runtime_reviews.dedup_key` deadlock blocking stateful reviews, and compacted `observer.sqlite` (`15.8 GB → 379 MB`, disk `97% → 44%`). *(Multi-asset orchestrator subsequently paused on Dec 16 while retaining all core fixes.)*
- **`[2026/12/08]`** Published **[Multi-Asset Small-Account Architecture Blueprint v3](docs/blueprint-v3-multi-asset.md)** ([中文版](docs/blueprint-v3-multi-asset_CN.md)) & **[2-Year Championship Benchmark](docs/research/2026-12-multi-asset-small-account-benchmark.md)** across **`1,043,423`** real Pepperstone M5 bars (`7` instruments, `2025-01` → `2026-12`): proved `XAUUSD` `NY 09:30–09:45 15m-ORB` (`319` trades / `165/yr`, `+73.9R`, `PF 1.40`) is near-zero correlated (`r = -0.004..-0.034`) with `NAS100` / `USDJPY` / `EURUSD` macro engines; eliminated `BTCUSD` (`-1.6R..-8.0R`), `SpotCrude` (`30.4%` friction, `-5.6R..-16.4R`), and `XAGUSD` (`112.74 USD` min margin); and designed a **3-Phase Capital Ladder** for `160 USD` Demo → `125 USD` Live (`NAS100 + USDJPY + EURUSD` below `220 USD`, unlocking `XAUUSD` at `220 USD`, turning `125 USD` into `262.8 USD` in 2026 cold-start / `955.8 USD` over 2 years at `5%` risk).
- **`[2026/12/07]`** Completed **`233/233` Date-Redacted Gemini 4 Hydrogen Blind Backtest** (`thinkingLevel="low"`, `0` API errors, `142 SKIP / 46 SHORT / 45 LONG`) on 2-year `EUR/USD`: combining Gemini 4 catalyst filtering + `-35%` Pullback Watchline with Qullamaggie `1.5×ATR` stops & `M15 10 EMA` exits lifted `PF` to **`1.39` (`QM_Split10E`, `WR 60.0%`)–`1.55` (`QM_Full10E`, `+9.75R`)** and cut MaxDD by **`66%`** (`12.74R → 4.37R`) over pure mechanical entries (`+2.73R` / `11.51R DD` on Gemini `SKIP`s); falsified `EUR/USD` `5m-ORB`, small-sample ML, and Anti-Martingale streak doubling; and uncovered a live [`risk.py`](src/eventlens/trading/risk.py#L223-L227) bug where `allowed_entry_sessions=("london", "overlap")` accidentally blocked `100%` of `14:00 NY` (`late_ny`) FOMC decisions (`69%–82%` of total backtest profit).
- **`[2026/12/05]`** Deployed commit `b6a4e69` fixing four production runtime/evolution/dashboard issues on `eventlens-demo-01`: eliminated the `12h` bridge watchline freeze across quote-file rotations, corrected review lag timestamp attribution, guarded deduplication retries, and prevented false NFP miss rollbacks in `evolution.sqlite` (`188/188` pytest green).
- **`[2026/12/01]`** Eliminated an `11.3s` `observer.sqlite` full-table scan (`observer_polls`) on live risk checks and hardened bridge send-queue recovery: rewrote `evaluate_observer_stream_health` in `src/eventlens/observer.py` using recursive CTE index skip-scans, `observer_sightings` join, and index-only B-tree counts (`idx_observer_polls_health`, `< 10ms` + optional `provider` filter, `WAL` `synchronous=NORMAL`), moved `source_health_provider` off the `asyncio` event loop via `asyncio.to_thread` *before* snapshotting `post_market` in `src/eventlens/runtime.py` so source-health queries can never age live quotes past `max_quote_age`, and added `TCP_USER_TIMEOUT = 25000` with tighter `15s/5s/3` keepalives in `libtcpkeepalive.so`. Concurrent cloud validation recorded the first live Meta-Optimizer Arena promotion (**`v5.0` → `v5.1`**, `42.9%` capture) and `v5.1`'s first profitable live Demo trade (`+5.6p` / `+1.00 USD`).
- **`[2026/11/30]`** Hardened cloud `24×5` runtime concurrency & bridge resilience: enabled SQLite `WAL` mode + `busy_timeout=15000` across all runtime/broker/quote stores (`synchronous=NORMAL` on `QuoteStore`), made `evolve-tick` lazily skip redundant 21-day quote bar scans when no newly matured events exist, added `flock` serialization + `IOSchedulingClass=idle` on background dashboard/evolution units, injected container `LD_PRELOAD` TCP keepalives (`libtcpkeepalive.so`, `25s/10s/4`) with Docker bridge `MTU=1460`, and exempted daily NY `16:55–17:15` rollover lulls in the watchdog and `EventLensCliBridge.cs` (`MaxIdleTickSeconds=1200`).
- **`[2026/11/27]`** Shipped the **Auto-Evolution & Anti-Turtle Reward Engine** (`src/eventlens/evolution.py`, `eventlens-shadow evolve-tick`, `eventlens-evolution.timer`): settles matured `4h` events every `30m` using strict anti-turtle penalties (`alpha_miss = 1.0x`, `1.25x` on missed `T3 >= 25p` moves, `+0.05` idle avoid cap), enforces a `>= 40%` qualified opportunity capture veto, runs a `6`-cluster / `48h` Meta-Optimizer Arena that hot-reloads `active_strategy.json` within hard bounds, protects Demo capital via a **dual-trigger auto-rollback circuit breaker** (`2` consecutive stop-losses / `-2.0R` live OR `<= -1.5` matured anti-turtle reward score), and exposes the live **Auto-Evolution Scoreboard** in `docs/dashboard/index.html`.
- **`[2026/11/26]`** Released & deployed **Strategy v5** (`single-pass-agent-v5.0`): added `GeminiClient` (`gemini-4-hydrogen`, `thinkingLevel="low"`) + `DeepSeekClient` automatic failover (`src/eventlens/gemini.py`), `london`/`overlap` entry gating, causal `1h/4h` HTF & `5m` anti-chase hard guardrails, `T2_mid_swing` protection (`14p SL / 24p TP / +10p->6p trailing / 4h`), daily NY rollover reset for `"market-state-watch"` (`trading_day_window`), and pure event-driven breakout reviews. Lifted `--kill-switch` on `eventlens-demo-01` for controlled Demo forward validation.
- **`[2026/11/25]`** Shipped **Stage A Workbench & Deliverables 1–3** per **[Commander Blueprint v2](docs/blueprint-v2.md)** ([中文版](docs/blueprint-v2_CN.md)): read-only `eventlens-shadow export-research` (`src/eventlens/research_lab.py`) syncing 14+ day real cloud tick/news telemetry (`chart-lab.json`), interactive **Tab 3 `Chart Lab`** in the Web Dashboard, and the **[Google Colab Quant & Reward Lab](https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb)** notebook.
- **`[2026/11/24]`** Completed forensic autopsy of the Nov 11–24 Pepperstone Demo run (`6 trades, 0W/6L, -11.62 USD`). Activated `--kill-switch` on the GCP VM to halt unvalidated Demo entries while continuing uninterrupted `24×5` quote & macro feed capture.
- **`[2026/11/19]`** Released `single-pass-agent-v4.1`, `tier1-eurusd-filter-v2` (cutting daily LLM evaluations from `80/day` to `~24–27/day`), tighter `8.0p/6.0p` trailing profit locks, NY pre-close entry cutoffs, and a redesigned main-screen Web Dashboard with inline CoT reasoning drawers.
- **`[2026/11/11]`** Built headless `.NET 6` `EventLensCliBridge.algo` on Ubuntu 24.04 (`cTrader.Automate 1.0.21`), passed disconnected metadata checks, `demo-reconcile`, and bounded `1,000 EUR` Pepperstone Demo `demo-smoke`, entering `24×5` cloud observation.

---

## 1. Introduction

**EventLens** is a neuro-symbolic, empirical intraday macro trading & research system focused on **EUR/USD**, organized around one auditable pipeline:

> **Macro Event (Arrival-Clocked) → Persistent Thesis Memory → Deterministic Risk Gate → Shadow / Demo Execution**

Instead of treating an LLM as an unconstrained black-box trader, EventLens enforces a strict architectural separation between **semantic reasoning** and **deterministic execution safety**:

- **Zero Credential Custody:** The LLM (`Gemini 4 Hydrogen` primary with automatic `DeepSeek` failover via `FailoverModelClient`) only receives structured context and outputs bounded JSON proposals—it never touches broker keys or raw order endpoints.
- **Deterministic Risk & Exit Authority:** Pure Python guards (`DeterministicHardRiskEngine`) govern `london`/`overlap` session gates, `5m` anti-chase / `4h` HTF counter-trend blocks, `q`-scaled risk budgets (`<= 2%`), daily loss caps (`8 USD`), `--kill-switch` enforcement, and model-free `T2_mid_swing` SL/TP/trailing/timeout exits.
- **Anti-Lookahead Data Integrity:** Every Tier-1 headline and broker tick preserves distinct `source_at`, `published_at`, `received_at`, and `available_at` UTC clocks in SQLite, preventing inadvertent future-information leakage during replay or evaluation.
- **Anti-Turtle Auto-Evolution:** Matured events settle causally with full `1.0x–1.25x` missed-opportunity penalties; every `6` matured clusters or `48h` candidate profiles compete under a `>= 40%` capture-rate veto and dual-trigger auto-rollback (`2` losses or `<= -1.5` reward score).

---

## 2. System Architecture & Safety Boundaries

```mermaid
flowchart LR
    subgraph LiveRuntime["Live 24x5 Cloud Runtime (GCP Ubuntu 24.04 + Docker)"]
        News["Tier-1 English Feeds<br/>(investingLive, ECB, Fed, BEA, FF)"] --> Filter["tier1-eurusd-filter-v2<br/>Dedup & Multi-Event Bundler"]
        Bridge["EventLensCliBridge (.NET 6)<br/>Pepperstone Demo Bid/Ask Quotes"] --> Quotes["QuoteStore<br/>1h/4h Causal Lookups & Razor Gate"]
        Filter --> Agent["SinglePassTradingAgent v5.0<br/>Gemini 4 Hydrogen + DeepSeek Failover"]
        Quotes --> Agent
        Agent --> Risk["DeterministicHardRiskEngine<br/>london/overlap · 5m/4h · 2% Sizing"]
        Risk --> Ledger["SQLiteShadowLedger / CLI Demo<br/>T2 Exits (14p/24p/+10p/6p/4h)"]
        Ledger --> Dash["Sanitized Snapshot & Chart Lab -> GitHub Pages"]
    end

    subgraph AutoEvo["Autonomous Evolution & Anti-Turtle Loop (every 30m)"]
        Ledger --> Settle["Causal 4h Settlement & -1.0x/-1.25x Miss Penalty"]
        Settle --> Guard{"Dual Rollback Guard<br/>(>=2 Losses OR Score <= -1.5)"}
        Guard -- "Healthy + 6 Clusters/48h" --> Arena["Meta-Optimizer & Capture >= 40% Arena"]
        Guard -- "Tripped" --> Hot["Rollback & Blacklist Hash"]
        Arena -- "Promoted" --> Hot["active_strategy.json Hot-Reload"]
        Hot --> Agent
        Hot --> Risk
    end
```

### Subsystem Breakdown

| Layer | Canonical Modules | Implemented Responsibilities & Safeguards |
|---|---|---|
| **Information Intake** | `src/eventlens/sources/english_tier1.py`, `src/eventlens/observer.py`, `src/eventlens/latency.py` | Captures Tier-1 English macro feeds; `tier1-eurusd-filter-v2` drops session roundups, option expiries, and non-G2 noise; tracks 4D feed health and strict arrival clocks without fabricating missing release timestamps |
| **LLM & Failover Memory** | `src/eventlens/gemini.py`, `src/eventlens/deepseek.py`, `src/eventlens/trading/agent.py`, `src/eventlens/memory.py`, `src/eventlens/sqlite_memory.py` | Runs `GeminiClient` (`gemini-4-hydrogen`, `thinkingLevel="low"`) with automatic `DeepSeekClient` failover (`FailoverModelClient`), `single-pass-agent-v5.0` structured JSON proposals, and hot-reloadable dynamic prompt rules |
| **Quotes & HTF Metrics** | `src/eventlens/quotes.py`, `src/eventlens/sources/ctrader_demo.py`, `ctrader/EventLensCliBridge/` | Streams `12h`-rotated Pepperstone Demo EUR/USD ticks; computes DST-aware FX sessions, `O(log N)` causal `1h`/`4h` lookups, and `UsdPerOneLot` / `UsdPerMillionUsdVolume` Razor commission accounting |
| **Hard Risk & T2 Exits** | `src/eventlens/trading/risk.py`, `src/eventlens/trading/portfolio.py`, `src/eventlens/trading/execution.py`, `src/eventlens/trading/ctrader_cli_broker.py` | Enforces `london`/`overlap` entry gating, `5m` chase & `4h` counter-trend blocks, `2%` risk sizing, `8 USD` daily loss guard, `ClosingDealId` Demo verification, `!Account.IsLive` hard block, and `T2_mid_swing` (`14/24/+10/6/4h`) exits |
| **Auto-Evolution Engine** | `src/eventlens/evolution.py`, `src/eventlens/research_lab.py` | Runs every `30m` via `eventlens-evolution.timer`: `4h` causal settlement with strict anti-turtle penalties (`1.0x`, `1.25x` T3), `>= 40%` capture gate, `6`-cluster/`48h` Meta-Optimizer Arena, `active_strategy.json` hot-reload, and dual-trigger auto-rollback |
| **Runtime & Web UI** | `src/eventlens/runtime.py`, `src/eventlens/shadow_cli.py`, `src/eventlens/dashboard.py`, `docs/dashboard/index.html` | Single-process `ShadowRunner` with NY daily watch-review reset, read-only SQLite diagnostics, `Chart Lab`, and live Auto-Evolution Scoreboard synchronization |

---

## 3. Empirical Evaluation & Live Telemetry

EventLens treats **unfiltered empirical benchmarks and live forward telemetry** as first-class scientific evidence—publishing every verified edge alongside every falsified hypothesis and live production bug.

### Nov 13 – Dec 22, 2026 · Live Cloud Demo Forward Track Record (Pepperstone `#5298703`, `24` Closed Trades)

Account equity moved from **`176.10 USD`** → **`161.22 USD`** across all `24` closed Demo trades (`10W / 14L`, **`-14.88 USD`** net including `$3.72` fees; intake funnel: `4,280` raw macro items → `711` LLM evaluations → `35` proposals → `23` approved / `12` risk-blocked; `19/24` trades embed interactive `M5/M1` K-lines in the single-page dashboard). Broken down transparently by iteration phase:

| Phase | Window | Closed | W / L (`WR`) | Net PnL (USD) | Profit Factor | Engineering Outcome |
|---|---|---:|---|---:|---:|---|
| **① Legacy `v3.2–v4.1`** | `11/13–11/24` | `6` | `0W / 6L` (`0.0%`) | **`-11.62`** | `0.00` | Asian/chase/session-wrap failures; halted Nov 24 & retired |
| **② Multi-Asset Trial (`USD/JPY` + `NAS100`)** | `12/16` | `2` | `0W / 2L` (`0.0%`) | **`-13.04`** | `0.00` | First live orders exposed tight-ATR oversizing & SL sync bugs; disabled same day |
| **③ Core Pure `EUR/USD Strategy v5.x`** | `11/30–12/18` | **`16`** | **`10W / 6L` (`62.5%`)** | **`+9.78`** | **`1.67`** | Included **6-trade win streak** (`12/04–12/16`); **`10W / 5L` (`66.7%`), `+$10.42`, `PF 1.74`** excl. `12/16` `-$0.64` collateral close; auto-promoted to **`v5.4`** on `12/18` |

### Dec 2026 · 2-Year `EUR/USD` Gemini 4 Blind Benchmark (`233/233`, Date-Redacted)

Across `233` exact-timestamp Fed/FOMC & US Macro releases (`2025-01` → `2026-12`, real Pepperstone `0.70p` round-trip cost, strict single-position non-overlapping execution), `gemini-4-hydrogen` (`thinkingLevel="low"`, `0` API errors, `142 SKIP / 46 SHORT / 45 LONG`) acted as a verified **noise filter & drawdown compressor**—but only after replacing fixed pip targets with dynamic `1.5×ATR` + Qullamaggie exits:

| Strategy & Execution Chassis | Trades (`n`) | Win Rate | Net R | PF | MaxDD (`R`) | MC `P(<$140)` | Key Finding |
|---|---:|---:|---:|---:|---:|---:|---|
| **Live Baseline (`v5.1`)**: Pure Mechanical + `Fixed14p+v5.1` | 88 | 56.8% | **`-1.32R`** | 0.97 | 8.44R | 42.0% | Fixed `25p TP / +11->6p` caps winners |
| **Live Baseline (`v5.1`)**: Gemini 4 Resonant + `Fixed14p+v5.1` | 41 | 58.5% | **`-0.18R`** | 0.99 | 3.94R | 20.0% | LLM filter alone cannot rescue rigid exits |
| Pure Mechanical + `ATR1.5+QM_Full10E` | 86 | 25.6% | `+11.39R` | 1.29 | **12.74R** | 37.8% | Exposed to macro whipsaws (`L9`) |
| **Gemini 4 Resonant + `ATR1.5+QM_Split10E`** (`50% @ +1R`) | **40** | **60.0%** | **`+6.72R`** | **1.39** | **3.91R** | **9.3%** | Balanced win-rate + low drawdown (`Fed +4.6R, Mac +2.1R`) |
| **Gemini 4 Resonant + `ATR1.5+QM_Full10E`** (`M15 10 EMA`) | **40** | 27.5% | **`+9.75R`** | **1.55** | **4.37R** | 17.5% | **`-66%` MaxDD**, highest `PF` (`Fed +5.2R, Mac +4.6R`) |
| Counterfactual Gemini `SKIP`s (`ATR1.5+QM_Full10E`) | 45 | 24.4% | `+2.73R` | 1.13 | **11.51R (`L14`)** | 35.5% | Confirms rejected events are low-quality churn |

> [!NOTE]
> **Live `late_ny` FOMC Whitelist Shipped (M1, `2026/12/14`):** Earlier production [`src/eventlens/trading/risk.py`](src/eventlens/trading/risk.py) restricted entries to `allowed_entry_sessions=("london", "overlap")` (`<= 12:00 NY`), accidentally rejecting **100% of `14:00 NY` (`late_ny`) FOMC decisions** (including Dec 9 `19:00 UTC`), which accounted for **`+5.54R / +6.72R` (`82%`)** of `QM_Split10E` profit and **`+6.70R / +9.75R` (`69%`)** of `QM_Full10E` profit. M1 (`fb2f402` + `132888f`, now live on `eventlens-demo-01`) enables `allow_late_ny_fomc_events=True` while preserving the `14:55 NY` entry cutoff. Meanwhile, `EUR/USD` `5m-ORB`, `2025 -> 2026` Walk-Forward ML (`bottom 50% > top 50%`), and Anti-Martingale streak doubling remain **falsified** and excluded.

### Dec 2026 · 7-Asset × 9-Engine Small-Account Championship (`1,043,423` Real M5 Bars)

Full machine-readable benchmark & discrete account curves → **[`docs/research/2026-12-multi-asset-small-account-benchmark.md`](docs/research/2026-12-multi-asset-small-account-benchmark.md)**:

| Verdict | Instrument + Engine + Exit | Cost / ATR | Trades (`n/yr`) | 2yr NetR | PF | `2025 NetR` → `2026 NetR` | Daily Corr vs `XAU` |
|---|---|---:|---:|---:|---:|---|---:|
| **PASS** | **`XAUUSD` + `NY_15mORB` (`09:30 NY`) + `QM_Full20E_Pyr`** | **`7.8%`** | **319 (`165/yr`)** | **`+73.9R`** | **1.40** | **`+48.7R (171)` → `+25.2R (148)`** | `1.000` |
| EDGE | `XAUUSD` + `NY_15mORB` + `QM_Full10E` (`WR 54.2%`) | **`7.8%`** | 319 (`165/yr`) | `+41.1R` | 1.27 | `+32.1R (171)` → `+9.1R (148)` | `1.000` |
| EDGE | **`USDJPY` + `Macro_PB35` + `QM_Full20E_Pyr`** | `16.9%` | 66 (`34/yr`) | **`+52.2R`** | **2.21** | **`+13.5R (20)` → `+38.7R (46)`** | `-0.034` |
| EDGE | **`NAS100` + `Macro_5mORB` + `QM_Full20E_Pyr`** | **`7.8%`** | 148 (`77/yr`) | `+40.8R` | 1.47 | **`+31.8R (49)` → `+9.0R (99)`** | `-0.004` |
| EDGE | `NAS100` + `Macro_PB35` + `QM_Full10E` (`WR 59.7%`) | **`7.8%`** | 62 (`32/yr`) | `+15.6R` | **1.60** | `+8.4R (17)` → `+7.2R (45)` | `-0.021` |
| EDGE | `NAS100` + `Macro_Gem4` + `QM_Full20E_Pyr` | **`7.8%`** | 29 (`15/yr`) | `+22.6R` | **2.42** | `+18.7R (5)` → `+3.9R (24)` | — |
| FAIL / ELIM | `NAS100 NY_15mORB`, **`BTCUSD`** (all 9), **`SpotCrude`** (`30.4%`), **`XAGUSD`** (`112.74 USD` mgn) | `21–30%` | — | `-1.6R..-16.4R` | `<0.93` | Single/dual-year losses or disqualified | Falsified |

<details>
<summary><strong>Historical Archive · Nov 11–24, 2026 Live Pepperstone Demo Autopsy (v3.2–v4.1, 6 Trades)</strong></summary>

- **Cumulative Result:** Equity moved from **`176.10 USD` → `164.48 USD`** (`-6.6%`); **`6` trades (`0W / 6L`)**; net PnL **`-11.62 USD`**, MFE capped inside `[+0.2p, +8.5p]`.
- **Pre-Filter Suppression (`v4.1`):** Cut daily LLM calls from `80/day` down to `~24–27/day`.

| Date | Ver | Side | Trigger & Session | Net Pips / Exit | MFE / MAE | 1h / 4h / 12h Drift | Empirical Root Cause |
|---|---|---|---|---|---|---|---|
| `11-13` | `v3.2` | Short | Fed Collins | `-6.7p` (`15m` exit) | `+0.2p` / `-8.3p` | `-5.7p / +1.8p / +5.4p` | Chased `30m` `-20.3p` local floor |
| `11-18` | `v4.0` | Short | European news wrap | `-14.0p` (`14p` SL) | `+6.1p` / `-13.9p` | `-13.1p / -2.8p / -14.5p` | Session-wrap noise |
| `11-19` | `v4.0` | Short | FOMC Minutes | `-3.7p` (NY cutoff) | **`+8.5p`** / `-6.6p` | `+5.5p / -2.1p / +0.9p` | `22p` trailing trigger too wide |
| `11-19` | `v4.0` | Short | NYT Iran strikes (`03:11Z` Asian) | `-14.0p` (`14p` SL) | `+1.0p` / `-13.7p` | `-4.4p / -15.4p / -32.3p` | Asian chase reversed on London open |
| `11-19` | `v4.0` | Long | Philly Fed (`6.3` vs `20.0`) | `-14.1p` (`14p` SL) | **`+8.5p`** / `-13.7p` | `+4.0p / -15.6p / -26.2p` | Tier-2 spike faded vs USD trend |
| `11-24` | `v4.1` | Short | Fed Williams (`23:09Z` Asian) | `-2.0p` (`5h` exit) | `+3.9p` / `-13.0p` | `+1.3p / -2.5p / +4.6p` | Illiquid Asian session |

- **Takeaways Shipped into v5/v5.1:** Triggered `--kill-switch` on Nov 24, separated `MARKET_STATE_WATCH` daily NY rollover reset, added `london/overlap` gating & HTF guards, and later exposed the `late_ny` FOMC & fixed-bracket mismatch above.
</details>

### Epistemic Boundary Matrix

| Verification Tier | Current Evidence |
|---|---|
| **Offline-Verified** | **`202` automated tests** (`pytest -q`), strict `mypy src` (`30 source files`), `ruff check .`, and `ruff format --check .` covering Gemini 4 failover, Strategy v5 single-asset hard risk, Blueprint v3 research modules, Auto-Evolution dual rollback, batched online storage pruning, and single-page K-line dashboard exports |
| **Live-Observed** | Ubuntu 24.04 GCP `gemini-4-hydrogen` live connectivity, **single-symbol `EURUSD` `.NET 6` bridge**, pure **`EUR/USD Strategy v5.4`** execution on Demo `#5298703` (`v3_enabled=false`, `14:00 NY` FOMC whitelist active, `10W/6L` & `PF 1.67` over `Nov 30 – Dec 18`), `demo-reconcile`, continuous `24×5` tick & Tier-1 macro capture (`Nov 11–present`), and single-page per-trade K-line Dashboard sync |
| **Autonomous Evolution** | Cloud `eventlens-evolution.timer` (`30m` settlement, `-1.0x / -1.25x` T3 miss penalties, `>= 40%` capture veto, `6`-cluster/`48h` Meta-Optimizer Arena, `active_strategy.json` hot-reload, and `2`-loss / `-1.5` score rollback guard) |
| **Hard-Blocked** | Real-money Live broker endpoints and accounts (`!Account.IsLive` enforced in code & execution bridge) |

---

## 4. Multi-Asset Small-Account Blueprint (v3)

Grounded in **`1,043,423`** real Pepperstone M5 bars (`2025-01` → `2026-12`) and **`233/233`** date-redacted Gemini 4 blind runs, **[Blueprint v3](docs/blueprint-v3-multi-asset.md)** ([中文版](docs/blueprint-v3-multi-asset_CN.md)) upgrades EventLens from single-pair `EUR/USD` (`~35` trades/yr) to an orthogonal multi-asset dual-track architecture aligned specifically for **`160 USD` Demo → `125 USD` Live** (`5.0%` max risk/trade, `12%` open-risk cap, `70%` **Margin-Clamp** sizing, `35 USD` floor):

### Three-Phase Automatic Capital Ladder

| Phase / Capital Band | Unlocked Tracks & Assets | Why `$125` Must Stage Below `$220` | 2026 Cold-Start → 2yr Clamped (`5%` Risk) |
|---|---|---|---|
| **Phase 1 (`35–220 USD`)** | **Track A Macro + Gemini 4 (`-35%` Pullback):** `NAS100` + `USDJPY` + `EURUSD` (`late_ny` FOMC fixed) | In 2026 Gold vol (`~3,800 USD/oz`), `XAUUSD` `1 oz` min-lot stop averaged `11.14 USD` (rejecting `84%` of trades at `$125`); fine-lot Macro (`0.49–2.90 USD` SL) runs with `0` min-lot skips | `Phase 1 Only`: **`252.2 USD`** (`108` trades, `+102%`) → **`416.1 USD`** |
| **Phase 2 (`220–600 USD`)** | Auto-unlock **Track B (`XAUUSD` `09:30–09:45 NY` `15m-ORB`)** + `0.5x` Free-Roll Pyramid (`qty >= 2 * step`) | Zero daily correlation (`r = -0.004..-0.034`) raises annual cadence to `~215–245/yr` and compresses portfolio DD | **`Ladder220 + Pyr`**: **`262.8 USD`** (`DD 35.2%`) → **`955.8 USD`** (`160 USD` Demo 2026 cold-start: **`450.4 USD`**) |
| **Phase 3 (`>= 600 USD`)** | Automatic risk taper (`5% → 4%`, then `2.5% >= 1,500 USD`) | Protects multi-bagger compounding while prohibiting `8%+` over-risk (`86.5%` DD / `19.5%` bust) | Benchmark data → **[Benchmark Report](docs/research/2026-12-multi-asset-small-account-benchmark.md)** |

### 4-Milestone Rollout & Demo-First Promotion Gate

| Milestone | Scope | Status / Deliverable |
|---|---|---|
| **M1 · Live `EUR/USD` Bugfix & Exit Upgrade** | Allow `late_ny` (`14:00 NY` FOMC, retain `14:55` cutoff), exclude non-FX wraps from anti-turtle rollback, and add `qullamaggie.py` (`1.5×ATR` + `+1R` BE / Split / `M15 EMA`) | **✅ Active on Demo VM** (`fb2f402`, `132888f`) |
| **M2 · Multi-Symbol Bridge & Ladder Core** | Multi-symbol `.NET 6` `EventLensCliBridge`, `InstrumentSpec`, causal M5/M15/H1 bar/ATR/EMA builders, `Margin-Clamp`, `CapitalLadderPolicy`, and `PortfolioHardRiskEngine` | **⏸️ Retained in Repo / Disabled on VM** (pure `EURUSD` bridge) |
| **M3 · Multi-Asset Orchestrator & Track B Gold** | `v3_orchestrator.py`, `structural_orb.py`, `macro_router.py`, multi-symbol Demo broker orders, and legacy review dedup unblock | **⏸️ Paused Dec 16** (core fixes kept; refocused on pure `EUR/USD v5.0`) |
| **M4 · Pure `EUR/USD` Forward Validation Gate** | Run pure **`EUR/USD Strategy v5.4`** on Demo `#5298703` to build a clean closed-trade sample with `100%` `ClosingDealId` reconciliation and positive expectancy | **⏳ Active (`EUR/USD Strategy v5.4`)** (`10W/6L`, `PF 1.67`, `v3_enabled=false`) |

<details>
<summary><strong>Historical Archive · Completed Blueprint v2 (Stages 0–4, Nov 25 – Dec 5, 2026)</strong></summary>

| Stage | Outcome | Archive |
|---|---|---|
| **Stage 0 · Safety Halt** | Engaged `--kill-switch` on Nov 24 while collecting continuous tick (`live-quotes.sqlite`) and news (`observer.sqlite`) streams | Complete |
| **Stage 1–3 · Chart Lab & Colab Reward** | Shipped `export-research`, bilingual interactive `Chart Lab`, `±60m` attribution, and `stage_a_quant_reward_lab.ipynb` | Complete |
| **Stage 4 · Strategy v5 & Auto-Evolution** | Deployed `gemini-4-hydrogen` (`v5.0 → v5.1`), `30m` anti-turtle `evolve-tick`, dual rollback, and `b6a4e69` stability fixes | Live on Demo VM |

Full v2 specification → **[docs/blueprint-v2.md](docs/blueprint-v2.md)**
</details>

---

## 5. Live Bilingual Web Dashboard

Monitor live equity, open/closed Demo positions, triggering news catalysts, Chain-of-Thought (`CoT`) feedback drawers, and v3 multi-asset benchmarks directly from the browser:

- **Hosted Single-Page Live Dashboard:** **[https://lohis-aimbot.github.io/eventlens/dashboard/](https://lohis-aimbot.github.io/eventlens/dashboard/)**
- **Stage A Colab Quant & Reward Lab:** **[Open in Google Colab ↗](https://colab.research.google.com/github/lohis-aimbot/eventlens/blob/main/notebooks/stage_a_quant_reward_lab.ipynb)** (`notebooks/stage_a_quant_reward_lab.ipynb`)
- **Project Visual Overview:** **[https://lohis-aimbot.github.io/eventlens/](https://lohis-aimbot.github.io/eventlens/)**
- **Streamlined Single-Page Layout:** Top `EUR/USD` live ticker & 4 KPI cards (equity, open position, win-rate stats, `EUR/USD Strategy v5.0` risk profile & FOMC badge), equity curve + clickable daily PnL bars, **Daily Trade Review with per-trade interactive `M5/M1` K-lines** (All/Winners/Losers filter, entry/exit/SL/TP markers, `MFE/MAE`, and AI Feedback), plus collapsible Auto-Evolution & Key Macro Decisions drawers—with **`中文 / EN`** toggle, Light/Dark themes, and mobile **PWA** install.

---

## 6. Quickstart & Reproducible Verification

Requires **Python 3.11+**. All CI verification steps run locally with **no broker credentials or LLM API keys**:

```bash
git clone https://github.com/lohis-aimbot/eventlens.git
cd eventlens

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'

# Run full quality & test gate (CI parity: 202 tests)
ruff check .
ruff format --check .
mypy src
pytest -q
python -m build
```

### Primary CLI (`eventlens-shadow`)

```bash
# Inspect all runtime subcommands and risk/strategy options
eventlens-shadow --help
eventlens-shadow start --help

# Export sanitized 14+ day K-line, 3-tier labels & ±60m attributed news bundle for Colab / Chart Lab
eventlens-shadow export-research --output-dir ./research-bundle

# Run one Auto-Evolution settlement, dual-trigger rollback & 6-cluster arena check
eventlens-shadow evolve-tick --no-call-model

# Launch the local read-only Web Dashboard (with live Chart Lab, Auto-Evolution & /api/chart-lab)
eventlens-shadow dashboard
```

| Subcommand | Role |
|---|---|
| `start` / `stop` / `recover` | Run the single-process intraday Shadow / opt-in Demo loop (with `--active-strategy` hot-reload), drain cleanly on `SIGTERM`, or reconcile crash state |
| `evolve-tick` | Settle matured `4h` events with anti-turtle miss penalties (`1.0x / 1.25x`), enforce dual rollback (`>= 2` losses or `<= -1.5` reward score), and run the `6`-cluster / `48h` Meta-Optimizer Arena |
| `status` / `report` | Open SQLite databases strictly read-only (`?mode=ro`) to audit equity, decisions, latency, and events |
| `demo-reconcile` / `demo-smoke` / `demo-unlock` | Reconcile `EventLensCliBridge` Demo state, run bounded `1,000–2,000 EUR` smoke verification, or unlock ambiguous states |
| `export-research` | Export strictly sanitized `chart-lab.json`, `bars_m1.csv.gz`, `M5/M15/H1` CSVs, 3-tier setups, and counterfactual `events.json` |
| `export-dashboard` / `dashboard` | Export sanitized static snapshots (`dashboard-live`) or serve the local read-only dashboard + `/api/chart-lab` |

Headless `24×5` Linux provisioning & Docker `.NET 6` bridge runbook → **[docs/cloud-24x5-deployment.md](docs/cloud-24x5-deployment.md)**

---

## 7. Repository Map & Documentation

<details>
<summary><strong>Repository structure (verified 30 source files &amp; deployment tree)</strong></summary>

```text
eventlens/
├── src/eventlens/
│   ├── contracts.py                 Immutable Pydantic schemas & strict UTC clock checks
│   ├── observer.py                  Tier-1 macro capture, revisions & 4D stream health
│   ├── latency.py                   Clock-lag decomposition utilities
│   ├── quotes.py                    QuoteStore, DST FX sessions, 1h/4h lookups & Razor policy
│   ├── memory.py / sqlite_memory.py Durable SQLite evidence & immutable thesis revisions
│   ├── gemini.py / deepseek.py      Gemini 4 (thinkingLevel) primary & DeepSeek failover JSON clients
│   ├── evolution.py                 Auto-Evolution Engine, anti-turtle arena, hot-reload & dual rollback
│   ├── runtime.py                   IntradayEventRuntime, daily watch-review reset & ShadowRunner
│   ├── shadow_cli.py                eventlens-shadow CLI entrypoint (`start`, `evolve-tick`, etc.)
│   ├── dashboard.py                 Sanitized dashboard & Auto-Evolution exporter + local server
│   ├── research_lab.py              Read-only Stage A exporter, 3-tier MFE/MAE, ±60m & anti-turtle Net-R
│   ├── sources/
│   │   ├── english_tier1.py         investingLive, ECB, Fed, BEA, FF & tier1-eurusd-filter-v2
│   │   ├── ctrader_demo.py          Containerized Demo quote tailer & bridge handshake
│   │   └── events.py                Source & filter contracts
│   └── trading/
│       ├── agent.py                 SinglePassTradingAgent (single-pass-agent-v5.0 + hot-reload prompt)
│       ├── portfolio.py             Target sizing, q-dependent budgets & Margin-Clamp quantizer
│       ├── risk.py                  DeterministicHardRiskEngine, CapitalLadderPolicy & PortfolioHardRiskEngine
│       ├── qullamaggie.py           Dynamic 1.5xATR stops, +1R BE, Split, Free-Roll Pyramid & M15 EMA exits
│       ├── structural_orb.py        Track B XAU/USD NY 09:30–09:45 15m-ORB + H1 EMA(20) filter
│       ├── macro_router.py          Track A Gemini 4 macro router -> NAS100 / USDJPY / EURUSD watchlines
│       ├── v3_orchestrator.py       Durable SQLite MultiAssetV3Orchestrator (Track A/B + Qullamaggie loop)
│       ├── execution.py             SQLiteShadowLedger & model-free T2 pip SL/TP/trailing
│       └── ctrader_cli_broker.py    Multi-symbol fractional ClosingDealId-verified CLI Demo execution (!IsLive)
├── ctrader/EventLensCliBridge/      Multi-symbol .NET 6 cBot (cTrader.Automate 1.0.21) + packages.lock.json
├── deploy/gcp/                      Ubuntu 24.04 setup, Docker compose, watchdog, evolution timer & units
├── docs/
│   ├── blueprint-v3-multi-asset.md / _CN.md Multi-Asset Small-Account Blueprint v3 ($160 Demo -> $125 Live)
│   ├── blueprint-v2.md / _CN.md     Signed-off Commander Blueprint v2 (Stages 0-4)
│   ├── dashboard/                   Live bilingual PWA Web Dashboard, Evolution Scoreboard, Chart Lab & v3 Lab
│   └── research/                    2-yr multi-asset & Gemini 4 benchmarks, audits & FOMC studies
├── configs/ & notebooks/            Stage A Colab Quant & Reward Lab + diagnostic notebooks
└── tests/                           200 unit, protocol, integration, cloud-audit, v3 multi-asset & evolution tests
```
</details>

### Documentation Index

| Document | Focus |
|---|---|
| **[Multi-Asset Small-Account Blueprint v3 (EN / 中文)](docs/blueprint-v3-multi-asset.md)** | `$160 Demo → $125 Live` expectation alignment, 3-Phase Capital Ladder, Track A/B multi-asset design & 4-milestone rollout |
| **[2-Year Multi-Asset & Gemini 4 Benchmark](docs/research/2026-12-multi-asset-small-account-benchmark.md)** | `1.04M` real M5 bars across 7 symbols, `233/233` Gemini 4 blind stats, FOMC bug audit & [machine-readable JSON](docs/research/2026-12-multi-asset-small-account-benchmark.json) |
| **[Commander Blueprint v2 (EN / 中文)](docs/blueprint-v2.md)** | Nov 11–24 live Demo autopsy, Stage A/B roadmap, `Net-R` reward math, exit templates & Chart Lab spec |
| **[Architecture & Module Map](docs/architecture.md)** | Subsystem responsibilities and neuro-symbolic boundaries |
| **[Cloud 24×5 Deployment](docs/cloud-24x5-deployment.md)** | Ubuntu 24.04 `systemd` + Docker `EventLensCliBridge` provisioning and Demo acceptance gates |
| **[Observer & Live Quotes](docs/observer.md)** | Arrival-clock taxonomy, 4D stream health ([acceptance](docs/observer-acceptance.md)), and [quote cost policy](docs/live-quotes.md) |
| **[Memory & Reasoning Setup](docs/memory.md)** | Thesis lifecycle and [safe credential management](docs/reasoning.md) |
| **[Shadow Acceptance & Audits](docs/shadow-acceptance.md)** | Early live Shadow observations, [Nov 4 audit](docs/research/overnight-20261104-shadow-audit-and-prompt-draft.md), and [Nov 11 cloud preflight](docs/research/2026-11-11-cloud-preflight-audit.md) |
| **[Historical Roadmap](docs/roadmap.md)** | Original Stage 0–5 milestones linking to Blueprint v2 |

---

> [!IMPORTANT]
> **Research Boundary & Disclaimer:** EventLens is built strictly for quantitative systems research and educational demonstration. Real-money Live broker endpoints and accounts are permanently hard-blocked in code (`!Account.IsLive`). Cloud execution runs exclusively on an isolated Pepperstone Demo account guarded by `2%` max per-trade risk, an `8 USD` daily loss cap, and the dual-trigger Auto-Evolution rollback circuit breaker; past Demo or offline observations do **not** guarantee future trading profitability.
