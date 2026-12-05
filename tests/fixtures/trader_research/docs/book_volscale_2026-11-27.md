# Book-level market-volatility scaling of the deployed book (2026-11-27): fails

Pre-registration: `docs/book_volscale_prereg_2026-11-27.md`, committed as 384ad88 before any backtest.
Script: `scripts/book_volscale_study.py`. Numbers: `docs/book_volscale_2026-11-27.json`. Nothing
live changed.

**Verdict (wording fixed in the prereg): no confirmation; book-level SPY-vol scaling does not
improve the deployed book on this data.** Neither scored candidate passes. What scaling does buy is
drawdown. It takes the raw-ranking momentum sleeve's margin to the 40% halt from 2.0pp to 11.3pp, at
a cost of 0.9pp a year of CAGR and no gain in Sharpe. The C1 third sleeve buys more Sharpe for less
CAGR, but leaves the momentum sleeve's margin where it was.

## Setup, as registered

- Scale `s_t = min(1, sigma*/sigma_t)`. `sigma_t` is SPY's 21-day realised volatility, ending at the
  previous close. `sigma*` is the expanding median of that series since 2003. A 0.10 band on resizing.
- Both deployed sleeves are scaled through the engine by a follower allocation that holds
  `s_held` × the sleeve's own shares, slippage modelled.
- Window 2008-01-02 → 2026-06-01, 4,632 sessions. Momentum is PIT top-50 of the 1,500-name pool,
  with the splice gate on.
- Sharpe is measured in excess of T-bills on the T-bill-credited curve. Sleeve MaxDD is read off
  the raw engine curve, which is what the per-sleeve halt reads.

**Harness check H passes exactly.** With the scale fixed at 1.0, the follower reproduces its sleeve:

| sleeve | Sharpe | MaxDD | daily corr |
|---|---|---|---|
| momentum (raw) | 0.534 vs 0.534 | −38.0% vs −38.0% | 1.0000 |
| trend | 0.637 vs 0.637 | −10.7% vs −10.7% | 1.0000 |

**Calibration:** the deployed raw-ranking momentum sleeve reads −38.0%, a 2.0pp margin. That is the
documented figure (CLAUDE.md, `deployed_book_decision.py` `pit` row, re-run 2026-10-06).

## Results

Book Sharpe and MaxDD are for the whole book (the drifting sum). The margin columns are each
sleeve's own MaxDD against its 40% halt.

**Momentum `rank_by="return"` (deployed)**

| book | CAGR | vol | Sharpe | book MaxDD | H1 / H2 Sharpe | momentum sleeve (margin) | trend sleeve | third sleeve |
|---|---|---|---|---|---|---|---|---|
| deployed | 9.0% | 15.0% | 0.561 | −31.7% | 0.468 / 0.635 | −38.0% (2.0pp) | −10.7% (29.3pp) | — |
| +25% SPY | 9.7% | 13.8% | 0.643 | −28.4% | 0.509 / 0.744 | −37.9% (2.1pp) | −10.7% | SPY −51.9% (trips) |
| +25% C1 | 9.3% | 12.2% | 0.677 | −26.2% | 0.590 / 0.747 | −37.9% (2.1pp) | −10.7% | C1 −17.6% (22.4pp) |
| **volscale** | 8.1% | 12.7% | **0.569** | −24.0% | 0.501 / 0.626 | **−28.7% (11.3pp)** | −8.8% (31.2pp) | — |
| volscale_var (not scored) | 7.4% | 11.8% | 0.548 | −19.3% | 0.492 / 0.596 | −22.6% (17.4pp) | −8.0% (32.0pp) | — |

**Momentum `rank_by="risk_adjusted"` (pending sign-off)**

| book | CAGR | vol | Sharpe | book MaxDD | H1 / H2 Sharpe | momentum sleeve (margin) | trend sleeve | third sleeve |
|---|---|---|---|---|---|---|---|---|
| deployed | 8.6% | 13.2% | 0.592 | −26.9% | 0.580 / 0.614 | −32.2% (7.8pp) | −10.7% (29.3pp) | — |
| +25% SPY | 9.5% | 12.7% | 0.669 | −25.2% | 0.590 / 0.732 | −32.1% (7.9pp) | −10.7% | SPY −51.9% (trips) |
| +25% C1 | 9.0% | 11.0% | 0.713 | −22.9% | 0.687 / 0.741 | −32.1% (7.9pp) | −10.7% | C1 −17.6% (22.4pp) |
| **volscale** | 7.9% | 11.1% | **0.618** | −19.8% | 0.609 / 0.635 | **−23.6% (16.4pp)** | −8.8% (31.2pp) | — |
| volscale_var (not scored) | 7.2% | 10.3% | 0.602 | −15.3% | 0.595 / 0.614 | −19.3% (20.7pp) | −8.0% (32.0pp) | — |

**Paired Sharpe tests** (one-sided, "row beats reference"; JK is Jobson-Korkie/Memmel, boot is the 21-day block bootstrap)

| ranking | test | ΔSharpe | p JK | p boot | ΔSharpe H1 / H2 |
|---|---|---|---|---|---|
| return | volscale vs deployed | +0.008 | 0.436 | 0.430 | +0.033 / −0.008 |
| return | volscale vs +25% SPY | −0.074 | 0.773 | 0.781 | −0.008 / −0.117 |
| return | volscale vs +25% C1 | −0.108 | 0.958 | 0.963 | −0.089 / −0.121 |
| risk_adj | volscale vs deployed | +0.025 | 0.304 | 0.276 | +0.029 / +0.021 |
| risk_adj | volscale vs +25% SPY | −0.052 | 0.694 | 0.698 | +0.019 / −0.097 |
| risk_adj | volscale vs +25% C1 | −0.096 | 0.931 | 0.937 | −0.078 / −0.106 |

