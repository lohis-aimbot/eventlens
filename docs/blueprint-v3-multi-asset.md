<p align="center">
  <a href="blueprint-v3-multi-asset.md"><strong>English</strong></a> · <a href="blueprint-v3-multi-asset_CN.md">简体中文</a> &nbsp;|&nbsp;
  <a href="../README.md">Repository Home</a> &nbsp;·&nbsp;
  <a href="blueprint-v2.md">Blueprint v2</a> &nbsp;·&nbsp;
  <a href="research/2026-12-multi-asset-small-account-benchmark.md">2-Year Benchmark Report</a> &nbsp;·&nbsp;
  <a href="https://lohis-aimbot.github.io/eventlens/dashboard/">Live Web Dashboard ↗</a>
</p>

# EventLens Multi-Asset Small-Account Architecture Blueprint v3

> **Alignment Target:** `$160 USD` Pepperstone Demo Forward Validation -> `$125 USD` Planned Small Live Capital  
> **Empirical Evidence Base:** `1,043,423` real Pepperstone M5 bars across 7 instruments (`2025-01` → `2026-12`) + `233/233` date-redacted `gemini-4-hydrogen` blind evaluations  
> **Safety Boundary:** Code-level `!Account.IsLive` hard block stays armed until Milestone 4 Demo Promotion Gate passes; live cloud VM untouched in this specification.

---

## 1. Small-Account Expectation Alignment (`$160` Demo / `$125` Live)

Account compounding is governed strictly by discrete expectancy and frequency:

> `Terminal_Multiple ≈ (1 + f * E[R]) ^ N`

where `f` is per-trade risk fraction, `E[R]` is net expectancy per trade after full spread/commission/slippage, and `N` is annual executed trade count. Two full years of Pepperstone testing prove why **neither the current `EUR/USD` setup nor naive Day-1 Gold** works on `$125 USD`:

