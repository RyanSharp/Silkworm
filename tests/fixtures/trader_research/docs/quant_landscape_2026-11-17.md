# The quant strategy landscape for trader: ranked map, four prototypes, roadmap (2026-11-17)

Question (operator): explore quantitative strategies properly, beyond what the repo has tried, and
come back with a ranked map and a roadmap. Nothing the live daemon reads was changed (no `.env`,
config, data store or launchd edits). The prototypes read the store and write only to `/tmp` and
`docs/`.

- Pre-registration, committed before any number: `docs/quant_landscape_2026-11-17_prereg.md` (c48915b)
- Panel builder: `scripts/quant_landscape_panel.py` (point-in-time universe, integrity screen, features; ~1 min)
- Study: `scripts/quant_landscape_study.py` (all four prototypes, tests, post-hoc diagnostics; ~2 min)
- Every monthly series and statistic: `docs/quant_landscape_2026-11-17.json`

```bash
/Users/ryansharp/workspace/trader/.venv/bin/python3 -m venv /tmp/qvenv
/tmp/qvenv/bin/pip install numpy pandas pyarrow scipy scikit-learn python-dotenv aiosqlite httpx yfinance
PYTHONPATH=. /tmp/qvenv/bin/python scripts/quant_landscape_panel.py --data /path/to/trader/data
PYTHONPATH=. /tmp/qvenv/bin/python scripts/quant_landscape_study.py --data /path/to/trader/data
```

