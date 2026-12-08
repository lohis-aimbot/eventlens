<p align="center">
  <a href="../../README.md">README (EN)</a> · <a href="../../README_CN.md">README (中文)</a> &nbsp;|&nbsp;
  <a href="../blueprint-v3-multi-asset.md">Blueprint v3 (EN)</a> · <a href="../blueprint-v3-multi-asset_CN.md">蓝图 v3 (中文)</a> &nbsp;·&nbsp;
  <a href="2026-12-multi-asset-small-account-benchmark.json">Raw Metrics JSON</a>
</p>

# 2-Year Multi-Asset & Gemini 4 Blind Benchmark Report (`2025-01` → `2026-12`)

> **Verification Date:** December 7–8, 2026  
> **Scope:** `1,043,423` real Pepperstone Demo M5 bars across 7 instruments + `233` date-redacted `gemini-4-hydrogen` blind macro evaluations + discrete `$163.82` / `$125.00` compounding stress tests  
> **Structured Machine Data:** [`docs/research/2026-12-multi-asset-small-account-benchmark.json`](2026-12-multi-asset-small-account-benchmark.json)

---

## 1. Anti-Leakage & Execution Realism Protocol

All historical experiments reported here enforce strict causality and real Pepperstone broker constraints:

1. **Zero Future Leakage in Indicators:** Volatility stops use `ATR(14)` strictly at `idx0 - 1`; trend filters use `last_completed H1 EMA(20)` strictly prior to the active hour bucket; `M15 EMA(10/20)` exits trigger only on completed 15-minute bar closes.
2. **Date-Redacted LLM Evaluation:** For all `233` `EUR/USD` Fed/FOMC + US Macro events (`233/233` completed on `gemini-4-hydrogen`, `thinkingLevel="low"`, `0` API errors: `142 SKIP`, `46 SHORT`, `45 LONG`), all years, months, numeric dates, web chrome, and inline trade hints were stripped before inference. Context was strictly restricted to causal `t0 + 5m` tape features.
3. **Conservative Fill Ordering & NY Daily Close:** Single open position per symbol, stop-loss checked conservatively before take-profit on any conflicting bar, rollover gaps handled at bar open, and non-crypto intraday trades flattened at `16:50 America/New_York`.
4. **Full Round-Trip Cost & Discrete Sizing:** Real Pepperstone spreads, Razor commissions (`$6/1M USD`), slippage assumptions, discrete `minVolume` / `volumeStep` rounding, leverage (`200x` FX/Indices/Metals, `20x` BTCUSD), and `70%` equity margin limits are applied directly—never fractional fantasy lots.

---

## 2. Small-Account Contract & Friction Audit (`$163.82` Demo / `$125.00` Live)

| Instrument | Min Volume / Step | Min Margin (`$`) | M5 Round-Trip Cost | Cost / M5 ATR Ratio | `1.5×ATR` Min-Lot SL (`% of $163.82`) | Small-Account Suitability |
|---|---|---:|---:|---:|---:|---|
| **`NAS100`** | `0.1` / `0.1` | **`$13.28`** | `1.50 pts` | **`7.8%`** | `$2.90` (**`1.8%`**) | **Best granularity + lowest friction** (`Phase 1` core) |
| **`XAUUSD`** | `1 oz` / `1 oz` | `$18.85` | `$0.30/oz` | **`7.8%`** | `$5.76` (2025) / **`$11.14` (2026 NY Open Med)** | **Best high-frequency alpha**, requires `Equity >= $220` (`Phase 2`) in 2026 Gold vol regime |
| **`USDJPY`** | `0.01 lot` / `0.01` | `$5.00` | `0.90 pips` | `16.9%` | `$0.51` (`0.3%`) | **Purest USD macro trend**, needs Margin-Clamp on tight stops |
| **`EURUSD`** | `0.01 lot` / `0.01` | `$5.43` | `0.70 pips` | `21.5%` | `$0.49` (`0.3%`) | Mean-reverting low-tail macro anchor (`35–40/yr` active) |
| **`GBPJPY`** | `0.01 lot` / `0.01` | `$6.50` | `1.80 pips` | `25.2%` | `$0.69` (`0.4%`) | High friction on M5; secondary only |
| **`BTCUSD`** | `0.01` / `0.01` (`20x`) | `$23.81` | `max($30, 0.05%)` | `21.5%` | `$2.10` (`1.3%`) | **Eliminated** — all 9 strategies negative over 2 years |
| **`SpotCrude`** | `1 bbl` / `1 bbl` | `$0.58` | `$0.035/bbl` | **`30.4%`** | `$0.17` (`0.1%`) | **Eliminated** — worst M5 friction; all 9 strategies negative |
| **`XAGUSD`** | `50 oz` / `50 oz` | **`$112.74`** | — | — | — | **Disqualified** — minimum lot consumes `68.8%` of `$163.82` |

