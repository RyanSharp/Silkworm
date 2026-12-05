# Pre-registration: book-level market-volatility scaling of the deployed 75/25 book (2026-11-27)

Written and committed **before** any backtest of this study was run. The results doc
(`docs/book_volscale_2026-11-27.md`) must score the candidates against exactly these rules; any
deviation is listed there as a deviation. Script: `scripts/book_volscale_study.py`. Nothing the
daemon reads changes.

## Why this test

DeMiguel, Martín-Utrera and Uppal (2024, *Journal of Finance* 79(6), "A Multifactor Perspective on
Volatility-Managed Portfolios") report that cutting factor exposure when **market** volatility is
high improves a multifactor portfolio out of sample and net of costs. Two points from the paper
(read, LBS repository copy) shape this test:

- They condition on **market volatility, not variance** ("we use market volatility instead of market
  variance as our conditioning variable because ... using volatility can help reduce the transaction
  costs"), estimated as "the sample volatility of the daily market returns in month t".
- Their Table III, Panel D shows that even the **conditional fixed-weight** portfolio (the whole
  multifactor portfolio scaled by one number, same relative weights; Moreira and Muir 2017's form)
  beats the unconditional one out of sample net of costs once optimised for costs (Sharpe 1.026 vs
  0.940). Letting the relative factor weights move adds a little more (1.062).

The deployed book is two long-only sleeves, not nine long-short factors, so the fixed-weight form is
the one that maps onto it: **one scale for the whole book, from SPY's realised volatility**. Two
differences from the paper, fixed now: exposure is **capped at 1.0** (de-risk only; the deployed
sleeves run at 1.0x and nothing here may lever them), and the scale constant is a lookahead-free
expanding median, not fitted by mean-variance optimisation in sample.

The repo's own prior evidence is mixed: per-asset de-risk-only vol management works on QQQ/SPY/GLD/
TLT (C1, `31_vm_multi_asset`), and per-sleeve vol targeting in `portfolio_construction.py` widened
the halt margin but did not beat the hand weights. This is the first test of one market-vol scale
applied to the deployed sleeves as they trade.

## The rule (fixed)

- `sigma_t` = sample stdev of SPY's last **21** daily close-to-close returns, ×√252, ending at the
  **previous** session's close (so the trade at today's close has not seen today's return).
- `sigma*_t` = median of every `sigma` value from 2003-01 through that same previous session
  (expanding; known on the day it is used).
- **Candidate scale:** `s_t = min(1, sigma*_t / sigma_t)` (inverse volatility, the paper's
  conditioning variable).
- **Reported, not scored:** `min(1, (sigma*_t / sigma_t)^2)` (inverse variance, Moreira-Muir's).
- **Trading band:** the held scale `s_held` is reset to `s_t` only when `|s_t − s_held| ≥ 0.10`; on
  that day every name is resized. Otherwise only the names the deployed sleeve itself traded that day
  are traded (to `s_held` × its new share count). The paper rebalances monthly; a daily check with
  a band is the cheaper way to act on a fast-moving signal and is fixed here so it is not tuned.

## Through the engine (fixed)

Each deployed sleeve runs unscaled through `Backtester` (slippage modelled, `RiskManager.permissive`,
capital $200,000, the sleeve's own weight of it), recording its share count in every name after
each daily mark. A **follower** allocation with the same capital then holds
`floor(s_held × inner shares × follower equity / inner equity)` and trades through the engine with
slippage, buys trimmed one share at a time from the largest to fit cash. Same information set as the
deployed sleeve, which itself trades at the close it sees.

Window **2008-01-01 → 2026-06-01** (the fixed end of the documented halt-margin figures).
Momentum: `CreditGatedMomentum` parameters read from `scripts/paper_trade.py`, point-in-time top-50
of the 1,500-name pool, splice gate `max_gap=LIVE_MAX_GAP` (the `pit` row of
`deployed_book_decision.py`). Trend: `CrossAssetTrend` as deployed. Both **rankings** are run:
`rank_by="return"` (deployed) and `"risk_adjusted"` (pending sign-off).

**Harness check H (must pass before any candidate is scored):** the follower with the scale fixed at
1.0 must reproduce its inner sleeve: Sharpe within 0.03 and MaxDD within 1.0pp, for the raw-ranking
momentum sleeve and for the trend sleeve. If H fails, no candidate is scored and the results doc
says so.

## Books, per ranking

| book | composition (account weights) |
|------|-----|
| `deployed` | 75 momentum / 25 trend (read from `ALLOCATIONS`) |
| `spy_prorata` | 56.25 / 18.75 / 25 SPY buy-and-hold — the "+25% SPY" control |
| `c1_prorata` | 56.25 / 18.75 / 25 C1 as **one** allocation (`31_vm_multi_asset_one`) |
| **`volscale`** | 75 scaled momentum / 25 scaled trend — **the candidate** |
| `volscale_var` | same, inverse-variance scale — reported only |

A book is the plain sum of its sleeves' curves (drifting, as the live account does); a monthly-
rebalanced version is reported beside it.

## Statistics (fixed)

Conventions of `scripts/third_sleeve_engine_verify.py`, imported: each sleeve's daily return credited
the day's T-bill rate (^IRX) on its previous cash; Sharpe = mean/std of daily returns in excess of
^IRX ×√252; CAGR on the credited curve; **sleeve MaxDD on the raw engine curve** (what the per-sleeve
40% halt reads). Paired test: Jobson-Korkie/Memmel (`sharpe_difference_test`) one-sided, plus a
21-day circular block bootstrap (reported). Halves: 2008-01-01 → 2016-12-31 and
2017-01-01 → 2026-06-01.

## Pass rules — scored candidates: `volscale` with each ranking (2 trials)

A candidate passes only if all four hold:

1. **R1 significance:** Sharpe above `deployed` (same ranking), paired JK one-sided
   **p < 0.025** (0.05 / 2 candidates), full window.
2. **R2 stability:** ΔSharpe vs `deployed` > 0 in **both** halves.
3. **R3 controls:** Sharpe ≥ `spy_prorata` **and** ≥ `c1_prorata` (same ranking), point estimates.
   A timing rule that does not beat simply adding SPY or the already-built C1 sleeve is not worth
   its complexity.
4. **R4 halt:** each scaled sleeve's MaxDD 2008-2026 is shallower than −40%, and the scaled momentum
   sleeve's MaxDD is no deeper than the unscaled one's.

Reported, not scored: margin to the 40% halt for every sleeve of every book under both rankings,
CAGR, vol, book MaxDD, mean scale, share of days de-risked, number of resizes, trades/year, the
variance form, the bootstrap p, the halves' p, and each candidate vs the two controls' p.

**Verdict wording, fixed now:** if neither candidate passes: "no confirmation; book-level SPY-vol
scaling does not improve the deployed book on this data". If one passes: "confirmed as a research
finding; shadow-trade before any live change". A pass authorises no live change, and does not decide
the pending risk-adjusted sign-off.