(A scratch venv, because P3 needs scikit-learn and the project venv is the live daemon's.
LightGBM was dropped: its wheel needs Homebrew's `libomp`, which this machine lacks.)

## Bottom line

1. **No family tested here clears its pre-registered bar.** Of the eight registered variants, none
   passes all six rules. The closest are a defensive quality/value/low-vol composite (P2) and
   Blitz-Huij-Martens residual momentum on a 200-name universe (P1b). Neither shows alpha beyond
   market beta at t > 2, and neither beats simply adding SPY to the book with significance.
2. **The finding underneath is the October one, now from four more angles.** The deployed book's
   weak link is the raw-return momentum sleeve: Sharpe 0.50 ex-T-bills on the engine, against
   0.70 for SPY. Almost any diversified equity exposure added beside it lifts the book by about
   as much as SPY does: C1 in October, and P1/P2 here. A new quant family does not fix that. The
   open decisions do: the risk-adjusted ranking and how much capital momentum gets.
3. **Two leads are worth a properly pre-registered second test. Neither is worth capital:**
   (a) profitability on its own (ROA top-30): post-hoc α t 2.46, stable across halves;
   (b) residual momentum as a replacement ranking: +0.22 Sharpe over raw momentum, p 0.025,
   same sign in both halves, but the wrong sign in a 2006–08 holdout.
4. **Bugs found in existing code:** `FundamentalStore.ttm()` sums four ANNUAL net-income and
   cash-flow filings (the files hold 10-K values only). So every ROA, cash-ROA and accruals figure
   from `trader/research/fundamental_factors.py` is a ~4-year sum. That includes the 2026 IC
   study that dismissed fundamental factors. Median "ROA" reads 0.21 against a true 0.06.
   Separately, `data/research/irx_daily.json` stores the bill rate as a decimal, while Yahoo's
   ^IRX is in percent. I tripped on that in my own script and caught it against October's numbers.
5. **Data worth buying, if anything:** survivorship-free US prices with point-in-time
   fundamentals, including shares outstanding and gross profit. That is the one purchase that
   unlocks untested families (net issuance/buybacks, gross profitability, honest value) and
   removes the bias every single-stock number here carries. Sharadar personal is $69/mo full
   history (~$499/yr). Norgate Platinum is $630/yr, for delisted prices plus historical index
   constituents. Futures data is not worth buying on this evidence (P4).

## 1. The ranked map

Promise = published evidence net of known post-publication decay *and* what was measured here.
Feasibility = for trader specifically: ~$200k IBKR paper account, Yahoo daily bars (2003+),
Massive minute bars, reconstructed options (2024-05→2025-12, fake ±1% spread), EDGAR
fundamentals (10-K NI/CFO, 10-Q EPS/revenue/assets, 2009+), forward-only news/StockTwits. Effort
is to an honest prototype (S < 1 day, M 1-3 days, L > 3 days). Literature claims are from the
standard references, summarised from memory and **not re-verified this session**.

| # | family | mechanism / why it should pay | published evidence & decay | trader feasibility | data cost | effort | measured here | rank |
|---|---|---|---|---|---|---|---|---|
| 1 | **Risk-adjusted XS momentum** (rank on return/vol) | underreaction, without loading on vol | Barroso-Santa-Clara 2015; Daniel-Moskowitz 2016 | built; one config flag | none | S | gauntlet: 0.82 vs 0.69 (rf=0); ~6pp more halt margin vs raw (2026-09/10 audits) | **1, pending owner sign-off** |
| 2 | **Vol-managed multi-asset (C1)** | de-risking when vol is high stabilises Sharpe | Moreira-Muir 2017; OOS critique Cederburg et al. 2020 | built as one allocation (c1_one_sleeve_verify), shadow provided | none | done | passes Oct bars; book lift = +SPY's | **2, shadow running/proposed** |
| 3 | **Quality / profitability** | profitable firms under-priced relative to their cash flows; "junk" overpriced | Novy-Marx 2013 GP/A; Asness-Frazzini-Pedersen QMJ; holds up better than most post-publication | ROA/cash-ROA from EDGAR (fixed here); **gross profit not ingested** | $0 (EDGAR) or Sharadar | M | P2 composite SR 1.03 vs SPY 0.96, α t 1.4; ROA alone α t 2.46 (post-hoc) | **3, lead: confirm** |
| 4 | **Residual momentum (BHM)** | removes factor-beta from the momentum signal: less crash, less vol | Blitz-Huij-Martens 2011; Gutierrez-Prinsky 2007 | built here (P1) | none | done | P1b +0.22 Sharpe vs raw, p 0.025; holdout wrong sign | **4, lead: engine test vs risk-adjusted** |
| 5 | **Net share issuance / buybacks** | issuers time the market; buybacks signal undervaluation | Ikenberry-Lakonishok-Vermaelen 1995; Pontiff-Woodgate 2008; one of the more robust anomalies post-publication | needs shares outstanding history: not ingested (EDGAR `dei` has it) | $0 (EDGAR, slow) / Sharadar | M | untested | 5 |
| 6 | **Value** (E/P, B/M, CF/P) | risk or overreaction | Fama-French; weak since ~2007, a long drawdown, debated | E/P only (no book equity); survivorship-biased pool hurts value most | Sharadar for B/M | M | EY alone SR 0.79, α t 1.59 (post-hoc) | 6 |
| 7 | **Low-vol / BAB** | leverage-constrained investors overpay for beta | Frazzini-Pedersen 2014; Ang et al. 2006; BAB needs leverage + shorts | long-only low-vol is mostly a beta cut; BAB needs shorting | none | S | gauntlet 9_low_vol 0.82 (rf=0) ≈ beta; vol252 tilt α t 1.2 | 7 |
| 8 | **Time-series momentum L/S (managed futures)** | slow-moving information, hedging pressure | Moskowitz-Ooi-Pedersen 2012; weak 2009-2019 industry-wide; strong 2022 | ETF proxies L/S (P4); real version wants futures (IBKR futures permission, ~$300-1k/yr data) | futures data | M | P4: SR 0.21-0.25, ~0 corr with momentum, cuts book MaxDD to −16/−18% (T-bills: −20%) | 8, insurance not return |
| 9 | **Industry momentum** | slow diffusion within industries | Moskowitz-Grinblatt 1999 | needs industry labels (EDGAR SIC, free) | $0 | M | gauntlet sector rotation 0.77 (rf=0) | 9 |
| 10 | **Momentum crash protection** (dynamic / vol-scaled) | momentum crashes are forecastable from bear-market + high vol | Daniel-Moskowitz 2016 | built: `vol_target`, credit gate | none | S | 5_vol_targeted in gauntlet; credit gate deployed (costs Sharpe in this harness: 0.65 vs 0.77) | partly done |
| 11 | **Covered calls** (VRP) | index-option IV > RV | Israelov-Nielsen; BXM | real chains only 2024-05→2025-12; ^BXM on Yahoo would be a real-price test | $0 (^BXM) | S | BSM-off-VIX only; put-write on real prices (^PUT) no alpha since 2008 | 11 |
| 12 | **Cash-secured puts / put-write** | VRP | Ungar-Moran; CBOE PUT | real ^PUT tested | none | done | α t −0.5 since 2008 | drop |
| 13 | **Collars, put spreads** | portfolio insurance, which is negative-carry by design | none convincingly positive | as above | — | — | BSM artefacts (Sharpe 1.25→0.82 with skew) | drop |
| 14 | **VIX term-structure timing** | contango/backwardation signals stress | Simon-Campasano 2014 (VIX futures) | ETP proxies decay; needs VX futures | futures | M | contango gate on put-write: worse after 2018 | low |
| 15 | **FX / bond / commodity carry** | compensation for crash risk | Koijen-Moskowitz-Pedersen-Vrugt 2018 | needs futures curves or forward points; ETF proxies can't isolate carry | futures data + permission | L | untested | low (data) |
| 16 | **Turn-of-month** | month-end flows | Ariel 1987; Lakonishok-Smidt 1988; still present but small | built | none | done | 0.34 in gauntlet | dilutive |
| 17 | **Index rebalance (S&P add/delete)** | forced index-fund demand | Shleifer 1986; effect largely gone (Patel-Welch 2017) | needs constituent-change history (Norgate Platinum) | $630/yr | M | untested | low |
| 18 | **Option-expiry week effects** | hedging/pinning flows | Ni-Pearson-Poteshman 2005 (pinning, intraday) | SPY daily since 1993 makes it a cheap test, but the effect is mostly intraday | none | S | untested | low |
| 19 | **Pre-FOMC drift** | — | Lucca-Moench 2015; decayed | done | — | done | 0.3%/yr since | drop |
| 20 | **Overnight drift** | — | Lou-Polk-Skouras 2019 | done (Oct) | — | done | breaks even at 0.2 bp/side | drop |
| 21 | **PEAD (analyst-surprise)** | underreaction to earnings | Bernard-Thomas 1989; much weaker in large caps post-2000s | our SUE is seasonal-RW, not analyst consensus (needs IBES-like estimates, $$$) | estimates feed $$$ | L | EDGAR SUE L/S 0.16 | low |
| 22 | **Insider buying** | informed trading | Lakonishok-Lee 2001; Cohen-Malloy-Pomorski 2012 | Form 4 parser exists; sparse in large caps | $0 | M | "too sparse" (2026) | low at this universe |
| 23 | **Pairs / cointegration** | temporary mispricing | Gatev-Goetzmann-Rouwenhorst 2006; decayed (Do-Faff 2010) | needs shorting, daily monitoring | none | done | 0.1%/yr after 4,083 trades | drop |
| 24 | **PCA / residual mean reversion, ETF-vs-constituents** | liquidity provision | Avellaneda-Lee 2010; decayed sharply post-2003; HFT territory | daily L/S across 100s of names: cost and borrow kill it at retail | minute bars (have) | L | short-term reversal 0.49, regime-flipping | drop |
| 25 | **ML on price/fundamental features** | non-linear combination | Gu-Kelly-Xiu 2020, mostly from micro-caps and shorts | built here (P3) | none | done | GBM OOS IC 0.010 (t 1.2), worse than raw momentum | drop at this feature set |
| 26 | Size | — | small-cap premium mostly gone post-1980s | universe is top-200 liquid | — | — | n/a | drop |
| 27 | Text / sentiment / Lazy Prices | information | Cohen-Malloy-Nguyen 2020 | done / forward-only | — | — | null | keep collecting |

## 2. Earlier dismissals that were weak

- **Fundamental factors (2026 IC study): weak test.** It ran 2021-26 only, as single-factor ICs,
  and its ROA, cash-ROA and accruals were 4-year sums (the `ttm()` bug above). P2 retests them
  2010-2026 with the bug fixed.
- **Residual momentum (`docs/DEEP_DIVE.md`): weak test.** It ran 2021-26 on the hindsight list,
  a window with no momentum crash. Gauntlet `3_residual` is CAPM with beta estimated on the same
  6 months it ranks, not vol-scaled. P1 is the BHM construction, 2008-2026, point-in-time.
- **Low-vol: adequately tested.** Gauntlet `9_low_vol` (point-in-time, engine) found it equal to
  its beta. P2's vol tilt agrees (α t 1.2).
- **Pairs, put-write, overnight, sentiment, FOMC: adequately tested.** Re-testing those would be
  mining.

## 3. Prototype results

### Setup (all pre-registered)
Point-in-time top-50/top-200 of the 1,500-name pool by trailing 126-bar median dollar volume
(≥ $5, ≥ $25M/day), splice gate (`max_gap=5`) and **no integrity defect in the trailing 252
bars**. Monthly rebalance, equal weight, 10 bp per side on drift-adjusted turnover (stress
25 bp). ETFs: 3 bp per side (stress 10 bp), 1%/yr borrow on shorts, T-bill + 0.5% on gross long
above 100%. Sharpe in excess of T-bills. Window 2008-02 → 2026-06, split 2018-01. P2 runs from
2010-07 (TTM fundamentals). Bonferroni p < 0.05/8. DSR over 59 trials (44 gauntlet + 7 October
+ 8 here).

**Integrity screen:** 4,708 defect rows across the pool (zero_volume 2,796, frozen_with_volume
697, price_jump 459, ohlc_inconsistent 434, nonpositive 322). These names were excluded for the
following year. 41 held name-months had a defect in the holding month and were paid 0 (e.g.
KLAC's unadjusted 10:1 split on 2026-06-03, 2045 → 212). ETFs: 3 benign rows (EMB/UUP 2007-08
zero-volume days).

**Harness calibration:** the harness's raw gated momentum (PIT-50, top-15) correlates **0.956**
monthly with the engine's `mom_pit_1`, but reads **Sharpe 0.65 vs the engine's 0.50** (12.7% vs
9.0% CAGR). The harness is optimistic: monthly fills at the close, no intra-month marks. So
every stock prototype is compared with a raw-momentum comparator built **in the same harness**,
not with the engine's numbers.

### Standalone (Sharpe ex-T-bills; MaxDD monthly)

| | CAGR | vol | Sharpe | pre / post 2018 | MaxDD | β | α t | DSR | corr mom / trend | ENB | ΔSR vs comparator (p) | turnover/yr |
|---|---:|---:|---:|---|---:|---:|---:|---:|---|---:|---|---:|
| comparator raw mom, PIT-50 top-15 | 18.1% | 23.6% | 0.77 | 0.42 / 1.06 | −48.8% | 1.08 | 1.60 | | 0.76 / 0.59 | 1.66 | | 7.3x |
| comparator raw mom, PIT-200 top-30 | 14.5% | 24.8% | 0.62 | 0.38 / 0.83 | −57.8% | 1.17 | 0.62 | | 0.70 / 0.64 | 1.68 | | 8.9x |
| **P1a** BHM resid, PIT-50 top-15 | 17.2% | 21.3% | 0.79 | 0.71 / 0.89 | −46.6% | 1.10 | 1.61 | 0.83 | 0.67 / 0.57 | 1.76 | +0.02 (0.43) | 7.2x |
| **P1b** BHM resid, PIT-200 top-30 | 18.1% | 20.9% | 0.84 | 0.80 / 0.90 | −49.9% | 1.12 | 1.97 | 0.86 | 0.59 / 0.64 | 1.77 | **+0.22 (0.025)** | 8.9x |
| **P2a** composite incl. momentum | 17.3% | 15.5% | 1.02 | 1.42 / 0.83 | −25.5% | 0.97 | 1.38 | 0.95 | 0.52 / 0.63 | 1.85 | +0.17 (0.18) | 2.8x |
| **P2b** composite, no momentum | 16.5% | 14.5% | 1.03 | 1.58 / 0.74 | −25.2% | 0.94 | 1.42 | 0.95 | 0.45 / 0.62 | 1.91 | (addition) | 2.3x |
| **P3a** gradient boosting | 11.0% | 20.9% | 0.54 | 0.43 / 0.66 | −59.1% | 1.19 | −0.82 | 0.43 | 0.51 / 0.63 | 1.84 | −0.08 (0.70) | 11.0x |
| **P3b** ridge, same features | 8.9% | 19.3% | 0.47 | 0.51 / 0.44 | −57.7% | 1.09 | −1.31 | 0.33 | 0.44 / 0.61 | 1.91 | −0.15 (0.82) | 8.9x |
| **P4a** TSMOM 12m L/S, 20 ETFs | 3.3% | 13.9% | 0.21 | 0.31 / 0.08 | −28.6% | −0.13 | 1.29 | 0.05 | 0.11 / 0.29 | 2.39 | (addition) | 9.9x |
| **P4b** TSMOM 1/3/12m L/S | 3.9% | 13.0% | 0.25 | 0.46 / 0.04 | −27.0% | −0.19 | 1.78 | 0.08 | 0.02 / 0.27 | 2.43 | (addition) | 21.2x |
| SPY TR (main / P2 window) | 11.6% / 15.2% | | 0.70 / 0.96 | | −46% / −25% | | | | | | | |

SPY levered to the same vol: P1b would earn 14.6% CAGR at −57% MaxDD (P1b: 18.1% / −49.9%).
P2a would earn 16.1% at −26.6% (P2a: 17.3% / −25.5%), i.e. P2 is close to SPY in its own window.
P4b would earn 10.0% at −39.7% (P4b: 3.9% / −27%).

Stress costs (25 bp): P1b Sharpe 0.77, still +0.21 over the comparator at stress (p 0.032). P2a
0.98. P3a 0.44.

### As a 25% sleeve beside the deployed two (engine sleeve series, pro-rata cut)

| book | Sharpe | Δ vs deployed (p) | Δ vs +25% SPY control (p) | MaxDD |
|---|---:|---|---|---:|
| deployed 75/25 (2008-02→2026-06) | 0.54 | | | −27.0% |
| + 25% SPY (control) | 0.65 | | | −25.3% |
| + 25% T-bills (control) | 0.54 | | | −20.3% |
| + P1b | 0.70 | +0.160 (0.009) | +0.054 (0.10) | −24.5% |
| + P4a | 0.56 | +0.015 (0.42) | −0.091 (0.81) | **−16.0%** |
| + P4b | 0.58 | +0.042 (0.27) | −0.064 (0.73) | **−18.0%** |
| deployed, P2 window (2010-07→) | 0.62 | | | |
| + P2a | 0.80 | +0.177 (0.002) | +0.025 (0.22) | −25.2% |
| + P2b | 0.80 | +0.183 (0.002) | +0.031 (0.13) | −25.2% |

PBO across the eight registered variants: **0.19** (252 CSCV splits, common months 2010-07 →
2026-06). The ranking is not overfit, but the best of the eight is not good enough either.

### Verdicts against the pre-registered rules

| | rule failures |
|---|---|
| P1a | not better than raw momentum (+0.02), halves disagree, DSR 0.83, α t 1.61 |
| P1b | p 0.025 > 0.00625, DSR 0.86, α t 1.97. Passes halves, stress, PBO |
| P2a | p 0.18 vs comparator, α t 1.38. Passes halves, DSR 0.950 (marginal), stress, PBO |
| P2b | does not beat +SPY (p 0.13), α t 1.42. Passes p vs deployed (0.002), halves, DSR 0.954, corr 0.45 |
| P3a, P3b | worse than raw momentum on every rule |
| P4a, P4b | Sharpe 0.21-0.25, DSR < 0.1, no book lift, does not beat +SPY |

### Post-hoc diagnostics (not registered, not scored; leads only)

- **Survivorship control:** equal-weight all 200 PIT names has Sharpe 0.62, α t −0.81. The pool
  does not manufacture alpha by itself, but its level is still an upper bound (pool discovered
  2021-26).
- **P2's components alone (top-30 of PIT-200, 2010-07→):** ROA 0.91 Sharpe (α t **2.46**,
  halves 1.00/0.90). Cash-ROA 0.86 (α t 2.09). Accruals 0.77. EY 0.79. Low asset growth 0.78.
  Low vol 0.72. Momentum 12-1 0.74. Profitability carries the composite. Seven tests make t 2.46
  borderline (Bonferroni over 7 needs ~2.7), so it is a lead, not a finding.