---

## 3. EUR/USD Gemini 4 Hydrogen Blind Backtest & Live Bug Audit (`n = 233`)

Comparing **Pure Mechanical** (`-35%` pullback) vs. **Date-Redacted Gemini 4 + Tape Agree** vs. **Counterfactual Gemini SKIPs** across 4 execution/exit chassis (`Fixed 14p + v5.1` live baseline vs. `1.5×ATR` + Qullamaggie exits):

| Strategy + Execution Chassis | Trades (`n`) | Win Rate | Net R | PF | t-stat | MaxDD (`R`) | MC `P(<$140)` | Fed / Macro Split |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| **Live Baseline (`v5.1`)**: Pure Mechanical + `Fixed14p+v5.1` | 88 | 56.8% | **`-1.32R`** | 0.97 | -0.15 | 8.44R | 42.0% | `-2.0R` / `+0.7R` |
| **Live Baseline (`v5.1`)**: Gemini 4 Resonant + `Fixed14p+v5.1` | 41 | 58.5% | **`-0.18R`** | 0.99 | -0.03 | 3.94R | 20.0% | `+1.9R` / `-2.0R` |
| Pure Mechanical + `ATR1.5+PropTrail` | 88 | 63.6% | `+10.31R` | 1.30 | +1.14 | 4.66R | 9.9% | `+11.6R` / `-1.3R` |
| Pure Mechanical + `ATR1.5+QM_Split10E` | 86 | 57.0% | `+8.24R` | 1.21 | +0.71 | 7.01R | 25.0% | `+5.5R` / `+2.7R` |
| Pure Mechanical + `ATR1.5+QM_Full10E` | 86 | 25.6% | `+11.39R` | 1.29 | +0.68 | **12.74R** | 37.8% | `+6.8R` / `+4.5R` |
| **Gemini 4 Resonant + `ATR1.5+PropTrail`** | 41 | **65.9%** | `+5.43R` | 1.36 | +0.89 | **3.27R** | **4.3%** | `+6.3R` / `-0.9R` |
| **Gemini 4 Resonant + `ATR1.5+QM_Split10E`** | 40 | **60.0%** | **`+6.72R`** | **1.39** | +0.80 | **3.91R** | **9.3%** | **`+4.6R` / `+2.1R`** |
| **Gemini 4 Resonant + `ATR1.5+QM_Full10E`** | 40 | 27.5% | **`+9.75R`** | **1.55** | +0.79 | **4.37R** | 17.5% | **`+5.2R` / `+4.6R`** |
| Counterfactual Gemini `SKIP`s + `ATR1.5+QM_Full10E` | 45 | 24.4% | `+2.73R` | 1.13 | +0.24 | **11.51R (L14)** | 35.5% | `+1.7R` / `+1.1R` |

### Critical Discovery: Live `risk.py` Session Gate Blocks 100% of FOMC Decisions

