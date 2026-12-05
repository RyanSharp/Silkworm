# Quant landscape prototypes: pre-registration (2026-11-17)

Written and committed **before** any prototype number was computed. The results doc
(`docs/quant_landscape_2026-11-17.md`) may report anything, but it may not change the rules below;
any deviation must be listed there as a deviation.

## Why these four

The 2026-10-25 study (`docs/quant_candidates_2026-10-25.md`) re-used families already in the repo
and tested three ETF candidates. Families that have **never** been tested here, or were tested in a
form too weak to count, and that need no data trader lacks:

| id | family | earlier test, and why it does not settle the question |
|---|---|---|
| P1 | Residual momentum, Blitz-Huij-Martens form | `scripts/residual_momentum.py` ran 2021-26 on the hindsight list (no momentum crash in the window). Gauntlet `3_residual` is CAPM with beta estimated on the same 6 months it ranks, not vol-scaled. BHM: 36-month factor regression, 12-1 residual return divided by residual vol. Never run. |
| P2 | Multi-factor composite (momentum + quality + low-vol + value + low asset growth) | Fundamental factors were run only as single-factor ICs over 2021-26 (`fundamental_factors_test.py`). No composite portfolio, no 2010-2026 point-in-time run, asset growth never tested. |
| P3 | Gradient-boosted return prediction with purged, embargoed walk-forward | Never tested. |
| P4 | Time-series momentum, long/short, vol-scaled, across asset-class ETFs ("managed futures") | Trend sleeve is long-only 200-SMA; dual momentum is long-only. The MOP (2012) long/short construction, including currencies and commodities, never run. |

## Common setup

- **Universe for P1-P3:** point-in-time, from `data/research/survivorship_universe.json` (1,500
  names). At each month-end, rank by 126-bar trailing median dollar volume with price >= $5 and
  dollar volume >= $25M (`point_in_time.rank_members`), splice gate `price_series_usable(max_gap=5)`
  over the trailing 252 bars, and **no `trader/data/integrity.py` defect in the trailing 252 bars**.
  Top-50 and top-200 are both built. Residual survivorship (pool discovered 2021-26) is NOT fixed;
  all single-stock numbers are upper bounds, comparator included.
- **Integrity in the holding month:** a held name whose holding month contains an integrity defect
  earns 0 (cash) that month, for every strategy and comparator alike; the count is reported.
- **Rebalance:** month-end close to next month-end close; equal weight. Delisted: return to last
  available close.
- **Windows:** P1, P3, P4: 2008-02 .. 2026-06 (221 months, the gauntlet's). P2 needs TTM
  fundamentals: 2010-07 .. 2026-06. Split at 2018-01 for every series.
- **Sharpe** on monthly returns in excess of T-bills (`data/research/irx_daily.json`).
- **Costs:** single names 10 bp per side on monthly turnover (drift included), stress 25 bp. ETFs
  3 bp per side, stress 10 bp; ETF shorts pay 1%/yr borrow; gross long above 100% pays T-bill + 0.5%.
- **Comparator for P1-P3:** raw 6-1 momentum (126-bar lookback, 21-bar skip, the deployed rule),
  same universe, same holdings count, same costs, built in the same harness. The harness is
  calibrated against the engine's `mom_pit_1` series (deployed_sleeve_returns.json): monthly
  correlation is reported; under 0.85 means the harness is not credible and P1-P3 are reported
  as unverified.
- **Deployed book for additions:** engine series `mom_pit_1` and `trend` from
  `data/research/deployed_sleeve_returns.json`, compounded to months, 75/25.

## Registered variants (8 trials; DSR trial count = 8 + 51 prior = 59)

| id | construction |
|---|---|
| P1a | BHM residual momentum, PIT-50, top-15 (direct replacement for the deployed sleeve) |
| P1b | BHM residual momentum, PIT-200, top-30 |
| P2a | Composite z-score: mom 12-1, ROA, cash-ROA, accruals (negated), earnings yield, -vol 252d, -asset growth; PIT-200, top-30 |
| P2b | Same composite without momentum (defensive quality/value/low-vol), PIT-200, top-30: an ADDITION candidate |
| P3a | sklearn HistGradientBoosting on ~14 features, target = next-month cross-sectional rank; expanding walk-forward refit every 12 months from 2008, 1-month purge + 1-month embargo; PIT-200, top-30 |
| P3b | Same pipeline, ridge regression on the same features (is any lift non-linear?) |
| P4a | TSMOM 12-month sign, each asset scaled to 40%/sigma_63d /N, gross capped 3x, L/S, 20 ETFs |
| P4b | TSMOM blend of 1/3/12-month signs, same scaling, L/S |

Bonferroni: one-sided p < 0.05/8 = **0.00625**.

## Pass rules

**Stock-selection replacements (P1a, P1b, P2a, P3a, P3b):** worth an engine run + shadow only if ALL:
1. Sharpe beats the same-harness raw-momentum comparator, paired one-sided p < 0.00625
   (`sharpe_difference_test`).
2. The Sharpe gain has the same sign in both halves.
3. DSR >= 95% over 59 trials.
4. CAPM alpha vs SPY t > 2, net of base costs.
5. At stress costs it still beats the comparator at stress costs.
6. PBO across the 8 registered variants < 50%.

**Additions (P2b, P4a, P4b):** a 25% sleeve beside the deployed two (pro-rata cut) is worth a
shadow only if ALL:
1. Book Sharpe gain vs deployed, paired one-sided p < 0.00625.
2. Book Sharpe gain vs the **+25% SPY control** > 0 with p < 0.05 (the 2026-10-25 study found C1
   was exactly as good as adding SPY; that must be beaten, not matched).
3. Same-sign gain in both halves.
4. Standalone DSR >= 95% over 59 trials.
5. Monthly correlation with the momentum sleeve < 0.5.
6. Standalone CAPM alpha vs SPY t > 2.

Reported for every variant regardless: CAGR, vol, Sharpe, MaxDD (monthly; understates daily),
SPY levered to the same vol (CAGR, MaxDD), correlation and ENB with the two deployed sleeves, turnover.