- **ML out-of-sample IC:** GBM 0.010 (t 1.2, 226 months); ridge −0.004. The features carry
  almost no cross-sectional information in a liquid top-200 universe at a 1-month horizon,
  boosted or not.
- **P4 vs plain de-risking:** +25% T-bills gives Sharpe 0.54, MaxDD −20.3%. +25% IEF gives 0.56,
  −23.8%. +25% P4b gives 0.58, −18.0%. TSMOM buys ~2-4pp of drawdown beyond cash at no Sharpe
  cost. It returned ~0 after 2018.
- **Pre-2008 holdout (2006-08 → 2008-01, 18 months, short):** P1b Sharpe 0.24 vs its comparator
  0.89; P1a 0.35 vs 0.09. Mixed. It undercuts P1b's in-sample edge.

### Measured vs assumed

**Measured:** everything in the tables, on stored and Yahoo daily bars, with integrity screening.
**Assumed:**
- Costs as stated; no market impact beyond them (fine at $150k sleeves in top-200 names).
- ETF short borrow 1%/yr. Currency/commodity ETFs can carry higher borrow; this was not checked
  against IBKR's live rates.
- Monthly MaxDD understates daily (momentum −33% monthly vs −38% daily).
- Harness optimism of ~+0.15 Sharpe applies to candidates and comparators alike.
- The pool's residual survivorship (pre-2021 dead names missing) biases all single-stock
  levels up.
