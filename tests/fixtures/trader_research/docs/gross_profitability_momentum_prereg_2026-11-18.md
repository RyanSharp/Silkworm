# Pre-registration: gross profitability as a tilt on the momentum sleeve (2026-11-18)

Written and committed **before** any gross-profit data was ingested and before any backtest
was run. The results doc (`docs/gross_profitability_momentum_2026-11-18.md`) must score the
candidates against exactly these rules. Any deviation is listed there as a deviation.

## Why this test

`docs/quant_landscape_2026-11-17.md` (branch `silkworm/tsk_4649467490`, not on main) found one
lead worth a confirmation test: profitability alone (ROA top-30 of PIT-200) had a post-hoc
alpha t of 2.46, the same in both halves. It was one of seven post-hoc components, so t 2.46 is
below a Bonferroni bar of ~2.7. It was also measured in the harness, which reads ~0.15 Sharpe
optimistic against the engine. Its roadmap item 2 asks for this test: profitability as a tilt on
the momentum selection, pre-registered, using gross profit (Novy-Marx 2013, GP/A) rather than
the seven post-hoc components.

This test asks one question: **does tilting the deployed momentum sleeve's top-15 selection
toward high gross profitability/assets improve it, through the Backtester engine, on the
point-in-time 50-name universe?** It changes nothing live.

## Data (fixed before ingest)

- **Gross profit, annual (10-K-length periods, 350-380 days), as first reported.** Use XBRL
  `GrossProfit` where reported for that fiscal period end. Otherwise use annual revenue
  (`RevenueFromContractWithCustomerExcludingAssessedTax`, `Revenues`, `SalesRevenueNet`,
  `RevenueFromContractWithCustomerIncludingAssessedTax`; the first tag in that order that reports
  the period end) minus annual cost of revenue (`CostOfRevenue`, `CostOfGoodsAndServicesSold`,
  `CostOfGoodsSold`, `CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization`; same
  rule). Every tag is merged per period end across tags, because firms switched revenue tags
  around 2018.
- **Assets:** total assets (`Assets`, instant) at the same fiscal period end (exact date, else the
  latest instant within 10 days before it), from the existing `data/fundamentals/assets.parquet`.
- **GP/A** = gross profit / assets. A value is **known on date D** only if both its gross-profit
  row and its assets row were filed **strictly before D** (so a filing dated on the rebalance day is
  not used that day), and its fiscal period ended no more than 540 days before D (stale values are
  treated as missing). Assets ≤ 0 or |GP/A| ≥ 2 are filing-unit glitches and treated as missing.
- **Missing is neutral, not excluded.** Banks and other firms with no gross-profit line keep their
  momentum standing (see the candidate rules). So before XBRL coverage exists (2008-2009) every
  candidate selects exactly what its base ranking selects. The 2008 crash is therefore run
  identically in candidate and base, which keeps the halt-margin comparison fair.
- Pool: the first 1,500 tickers of `data/research/survivorship_universe.json`, the same pool as
  `scripts/deployed_book_decision.py`. EDGAR's ticker map is current-only, so delisted names are
  missing gross profit (neutral, as above).

## Arms (all through `Backtester`, one sleeve each)

Every arm is the deployed `CreditGatedMomentum` read from `scripts/paper_trade.py` (lookback 126,
skip 21, top-15, abs filter on, credit gate on, regime off, leverage 1.0x, equal weight). Universe
is `PointInTimeUniverse(window=126, top_n=50, max_gap=5.0)` over the 1,500-name pool: the `pit`
row of `deployed_book_decision.py`. Slippage modelled, `RiskManager.permissive()` (the halt is
measured, not fired). Capital $200,000. Window 2008-01-01 → 2026-06-01 (the fixed end used by the
documented halt-margin figures).

Bases (comparators):

- **B_raw**: `rank_by="return"` (deployed).
- **B_ra**: `rank_by="risk_adjusted"` (the pending sign-off).

Candidates. Exactly four, two tilts on each base:

- **F_raw / F_ra (filter):** at each monthly rebalance, take the PIT-50 members; among members
  with a known GP/A, compute the median. If at least 10 members have a known GP/A, drop every
  member whose known GP/A is below that median (members with no GP/A are kept). Then rank by the
  base's momentum score, apply the abs filter, hold the top 15 (fewer if fewer qualify; the
  rest stays in cash, as the deployed sleeve already does).
- **C_raw / C_ra (co-rank):** score every member as the base does and apply the abs filter.
  Within that set, compute the percentile rank (0 = worst, 1 = best, average ranks for ties) of
  the momentum score, and the percentile rank of GP/A among names with a known GP/A. A name with
  no known GP/A gets 0.5. Composite = mean of the two. Hold the top 15 by composite, with the
  momentum score as the tie-breaker.

Each candidate is implemented as a subclass in the study script, not by editing
`CrossSectionalMomentum`. A unit test checks that, with no GP/A data, each candidate selects
exactly what its base selects.

## Statistics

- Daily sleeve returns from the engine's equity curve, minus the daily T-bill rate
  (`data/research/irx_daily.json`, stored as a decimal, divided by 252). The engine pays nothing
  on idle cash and we subtract the full bill rate, so Sharpe levels are slightly pessimistic, the
  same way for every arm.
- **Test window: 2010-07-01 → 2026-06-01** (the first full year of XBRL 10-K gross profit).
  **Halves:** 2010-07-01 → 2018-06-30 and 2018-07-01 → 2026-06-01.
- **Paired Sharpe test:** `trader.research.portfolio_construction.sharpe_difference_test`
  (Jobson-Korkie with Memmel's correction), one-sided, candidate vs its own base, on the same days.
- **DSR:** `trader.research.overfitting.deflated_sharpe_ratio` on the candidate's daily excess
  Sharpe over the test window, with skew and kurtosis from the same returns. Trial count
  **N = 70**: the landscape study's 51 prior trials, its 8 registered variants, its 7 post-hoc
  P2 components, and these 4 candidates. The cross-trial Sharpe dispersion is the population
  standard deviation of the 19 annualised Sharpes available: the landscape's 8 registered and 7
  component Sharpes (its JSON) and these 4 candidates. Divide by √252 for per-day units.
- **Halt margin:** the candidate sleeve's own MaxDD on the full 2008-01-01 → 2026-06-01 window
  (the 40% halt is per sleeve).

## Pass rules (a candidate passes only if all four hold)

1. **R1 significance:** paired one-sided p < **0.0125** (0.05 / 4 candidates) vs its own base,
   over the test window.
2. **R2 stability:** Sharpe difference vs its base is > 0 in **both** halves.
3. **R3 DSR:** DSR ≥ **0.95**.
4. **R4 halt margin:** sleeve MaxDD 2008-2026 shallower than −40% (margin > 0), **and** no more
   than 1.0pp deeper than its base's MaxDD.

Reported, not scored: each candidate against the *other* base (so a raw-based candidate against
B_ra), CAGR, vol, turnover (trades/year), the mean GP/A coverage of PIT-50 members per year, and
the halves' Sharpes.

**Verdict wording, fixed now:** if no candidate passes, the result is "no confirmation; drop
profitability as a momentum tilt on this data". If a candidate passes, the result is "confirmed
as a research finding; shadow-trade before any live change". A pass does not authorise a live
change. Neither does it supersede the pending risk-adjusted sign-off unless a `_ra` candidate
passes, or a `_raw` candidate also beats B_ra with paired p < 0.05.
