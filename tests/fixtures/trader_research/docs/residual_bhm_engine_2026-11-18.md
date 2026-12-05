# BHM residual momentum through the engine, vs the pending risk-adjusted ranking (2026-11-18)

> **Landed 2026-11-27 as a record only.** This write-up, its JSON and `scripts/residual_bhm_engine.py`
> were brought onto main from `silkworm/tsk_a616864b2b` (commit 1dcc269). The code the run needed —
> `rank_by="residual_bhm"` / `bhm_sd` in `trader/research/cross_sectional.py`, the Backtester's
> opt-in `history_bars` in `trader/backtest/engine.py`, and `tests/test_residual_bhm.py` — was **not**
> landed, because `cross_sectional.py` is the class the live momentum sleeve runs. On main the script
> therefore cannot re-run its BHM arms: both pass `bhm_sd`, which CrossSectionalMomentum does not
> take, so they fail with `TypeError` (unexpected keyword argument `bhm_sd`) before `rank_by` is checked;
> re-running needs those changes from 1dcc269, ideally as a research-only subclass. The figures below
> are as measured on that branch.

**Question.** The pending owner decision is whether to switch the deployed momentum sleeve's
ranking from raw 6-1 return to `rank_by="risk_adjusted"`. The quant-landscape study
(`docs/quant_landscape_2026-11-17.md`, on the unmerged branch `silkworm/tsk_4649467490`, roadmap
item 3) asked whether Blitz-Huij-Martens residual momentum is the better alternative. In its
monthly harness, P1b (PIT-200, top-30) beat raw momentum by +0.22 Sharpe at p 0.025. On the
deployed size, P1a (PIT-50, top-15), it was only +0.02, and the pre-2008 holdout was mixed. This
run puts the ranking through the engine on the deployed configuration and judges it on Sharpe and
halt margin. Nothing live changes.

**Answer.**
- **On Sharpe, BHM does not beat risk_adjusted.** The sleeve reads 0.60 against 0.56, a gap of
  +0.04 (p 0.34). The book reads 0.63 against 0.59 (p 0.32). The gap is +0.07 before 2018 and
  0.00 after. With the paper's sd window it shrinks to +0.01.
- **On the halt margin, BHM is clearly better: 12.9pp against 7.8pp** (raw, which is deployed:
  2.0pp). It is also the shallower of the two in 5 of the 7 drawdown episodes.
- **BHM does at least as well as risk_adjusted in every window**, including the 2006-08..2008-01
  holdout. There risk_adjusted was the worst arm (0.33) and BHM the best (0.54).
- **None of the three rankings beats raw momentum after 2018.**
- **BHM cannot run live yet** (see Caveats).

## What was run

`scripts/residual_bhm_engine.py`. The JSON is in `docs/residual_bhm_engine_2026-11-18.json`; the
raw per-run curves are in `/tmp/bhm_engine_cache`, which is not committed.

- **Book.** The deployed book with only `rank_by` changed. The momentum sleeve is
  CreditGatedMomentum read from `ALLOCATIONS`: 75% weight, 1.0x, 126-day lookback, 21-day skip,
  top-15, credit gate on. Membership is point-in-time top-50 of the 1,500-name pool, splice gate
  on (`max_gap=5`). This is the `pit` row of `deployed_book_decision.py`. Trend is CrossAssetTrend
  at 25%, identical in every arm.
- **Engine settings.** Slippage is modelled. `RiskManager.permissive` is on: the 40% halt is
  measured per sleeve on the engine's own curve, not fired.
- **Sharpe convention.** Mean over sd of daily returns in excess of ^IRX, ×√252, on a curve
  credited T-bill interest on its cash (the convention of `third_sleeve_engine_verify.py`). The
  book is the two sleeves summed, with weights drifting as they do live.
- **Paired tests.** Jobson-Korkie/Memmel and a 21-day block bootstrap, both one-sided.
- **BHM, `rank_by="residual_bhm"`.**
  - Regress the last 36 monthly returns (months t-36..t-1, where t is the rebalance month) on an
    intercept plus SPY, IWM−SPY and IWD−IWF.
  - Sum the residuals of months t-12..t-2. The latest completed month is skipped.
  - Divide by the residual sd. Both sd windows were run:
    - **`bhm_reg`:** sd of all residuals in the 36-month fit (ddof 4). This is the harness
      prototype's choice and the headline row.
    - **`bhm_form`:** sd of the 11 formation-month residuals (ddof 1). This is the paper's.
  - A name needs at least 24 fitted months, and at least 10 of the 11 formation months.