- Fundamental units: rows with |ratio| ≥ 2 or asset growth outside (−90%, +500%) are treated
  as filing-unit glitches and dropped.

**Independent code review (every point re-run; full re-run reproduced the JSON to 1e-17).** No
verdict changes. Caveats it raised:
- **June 2026 is one day in the engine sleeve series** (their cache ends 2026-06-01), but a full
  month for the prototypes. Ending at 2026-05 instead moves P2b's p vs +SPY from 0.126 to 0.092,
  P2b vs deployed from 0.0019 to 0.0013, and P1b vs deployed from 0.009 to 0.012. No pass/fail
  flips. October's study had the same one-day month.
- **BHM divisor.** The residual sum is divided by the residual sd over the whole 36-month
  regression. The paper scales by the sd over the 12-1 months. The pre-registration says only
  "residual vol"; this is a spec choice, not measured both ways.
- **P2's DSR passes are marginal** (0.9503 / 0.9537) and sit in a window where SPY itself
  scores 0.96. Measured with October's mis-counted 58-prior trial set (a bug fixed before this
  write-up), they read 0.89-0.90. Do not quote them as robust.
- A filing dated on the rebalance day is visible that day (1,022 rows). Lagging those by one
  day moves P2's Sharpe by < 0.005.

**Deviations from the pre-registration:** (1) ROA, cash-ROA and accruals use the latest annual
10-K value, not `FundamentalStore.ttm()`, because `ttm()` sums four annual filings. Without this
fix P2 would be measuring a 4-year sum. (2) EPS TTM is three 10-Q quarters scaled to four,
because fiscal Q4 is missing from the eps file. (3) "Comparator = the deployed rule" was read
as raw 6-1 with the deployed `abs_filter`, ungated: the credit gate is a book-level overlay that
applies equally to any ranking. The gated version is reported as `CAL50_raw_gated`.