## Scoring

| candidate | R1 p < 0.025 | R2 both halves | R3 ≥ both controls | R4 halt | H | pass |
|---|---|---|---|---|---|---|
| volscale, raw | no (0.44) | no (H2 −0.008) | no | yes | yes | **no** |
| volscale, risk-adjusted | no (0.30) | yes | no | yes | yes | **no** |

## What the numbers say

- **Scaling cuts risk and return roughly in proportion, so Sharpe does not move.** Book vol falls
  from 15.0% to 12.7% and CAGR from 9.0% to 8.1% (raw ranking). The Sharpe gain, +0.008, is noise.
  Under risk-adjusted ranking it is +0.025 with p 0.30. For long-only equity books, the
  risk-return trade-off that DeMiguel, Martín-Utrera and Uppal find breaking down does not show up
  as a Sharpe gain here.
- **The real effect is on the halt.** The raw-ranking momentum sleeve goes from −38.0% to −28.7%,
  so its margin widens from 2.0pp to 11.3pp. That is a bigger widening than switching to
  risk-adjusted ranking gives (7.8pp), and it costs 0.9pp a year of CAGR where the ranking switch
  costs 0.4pp. The two combine: risk-adjusted ranking plus scaling reads −23.6%, a 16.4pp margin.
  The scale is lowest in the stress years: the mean held scale was 0.49 in 2008, 0.63 in 2020 and
  0.57 in 2022, against 0.90 or more in most calm years. Which drawdown episode binds for each arm
  was not measured.
- **Both controls beat it on Sharpe.** Adding 25% SPY or 25% C1, funded pro rata, raises book Sharpe
  by 0.08 and 0.12 under either ranking. Neither touches the momentum sleeve's own halt margin,
  though: it stays at 2.1pp raw and 7.9pp risk-adjusted, because the halt is per sleeve and the
  sleeve itself is unchanged. The SPY control's own sleeve draws −51.9% and would trip its halt.
  So "adds Sharpe" (C1) and "widens the binding halt margin" (scaling, or risk-adjusted ranking) are
  separate levers. This study settles neither owner decision.
- **The inverse-variance form** (reported only) de-risks harder: margins of 17.4pp raw and 20.7pp
  risk-adjusted, for lower Sharpe and CAGR than the inverse-volatility form.

## Caveats

- **The band holds the scale below 1 more often than the signal does.** `s_t` is below 1 on 52% of
  days, but the held scale is below 1 on 80%, and on 37% of days it sits between 0.90 and 1.0 (a
  `s_held` of 0.95 stays put when `s_t` returns to 1.0). That costs little exposure on average (mean
  held scale 0.814, mean `s_t` 0.824), but "de-risked 80% of days" overstates how often the rule
  acts. The independent review flagged this. It is the registered rule, so it was not changed.
- **This is the paper's fixed-weight analogue, not its method.** DMU's best portfolio lets each
  factor's weight vary with market volatility, fits `a + b/σ` by mean-variance optimisation, can
  lever up in calm months, and trades long-short factors monthly. Here the scale is capped at 1.0 and
  applies to two long-only sleeves.
- **Engine conventions:** the engine pays nothing on idle cash. The credited curve folds in T-bill
  interest, which matters here because a scaled sleeve holds cash, but MaxDD and margin are read off
  the uncredited engine curve, as the halt does. Pool coverage thins before 2015 (see survivorship
  notes in TRADING_PLAN.md), and the 2008 margin rests on the worst-covered years.
- **Two trials scored** (Bonferroni 0.025), one variant reported. No parameter was tuned. The
  0.10 band, the 21-day window and the expanding-median target were all fixed in the prereg.

## Deviations from the prereg

1. **Harness gate wiring.** After the prereg commit, an independent review found that the script
   computed check H but did not gate `PASS` on it. This was fixed in c7f18f5, before results were
   read. H passed, so no verdict changed.
2. **Missing-date default.** In the same commit, a date with no SPY scale value now holds `s_held`
   instead of defaulting to 1.0. I checked: no session in the window lacks SPY while other symbols
   have bars, so this never fires.

## Sources and resources

- DeMiguel, V., Martín-Utrera, A. and Uppal, R. (2024), "A Multifactor Perspective on
  Volatility-Managed Portfolios", *Journal of Finance* 79(6), 3859-3891, DOI 10.1111/jofi.13395.
  **Read** the open-access copy at LBS Research Online:
  https://lbsresearch.london.edu/id/eprint/3716/1/The%20Journal%20of%20Finance%20-%202024%20-%20DeMIGUEL%20-%20A%20Multifactor%20Perspective%20on%20Volatility%E2%80%90Managed%20Portfolios.pdf
  (the abstract, Section I's definition of `σ_t` as one-month realised market volatility and the
  choice of volatility over variance, and Table III Panel D, the fixed-weight vs unconditional
  comparison, Sharpe 1.026 vs 0.940).
- Moreira, A. and Muir, T. (2017), "Volatility-Managed Portfolios", *Journal of Finance*.
  **Recalled**, as cited in DMU. Not read for this study.
- Barroso, P. and Detzel, A. (2021), and Cederburg et al. (2020). **Recalled** via DMU's summary of
  them (costs and out-of-sample failure of single-factor vol management). Not read.
- Repo: `scripts/third_sleeve_engine_verify.py` (conventions, books, tests),
  `scripts/deployed_book_decision.py` (the deployed sleeves and the `pit` calibration row),
  `scripts/portfolio_lab4.py` (`31_vm_multi_asset_one`), `data/research/irx_daily.json` (^IRX).