- **Abs filter.** It still screens on the raw 6-1 return, so all four arms draw from the same
  eligible names and only the sort differs.
- **IWD/IWF data.** IWD and IWF are not in the shared store. They were fetched from Yahoo into a
  scratch store (`/tmp/bhm_factor_store`) and overlaid for this run only. The shared store was
  not written.
- **Calibration.** The raw arm reproduces the documented `pit` row exactly: momentum sleeve
  −38.0%, margin 2.0pp.

## Results — 2008-01-01 → 2026-06-01, split at 2018-01-01

| ranking | sleeve Sharpe | pre-2018 | post-2018 | CAGR | vol | sleeve MaxDD | **margin to 40%** | book Sharpe | book MaxDD | trades/yr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| raw (deployed) | 0.53 | 0.52 | 0.57 | 9.8% | 18.0% | −38.0% | **2.0pp** | 0.56 | −31.6% | 143 |
| risk_adjusted (pending) | 0.56 | 0.66 | 0.52 | 9.3% | 15.6% | −32.2% | **7.8pp** | 0.59 | −26.9% | 143 |
| **BHM, 36m sd** | **0.60** | 0.73 | 0.52 | 9.3% | 14.3% | −27.1% | **12.9pp** | **0.63** | −22.0% | 144 |
| BHM, formation sd | 0.57 | 0.72 | 0.48 | 8.9% | 14.2% | −27.1% | **12.9pp** | 0.61 | −22.1% | 144 |
| trend (all rows) | 0.64 | | | 5.8% | | −10.7% | 29.3pp | | | |

**Paired Sharpe differences** (annualised; one-sided p, Jobson-Korkie / bootstrap):

| | full, sleeve | full, book | pre-2018, sleeve | post-2018, sleeve |
|---|---|---|---|---|
| BHM (36m) − risk_adj | +0.04 (0.34 / 0.34) | +0.04 (0.32 / 0.32) | +0.07 (0.28 / 0.24) | −0.00 (0.50 / 0.48) |
| BHM (form) − risk_adj | +0.01 (0.46 / 0.45) | +0.01 (0.43 / 0.42) | +0.06 (0.30 / 0.26) | −0.04 (0.63 / 0.63) |
| BHM (36m) − raw | +0.07 (0.23 / 0.24) | +0.07 (0.21 / 0.22) | +0.21 (0.033 / 0.017) | −0.05 (0.65 / 0.63) |
| BHM (form) − raw | +0.04 (0.33 / 0.34) | +0.05 (0.30 / 0.31) | +0.20 (0.040 / 0.023) | −0.09 (0.74 / 0.73) |
| risk_adj − raw | +0.03 (0.29 / 0.31) | +0.03 (0.28 / 0.30) | +0.14 (0.026 / 0.038) | −0.05 (0.72 / 0.74) |

Five comparisons across three windows gives 15 sleeve-level tests here. None survives correction.
The pre-2018 p-values of 0.02-0.04 are each a single test.

**Drawdown by episode** (momentum sleeve, engine curve):

| episode | raw | risk_adj | BHM 36m | BHM form |
|---|---:|---:|---:|---:|
| 2008-01..2009-06 | −19.6% | −18.3% | **−13.9%** | −13.9% |
| 2010-04..2010-12 | −15.7% | **−12.2%** | −14.1% | −14.0% |
| 2011-05..2012-06 | −14.9% | **−9.5%** | −10.1% | −10.2% |
| 2015-06..2016-06 | −5.0% | −4.7% | **−4.0%** | −4.0% |
| 2018-09..2019-03 | −24.6% | −20.6% | **−18.9%** | −19.6% |
| 2020-02..2020-06 | 0.0% | 0.0% | 0.0% | 0.0% (credit gate in cash) |
| 2021-11..2022-12 | −38.0% | −32.2% | **−27.1%** | −27.1% |
| 2023-01..2026-06 | −21.9% | −20.3% | **−20.0%** | −20.0% |

For all four arms the binding drawdown is the 2021-11 → 2022-06 episode. Average invested
fraction is 0.54-0.55 in every arm, because the credit gate sets exposure. **BHM's shallower
drawdowns therefore come from which names it holds, not from holding more cash.**

## Holdout — 2006-08-01 → 2008-01-31 (18 months)