## 4. Roadmap

**Shadow-trade next.** Nothing new from this study. Keep or install the C1 one-allocation shadow
(`com.traderjoe.shadowvm`), already on the board. The one live decision these numbers inform is
still the **risk-adjusted ranking sign-off**. P1/P2 are further evidence that the raw-return
sleeve, not the lack of a new family, is what holds the book below SPY.

**Next research (pre-register each before running):**

> **Update 2026-11-26: items 1-3 have since been done.**
> 1. `ttm()` fixed (tsk_59a63dcdc4, d42e0b9; `yoy_growth()` too, db72867). Re-run of the IC
>    study: earnings-yield +0.027 (t +1.6), ROA +0.020 (t +1.1), still none clears |t|>2 (see
>    TRADING_PLAN.md Phase 5).
> 2. Gross profitability as a momentum tilt, pre-registered, **fails**: filter and co-rank add
>    nothing over either ranking (`docs/gross_profitability_momentum_2026-11-18.md`).
> 3. BHM residual momentum through the engine (tsk_a616864b2b, branch
>    `silkworm/tsk_a616864b2b`, not yet on main): Sharpe 0.60 vs risk-adjusted 0.56
>    (+0.04, p 0.34), halt margin 12.9pp vs 7.8pp; backtest-only, as the live runner keeps
>    too few bars and lacks IWD/IWF.
1. Fix `FundamentalStore.ttm()` (annual concepts) and re-run `fundamental_factors_test.py`, so
   the dismissal of fundamental factors stands on correct inputs.