1. **Why Current Single-Asset `EUR/USD` (`2%` risk, `~35` trades/yr) Cannot Scale Small Capital:**
   Even pairing date-redacted Gemini 4 filtering with improved Qullamaggie exits (`QM_Full10E`, `E[R] = +0.24R`, `PF = 1.55`), `10,000x` Monte Carlo from `$163.82` yields only **`$186.8` median equity after 1 year** (`1.1%` doubling probability, `0%` `>=5x`). Meanwhile, the currently deployed `Fixed14p+v5.1` chassis (`14p SL / 25p TP / +11->6p trail`) scored negative over 2 years (`-0.18R`, `PF 0.99`), and [`src/eventlens/trading/risk.py`](../src/eventlens/trading/risk.py#L223-L227) accidentally blocks 100% of `14:00 NY` FOMC releases (`allowed_entry_sessions=("london", "overlap")`).
2. **Why Naive Day-1 `XAUUSD` Fails on `$125` in the 2026 Volatility Regime:**
   `XAUUSD` `09:30–09:45 NY` `15m-ORB` was the #1 overall frequency/alpha champion (`n=319`, `165/yr`, `+73.9R`, `PF 1.40` across 2025 & 2026). However, Pepperstone's discrete `minVolume = 1 oz` combined with 2026 Gold pricing (`~$3,800/oz`) expanded median `1.5×ATR` stop width from **`$6.29/oz` (2025)** to **`$11.14/oz` (`P75 = $13.67`, 2026)**. Cold-starting `$125` directly on Gold at `5%` risk (`$6.25` budget) rejects `125 / 148` (`84%`) signals (`2026 End = $95.3`).
3. **Why We Use a 3-Phase Automatic Capital Ladder:**
   Starting `$125` exclusively on fine-granularity instruments (`NAS100` `minSL=$2.90`, `USDJPY` `minSL=$0.51`, `EURUSD` `minSL=$0.49`) avoids min-lot rejections (`0` skipped signals in 2026 cold-start -> `$252.2`, `+102%`) and automatically unlocks `XAUUSD` (`r = -0.004..-0.034` orthogonal to macro!) as soon as equity crosses **`$220`**.

### Three-Phase Capital Ladder Specification

| Phase | Equity Band (`USD`) | Unlocked Engines & Instruments | Per-Trade Risk `f` | Hard Sizing & Portfolio Rules |
|---|---|---|---:|---|
| **Phase 1 · Cold Start Seed** | `$35 <= Eq < $220` | **Track A Macro + Gemini 4 (`-35%` Pullback):** `NAS100`, `USDJPY`, `EURUSD` (`XAUUSD` locked) | **`5.0%`** | Discrete floor step (`0.1` NAS / `1000` FX); **Margin-Clamp** to `70%` free margin; max `12%` simultaneous risk; `1` open position/symbol; `QM_Full10E` exit |
| **Phase 2 · Orthogonal Boost** | `$220 <= Eq < $600` | Unlock **Track B (`XAUUSD` NY `09:30–09:45` `15m-ORB`)** + Track A (`~215–230` trades/yr) | **`5.0%`** | Enable `0.5x` Free-Roll Pyramid (`QM_Full20E_Pyr`) **only** when base discrete `qty >= 2 * volumeStep` and main leg hits `+1.0R` (`SL -> BE`) |
| **Phase 3 · Equity Lockstep** | `Eq >= $600` (`>= $1,500`) | All Phase 2 engines active | **`4.0%`** (`2.5%` >= `$1,500`) | Automatic risk taper protects multi-bagger equity while preserving absolute dollar growth |

> **Critical Prohibition on Over-Risking (`8%+` Forbidden):** Both 2-year clamped simulations and 10,000x Monte Carlo confirm that pushing `f` from `5%` to `8%` lowers realized 2-year compounded equity (`$3,419.6 -> $1,927.8`) while jumping max drawdown to `86.5%` and bust risk from `2.8%` to `19.5%`. **Hard risk ceiling is capped at `5.0%` per trade (`12.0%` simultaneous portfolio cap) and hard equity stop-out at `$35 USD`.**

### Expected Performance & Risk Envelope (`$125` Live & `$160` Demo, `2025–2026`)

| Profile | Start (`USD`) | `2026` High-Vol Cold Start | Full `2yr` Run | Expected MaxDD | 1yr MC Bust (`<$30`) | Operator Profile |
|---|---:|---:|---:|---:|---:|---|
| `Phase 1 Only` (`NAS_PB + UJ_F10 + EU`) | `$125` | **`$252.2`** (`108` trades, `+102%`) | `$416.1` (`154` trades) | `39%–42%` | `< 1%` | Cleanest macro-only starter without Gold |
| `Ladder220` (`F10` No-Pyramid Default) | `$125` | `$228.0` (`111` trades) | `$451.1` (`205` trades) | `42%–44%` | `1.4%` | Recommended conservative small-account default |
| **`Ladder220 + Phase 2 Pyr`** | `$125` | **`$262.8`** (`110` trades) | **`$955.8`** (`245` trades) | **`35%–52%`** | `~2.8%` | Best risk-adjusted `$125` small-account growth |
| `$160 Demo Reference` (`Ladder220 F10`) | `$160` | **`$450.4`** (`157` trades, `49` Gold) | `$452.3` (`225` trades) | `35%–56%` | `0.5%–1.4%` | Current Demo forward-validation baseline |

> **Honest Expectation Warning:** Small accounts aiming for multi-fold growth must tolerate **`35%–55%` peak-to-trough drawdowns**, prolonged breakeven stretches (win rates of `25%–55%` under trend-following `M15 EMA` exits), and a non-zero **`~1.5%–3.0%` annual stop-out risk**.

---

## 2. Multi-Asset Dual-Track Architecture

```mermaid
flowchart LR
    subgraph Broker["Pepperstone cTrader (.NET 6 Bridge v2, !IsLive)"]
        Bridge["EventLensCliBridge v2\nEURUSD / NAS100 / USDJPY / XAUUSD"]
    end

    subgraph MarketLayer["Multi-Symbol Market & Indicator Layer"]
        Bridge --> QS["Multi-Symbol QuoteStore\nLive Spread / Margin / Razor"]
        QS --> Bars["Causal M5 / M15 / H1 Aggregator\nM5 ATR14, M15 EMA10/20, Completed H1 EMA20"]
    end

    subgraph TrackA["Track A: Macro + Gemini 4 Brain (NAS100 / USDJPY / EURUSD)"]
        News["Tier-1 US Macro & Fed/FOMC\n(late_ny 14:00 FOMC Enabled)"] --> Gem["Gemini 4 Hydrogen + DeepSeek\nConv >= 3 Catalyst Filter"]
        Gem --> PB["-35% Pullback Watchline\nTape Agree >= 1.2x ATR"]
    end

    subgraph TrackB["Track B: Structural ORB Engine (XAUUSD, Zero LLM Latency)"]
        Bars --> NY15["09:30-09:45 NY 15m-ORB\nRange <= 3.5x ATR + H1 EMA20"]
    end

    subgraph PortfolioGate["Portfolio Risk Gate v3 & Execution Chassis"]
        PB --> Risk["PortfolioHardRiskEngine\nInstrumentSpec + Capital Ladder"]
        NY15 --> Risk
        Bars --> Risk
        Risk --> Size["5%->4%->2.5% Margin-Clamp Sizing\n12% Open Cap / 70% Margin / $35 Floor"]
        Size --> Exit["Qullamaggie Exit State Machine\n1.5x ATR SL / +1R BE / M15 EMA + Opt 0.5x Pyr"]
        Exit --> Ledger["Multi-Asset SQLiteShadowLedger\n+ Demo CLI Broker"]
        Ledger --> Dash["Bilingual PWA Dashboard & GitHub Sync"]
    end
```

### Key Architectural Upgrades over v2 (`EUR/USD`-only)

1. **Dual Orthogonal Alpha Tracks (`r ≈ 0`):**
   - **Track A (Scheduled Macro + LLM Reasoning):** Fixes the `late_ny` FOMC blackout, preserves Gemini 4's noise filtering (`-61%` noise reduction, `66%` drawdown reduction), and dispatches `NAS100`, `USDJPY`, and `EURUSD` with directional mapping (`USD` bearish -> `EURUSD` long / `USDJPY` short; `NAS100` aligned with initial 5m macro tape when `Conv >= 3`).
   - **Track B (Deterministic Intraday Structure):** Runs pure Python `09:30–09:45 NY` `15m-ORB` with `last_completed H1 EMA(20)` trend confirmation on `XAUUSD`—zero external news dependency, zero LLM API latency, unlocked by the Capital Ladder at `Equity >= $220`.
2. **Broker-Accurate `InstrumentSpec` & Margin-Clamp Sizing:** Replaces hardcoded `EUR/USD` pip (`0.0001`), lot (`1000`), and `200x` assumptions with an explicit per-symbol contract table (`digits`, `pip_size`, `lot_size`, `min_volume`, `volume_step`, `margin_rate`, `pnl_currency_mode`). When tight volatility stops require lots exceeding available free margin (common on `USDJPY`), sizing clamps smoothly down to `max_affordable_qty_within_70pct_margin` instead of silently discarding profitable signals.
3. **Model-Free Qullamaggie Exit State Machine:** Replaces `v5.1`'s fixed `14p SL / 25p TP / +11->6p trail` with dynamic `SL = max(3 * rt_cost, 1.5 * pre_ATR14)`, `Break-Even (+cost..0.1R)` armed at `+1.0R`, and `M15 EMA(10)` trend trailing (upgrading to `M15 EMA(20)` + `0.5x` `1.0×ATR` Free-Roll Pyramid only in Phase 2 when `qty >= 2 * step`).

---

## 3. Exact Module-by-Module Implementation Plan

*No source code in `src/` or `ctrader/` has been altered yet; below is the exact build specification for Milestones 1–3:*

| Module Path | Proposed Responsibility & Interfaces |
|---|---|
| `ctrader/EventLensCliBridge/EventLensCliBridge.cs` | Parameterize `Symbols` CSV (`EURUSD,NAS100,USDJPY,XAUUSD`), subscribe multi-symbol `MarketData.GetSymbol(sym)`, emit `symbol` on every quote/execution JSON frame, preserve `!Account.IsLive` hard block |
| `src/eventlens/contracts.py` | Add `InstrumentSpec` immutable contract, extend `Quote`, `Position`, `TargetPosition`, and `ShadowFill` to carry canonical instrument metadata & dynamic SL/pyramid leg metadata |
| `src/eventlens/quotes.py` | Key `QuoteStore` ring buffers and causal `M5/M15/H1` bar builders by `instrument`; add `AtrResult`, `EmaResult`, and `last_completed_h1_ema()` (`O(log N)`) |
| `src/eventlens/trading/risk.py` | Open `late_ny` for FOMC (`allowed_entry_sessions=("london", "overlap", "late_ny")` + retain `14:55 NY` cutoff), add `CapitalLadderPolicy`, cross-asset `12%` simultaneous risk cap, `$35` small-account floor option, and `70%` margin ceiling |
| `src/eventlens/trading/portfolio.py` | Implement instrument-agnostic `quantize_instrument_volume()` with `Margin-Clamp` + USD-JPY/cross FX PnL conversion + `Phase 2` `0.5x` pyramid eligibility check (`qty >= 2 * volume_step`) |
| `src/eventlens/trading/execution.py` | Refactor `SQLiteShadowLedger` to multi-symbol `(instrument, leg_id)` positions; implement `QullamaggieExitPolicy` (`+1.0R -> BE`, M15 close vs `EMA10/EMA20`, `0.5x` Free-Roll Pyramid leg, NY `16:50` flatten) |
| `src/eventlens/trading/structural_orb.py` *(new)* | Implement Track B `NY15mOrbEngine`: captures `09:30–09:45 America/New_York` `M5` box, checks `[2 * cost, 3.5 * pre_ATR14]` & `last_completed H1 EMA20`, watches `09:45–10:30 NY` breakouts |
| `src/eventlens/runtime.py` | Wire multi-symbol `QuoteStore`, Track A macro-to-asset router (`EURUSD`, `USDJPY`, `NAS100`), Track B scheduler (`XAUUSD`), and unified Risk v3 -> Execution flow |
| `src/eventlens/dashboard.py` & `docs/dashboard/` | Render per-symbol equity attribution, active Capital Ladder tier (`Phase 1 / 2 / 3`), cross-asset exposure meter (`x% / 12%`), and multi-asset trade history |

---

## 4. Phased Rollout & Demo-First Promotion Gate

1. **Milestone 1 · `EUR/USD` Live Bugfix & Exit Upgrade (`src/` + Belgium Demo VM):**
   - Enable `late_ny` for `14:00 NY` FOMC while keeping `14:55 NY` cutoff (`risk.py`).
   - Switch `EUR/USD` Demo from fixed `14p/25p/+11/6p` (`v5.1`) to dynamic `1.5×ATR` SL `[8p, 18p]` + `QM_Full10E` (or `QM_Split10E`) on explicit user sign-off.
2. **Milestone 2 · Multi-Symbol Bridge, `InstrumentSpec` & Capital Ladder Core:**
   - Upgrade `.NET 6` `EventLensCliBridge` to multi-symbol streaming, add `InstrumentSpec` + `Margin-Clamp` + `CapitalLadderPolicy`, validate on `pytest` + offline 2-year replay.
3. **Milestone 3 · Track B (`XAUUSD` `NY_15mORB`) + Multi-Asset Dashboard:**
   - Implement `structural_orb.py`, connect `NAS100` & `USDJPY` macro routing, add Capital Ladder + per-asset telemetry to the Web Dashboard, and deploy full multi-asset stack to the `$160 USD` Pepperstone Demo VM.
4. **Milestone 4 · Strict Demo-to-`$125`-Live Promotion Gate (No Shortcuts):**
   - **Never disable `!Account.IsLive`** until the `$160 USD` Pepperstone Demo completes **at least 30 closed multi-asset trades (or 6 trading weeks)** satisfying ALL four criteria:
     - `100%` of Demo fills carry verified `ClosingDealId` reconciliation (`0` ambiguous execution faults);
     - Realized average Demo slippage + commission `<= 1.5x` benchmark modeled cost (`NAS100 <= 2.25 pts`, `XAUUSD <= $0.45`, `USDJPY <= 1.35p`);
     - Empirical Demo profit factor `PF > 1.15` with Capital Ladder tiering & Margin-Clamp behaving deterministically under volatility spikes;
     - Explicit operator sign-off to fund and run the separate **`$125 USD` Live Phase 1 (`< $220`)** account under the identical risk code.