| ranking | sleeve Sharpe | CAGR | sleeve MaxDD | book Sharpe |
|---|---:|---:|---:|---:|
| raw | 0.49 | 12.0% | −15.0% | 0.54 |
| risk_adjusted | **0.33** | 8.7% | −12.9% | 0.40 |
| BHM 36m | **0.54** | 12.0% | −12.0% | 0.58 |
| BHM form | 0.53 | 11.9% | −12.0% | 0.58 |

- BHM minus risk_adjusted: +0.20 (p 0.23 / 0.29). BHM minus raw: +0.04 (p 0.45).
- Risk_adjusted minus raw: −0.16 (p 0.86). This is the only window where risk_adjusted trails
  raw.
- This holdout is short and the pool's pre-2008 coverage is thin. It is weak evidence either way.
  At least it does not repeat the harness's wrong-sign reading for BHM: the engine's P1a-like arm
  beats raw here.
- January 2008 is also inside the main window, as it was in the harness.

## Verdict on the pending decision

1. **Does BHM beat risk_adjusted? On Sharpe, no.** The gaps are +0.04 (36-month sd) and +0.01
   (formation sd), at p ≥ 0.32. The difference is all before 2018; after 2018 it is zero or
   negative. The harness P1a figure of +0.02 over raw on PIT-50 was the right warning: P1b's
   +0.22 does not carry over to the deployed size. In this run BHM leads raw by +0.07 over the
   full window, a lead earned entirely before 2018.
2. **On halt margin, BHM is clearly better: 12.9pp against 7.8pp against 2.0pp.** Both
   sd-window variants agree, and BHM is shallower than risk_adjusted in 5 of 7 drawdown episodes.
   This is the one place BHM clearly outperforms. As with every margin figure, it is measured
   against an all-time-peak breaker that is not the one deployed (CLAUDE.md, "The halt FLAG
   survives a restart; the PEAK it is measured from does not").
3. **Neither ranking beats raw after 2018.** Each gives up 0.05-0.09 Sharpe there. What either
   switch buys is drawdown, not return.
4. **The cost of switching differs.** Risk_adjusted is a one-word config change. BHM is
   backtest-only today:
   - It needs ~820 daily bars. The Backtester supplies these through the new opt-in
     `history_bars`; the live runner's cache holds 504.
   - It needs IWD/IWF, which are not in the shared store.
   - Run live as things stand, it would find no factor bars and refuse to rebalance (it is built
     to refuse rather than liquidate).

**Recommendation.** Risk_adjusted remains the cheaper decision and gets most of the way: 2.0pp →
7.8pp of margin at about the same Sharpe. If the owner wants the larger margin, BHM is the only
ranking measured here that delivers it (12.9pp). Before that becomes a switch, the runner would
need to honour `history_bars`, IWD/IWF would need adding to `update_data.py`, and the ranking
should be shadowed. Signing off risk_adjusted now does not block a later move to BHM.

## Caveats

- **These are upper bounds.** The pool is survivorship-limited (the 1,500 names were discovered
  over 2021-26). This applies to all four arms alike.
- **The selection window differs by arm.** BHM scores only names with at least 24 months of
  history, so a newly listed name can be ranked by raw or risk_adjusted but not by BHM. The
  invested fraction is the same, so this changes which names are picked, not how much is
  invested. It is part of what is being measured, and live it would apply identically.
- **Factor sources differ.** IWD/IWF prices are today's Yahoo adjusted closes, while SPY and IWM
  come from the store.
- **The margin is measured on one curve.** The breaker deployed today measures drawdown since the
  last restart, so it would fire later than any of these margins imply.
- **Code review.** An independent review found no look-ahead and no off-by-one in the month
  windows, and confirmed the arms' daily calendars align. It found three defects:
  - The script's cache was reused without checking `--end`/`--pool`.
  - The scratch factor store was never extended past its first fetch.
  - With no factor bars, the ranking would have liquidated the sleeve.

  All three are fixed. None affected this run: the cache and the factor store were fresh to
  2026-06-01. The guard against near-zero residual sd (a name that is exactly its factor
  exposure) was added after the workers had loaded the code; it cannot bind on real data, where
  monthly residual sds are ~1e-2.

    python scripts/residual_bhm_engine.py --jobs 3        # ~25 min; 10 engine runs
    python scripts/residual_bhm_engine.py --report-only --json docs/residual_bhm_engine_2026-11-18.json