2. A confirmation test of **profitability as a tilt on the momentum selection**: e.g. momentum
   names filtered or ranked with ROA. Pre-register it with ROA only, not the seven post-hoc
   components. Ideally use gross profit from EDGAR (`GrossProfit`, or `Revenues −
   CostOfRevenue`), which is Novy-Marx's measure and is not yet ingested.
3. An **engine run of BHM residual momentum** vs the risk-adjusted ranking (the pending
   decision's alternative) on the same PIT-50 universe. Add `rank_by="residual_bhm"`. Decide on
   halt margin and Sharpe, not on the harness.

**Data to buy (owner's call; optional).** Sharadar full-history personal ($69/mo, $499/yr) is
the best value for this research: survivorship-free prices including delisted names, point-in-
time fundamentals with gross profit and shares (net issuance, buybacks, B/M). It would turn
every single-stock "upper bound" here into an honest number. Norgate Platinum ($630/yr) instead
if index-membership history matters more than fundamentals. Do **not** buy futures data on this
evidence: TSMOM on 20 ETFs earned ~0 after 2018. Revisit only if crisis insurance becomes an
explicit goal.

**Drop:** ML return prediction on these features (IC ≈ 0); TSMOM L/S as a return source;
put-write/CSP; overnight; pairs/PCA stat-arb (retail costs and shorting); pre-FOMC; collars and
put spreads; index-rebalance and option-expiry effects (decayed or intraday). Keep the sentiment
collectors running at no cost.

Sources for data prices (checked 2026-11-17): [Sharadar subscribe](https://sharadar.com/subscribe),
[QuantRocket Sharadar pricing](https://www.quantrocket.com/pricing/data/sharadar/),
[Norgate stock packages](https://norgatedata.com/stockmarketpackages.php).