In production [`src/eventlens/quotes.py`](../../src/eventlens/quotes.py), `12:00–17:00 NY` is classified as `late_ny`. However, [`src/eventlens/trading/risk.py`](../../src/eventlens/trading/risk.py#L223-L227) restricts entries to `allowed_entry_sessions=("london", "overlap")` (`<= 12:00 NY`), which unintentionally rejects every `14:00 America/New_York` (`18:00/19:00 UTC`) FOMC rate decision and minutes release—even though `entry_cutoff_minutes_before_close=120` already stops entries safely at `14:55 NY`. Those 7 blocked `late_ny` FOMC trades generated **`+5.54R` / `+6.72R` (`82%`)** of `QM_Split10E` profit and **`+6.70R` / `+9.75R` (`69%`)** of `QM_Full10E` profit.

### Falsified EUR/USD Variations

- **Gemini 4 + `5m-ORB`:** Net `+0.13R..+3.17R`, negative in 2026 across all exits -> keep `-35%` Pullback Watchline.
- **Walk-Forward Logistic ML (`2025 -> 2026 OOS`):** Top 50% predictions underperformed bottom 50% on `PropTrail` (`+3.00R` vs `+5.39R`) and `QM_Full10E` (`+6.18R` vs `+12.50R`) -> overfits small sample sizes; do not deploy.
- **Anti-Martingale Streak Doubling (`1.5x / 2.0x`):** Lowered median equity and tripled deep-drawdown risk vs fixed fractional sizing -> use **in-trade Free-Roll Pyramiding** only once BE is secured.

---

## 4. 7-Asset × 9-Engine Championship & Orthogonality

Only strategies passing **both `2025 > 0` and `2026 > 0`** on raw un-tuned M5 bars qualify:

| Tier | Instrument + Engine + Exit | Trades (`n/yr`) | WR | 2yr NetR | E[R]/t | PF | t-stat | `2025 NetR (n)` | `2026 NetR (n)` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **PASS** | **`XAUUSD` + `NY_15mORB` + `QM_Full20E_Pyr`** | 319 (`165/yr`) | 21.0% | **`+73.9R`** | +0.23R | **1.40** | +1.67 | `+48.7R (171)` | `+25.2R (148)` |
| EDGE | `XAUUSD` + `NY_15mORB` + `QM_Full10E` | 319 (`165/yr`) | **54.2%** | `+41.1R` | +0.13R | 1.27 | +1.36 | `+32.1R (171)` | `+9.1R (148)` |
| EDGE | `USDJPY` + `Macro_PB35` + `QM_Full20E_Pyr` | 66 (`34/yr`) | 21.2% | **`+52.2R`** | **+0.79R** | **2.21** | +1.46 | `+13.5R (20)` | `+38.7R (46)` |
| EDGE | `NAS100` + `Macro_5mORB` + `QM_Full20E_Pyr` | 148 (`77/yr`) | 25.7% | `+40.8R` | +0.28R | 1.47 | +1.12 | `+31.8R (49)` | `+9.0R (99)` |
| EDGE | `NAS100` + `Macro_PB35` + `QM_Full10E` | 62 (`32/yr`) | **59.7%** | `+15.6R` | +0.25R | **1.60** | +1.01 | `+8.4R (17)` | `+7.2R (45)` |
| EDGE | `NAS100` + `Macro_Gem4` + `QM_Full20E_Pyr` | 29 (`15/yr`) | 24.1% | `+22.6R` | **+0.78R** | **2.42** | +1.03 | `+18.7R (5)` | `+3.9R (24)` |
| EDGE | `EURUSD` + `QM_EP_PB35` + `QM_Full10E` | 47 (`24/yr`) | 46.8% | `+9.3R` | +0.20R | 1.33 | +0.42 | `+4.2R (26)` | `+5.1R (21)` |
| FAIL | `NAS100` + `NY_15mORB` + `QM_Full20E_Pyr` | 75 (`39/yr`) | — | `-9.6R` | -0.13R | — | — | `-4.7R` | `-4.8R` |
| FAIL | `BTCUSD` (all 9 engines) & `SpotCrude` (all 9 engines) | 18–208 | — | `-1.6R .. -16.4R` | < 0 | `<0.93` | < 0 | negative | negative |

**Daily R Return Correlation:** `XAUUSD NY_15mORB` is virtually orthogonal (`r = -0.004` to `-0.034`) to `NAS100` macro (`-0.021`), `USDJPY` macro (`-0.034`), and `EURUSD` Gemini 4 (`0.000`).

---

## 5. Discrete `$163.82` & `$125.00` Cold-Start Compounding Results

### `$163.82` 2-Year Clamped Discrete Simulation (`5%` vs `8%` risk, `12%` open risk cap, `70%` margin cap)

| Portfolio | Risk `f` | Exec (`n/yr`) | End Equity (`2025 → Final`) | MaxDD | 1yr MC Median | 1yr `>=5x` | Bust (`<$30`) |
|---|---:|---:|---|---:|---:|---:|---:|
| `XAU_F10` Solo | 5% | 309 (`160/yr`) | `$362.1 → $454.1` | 58.9% | `$279.9` | 9.7% | 0.3% |
| `XAU_F10 + NAS_PB` | 5% | 379 (`196/yr`) | `$567.4 → $770.3` | **38.2%** | `$358.1` | 19.4% | **0.5%** |
| `XAU_F10 + NAS_PB + UJ_F10` | 5% | 443 (`230/yr`) | `$656.3 → $1,225.9` | 50.1% | `$451.2` | 30.4% | 1.4% |
| `XAU_Pyr + NAS_PB + UJ_Pyr` | **5%** | 445 (`231/yr`) | **`$1,430.1 → $3,419.6`** | 66.6% | **`$746.7`** | **47.7%** | 2.8% |
| `XAU_Pyr + NAS_PB + UJ_Pyr` (Over-risk) | 8% | 444 (`230/yr`) | `$1,435.3 → $1,927.8` | **86.5%** | `$526.0` | 42.0% | **19.5%** |

### `$125.00` Live Cold-Start Stress Test (`2026` `$3,800+` High-Vol Gold Regime & Capital Ladder `$220`)

In 2026 (`~$3,800/oz`), median `XAUUSD` `NY_15mORB` stop widened to `$11.14/oz` (`P75 = $13.67`, vs `$6.29` in 2025). Starting `$125.00` directly on Gold (`5% = $6.25`) forces `125/148` (`84%`) trades to be rejected (`End = $95.3`). Locking `XAUUSD` below **`$220`** resolves this cleanly:

| Cold-Start Configuration (`$125.00` unless noted) | `2026` Only High-Vol End (`Exec`, `MaxDD`) | Full `2yr` End (`Exec`, `MaxDD`) |
|---|---|---|
| Naive `XAU_F10` Solo (`$125`, `5%`) | `$95.3` (`23` exec / **`125` skipped**, DD `24.6%`) | `$339.3` (`297` exec / `22` skipped, DD `59.0%`) |
| `Phase 1 Only` (`NAS_PB + UJ_F10 + EU`, `0` Gold) | **`$252.2`** (`108` exec, **`0` skipped**, DD `39.2%`) | `$416.1` (`154` exec, DD `41.8%`) |
| `Ladder220` (`XAU_F10 + NAS_PB + UJ_F10 + EU`) | `$228.0` (`111` exec, `DD 41.9%`) | `$451.1` (`205` exec, `Min $114.8`, DD `44.4%`) |
| **`Ladder220` (`XAU_Pyr + NAS_PB + UJ_Pyr + EU`)** | **`$262.8`** (`110` exec, `Min $99.4`, **DD `35.2%`**) | **`$955.8`** (`245` exec, `Peak $993.6`, DD `52.3%`) |
| **`$160 Demo` Reference (`Ladder220`, `F10 + 3Macro`)** | **`$450.4`** (`157` exec, **`49` XAU**, DD `35.5%`) | `$452.3` (`225` exec, `72` XAU, DD `56.3%`) |
