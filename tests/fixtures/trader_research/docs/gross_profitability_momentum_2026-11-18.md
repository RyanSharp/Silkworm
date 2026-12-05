# Gross profitability as a tilt on the momentum sleeve: confirmation test (2026-11-18)

**Verdict: FAIL. No confirmation; drop profitability as a momentum tilt on this data.** None of
the four pre-registered candidates passes. None beats its own base ranking with significance,
none improves both halves, and none clears DSR 0.95. All four widen the halt margin, but that
is the only rule any of them meets. Nothing live was changed.

- Pre-registration: `docs/gross_profitability_momentum_prereg_2026-11-18.md`, commit cdafaef
  ("Pre-register gross profitability as a momentum tilt (before any data or result)"), written
  before any gross-profit data was ingested or any arm was run. It is the first commit of this
  study: the ingest, the tilt code and the results all come after it. If a later rebase changes
  the ID, `git log --reverse --format='%h %s' -- docs/gross_profitability_momentum_prereg_2026-11-18.md`
  finds it by that subject.
- Script: `scripts/gross_profitability_momentum.py` (engine runs cached in
  `data/research/gpmom/`). Numbers: `docs/gross_profitability_momentum_2026-11-18.json`.
- Data: `scripts/ingest_gross_profit.py` → `data/fundamentals/gross_profit.parquet`.
  Lookup and tilts: `trader/research/profitability.py`. Tests: `tests/test_profitability_tilt.py`.

## What was tested

The deployed `CreditGatedMomentum` (read from `scripts/paper_trade.py`: lookback 126, skip 21,
top-15, abs filter, credit gate, 1.0x) on `PointInTimeUniverse(top 50, max_gap=5.0)` over the
1,500-name pool. That is the `pit` row of `deployed_book_decision.py`. Each arm ran through
`Backtester` as a one-sleeve book at 75% of $200k, 2008-01-01 → 2026-06-01, slippage modelled,
`RiskManager.permissive`. Two bases, four candidates:

- **B_raw**: raw trailing return (deployed). **B_ra**: risk-adjusted (the pending sign-off).
- **F_\***, filter: drop PIT members whose known gross profit / assets is below the members' median
  (applied once ≥ 10 members have a value), then rank as the base does.
- **C_\***, co-rank: mean of the momentum percentile and the GP/A percentile (0.5 when unknown).

Scored on daily returns in excess of T-bills, 2010-07-01 → 2026-06-01 (4,003 days), halves split
at 2018-07-01.

## Results

| arm | Sharpe 2010-26 | H1 | H2 | CAGR | vol | MaxDD 2008-26 | margin to 40% | trades/yr |
|---|---|---|---|---|---|---|---|---|
| B_raw (deployed) | 0.591 | 0.80 | 0.52 | 11.1% | 18.2% | −38.0% | 2.0pp | 143 |
| B_ra | 0.604 | 0.89 | 0.46 | 10.2% | 15.7% | −32.2% | 7.8pp | 143 |
| F_raw | 0.477 | 0.74 | 0.32 | 7.7% | 14.7% | −31.5% | 8.5pp | 137 |
| F_ra | 0.484 | 0.78 | 0.30 | 7.4% | 13.6% | −31.6% | 8.4pp | 136 |
| C_raw | 0.622 | 0.89 | 0.49 | 10.7% | 16.0% | −33.9% | 6.1pp | 142 |
| C_ra | 0.581 | 0.89 | 0.41 | 9.2% | 14.3% | −30.7% | 9.3pp | 142 |

CAGR and vol are over the 2010-07 → 2026-06 test window. Every arm's MaxDD is the same episode,
2021-11-08 → 2022-06-17, which is after GP/A coverage exists, so the tilt does act on it.

### Against the pre-registered rules

| cand | vs | ΔSharpe | p (one-sided) | ΔH1 | ΔH2 | DSR | MaxDD vs base | R1 p<0.0125 | R2 halves | R3 DSR≥0.95 | R4 halt | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| F_raw | B_raw | −0.114 | 0.882 | −0.06 | −0.19 | 0.41 | −31.5 vs −38.0 | ✗ | ✗ | ✗ | ✓ | **fail** |
| C_raw | B_raw | +0.032 | 0.301 | +0.10 | −0.03 | 0.63 | −33.9 vs −38.0 | ✗ | ✗ | ✗ | ✓ | **fail** |
| F_ra | B_ra | −0.119 | 0.892 | −0.11 | −0.16 | 0.42 | −31.6 vs −32.2 | ✗ | ✗ | ✗ | ✓ | **fail** |
| C_ra | B_ra | −0.022 | 0.638 | −0.00 | −0.05 | 0.57 | −30.7 vs −32.2 | ✗ | ✗ | ✗ | ✓ | **fail** |

DSR: N = 70 trials; the dispersion of the 19 known trial Sharpes is 0.224 annualised, which
puts the luck benchmark at 0.538. Every candidate's Sharpe sits too close to that benchmark to
clear 0.95. Daily excess returns have skew −0.3 to −0.4 and kurtosis 8.6-9.7, which the DSR
accounts for.

Reported, not scored. Against the *other* base: F_raw −0.127 vs B_ra (p 0.90); C_raw +0.019 vs
B_ra (p 0.40); F_ra −0.107 vs B_raw (p 0.84); C_ra −0.010 vs B_raw (p 0.55). No candidate
supersedes the pending risk-adjusted decision. For reference, B_ra vs B_raw is +0.013 Sharpe
(p 0.42). The case for risk-adjusted ranking is its halt margin (7.8pp vs 2.0pp), not its
Sharpe, which matches `deployed_book_decision.py`.

## Reading it

1. **The filter hurts.** Dropping the low-GP/A half of the 50 names costs ~0.11-0.12 Sharpe and
   ~3pp/yr of CAGR on either base, in both halves. It also lowers vol (14.7% vs 18.2% on the raw
   base) and drawdown. I did not measure why. Holding fewer names (only half the members can
   qualify) and more cash is the likely reason, not a better selection.
2. **The co-rank is noise.** C_raw is +0.03 Sharpe over the deployed ranking (z 0.52). It is
   ahead in the first half and behind in the second. On the risk-adjusted base it is slightly
   negative. Its 4pp shallower 2022 drawdown is real in this sample, but it buys less margin than
   B_ra already does at the same Sharpe (6.1pp vs 7.8pp). So it is not the better route to the
   halt margin either.
3. **Why the landscape lead did not carry over.** The lead was *standalone* profitability (ROA
   top-30 of PIT-200, harness, α t 2.46 post-hoc). Inside the momentum sleeve the question is
   different: within the 50 most liquid names, *among those already ranked high on momentum*,
   does GP/A add information? Here it does not. It also cannot act on the 24-50% of members with
   no GP/A (banks, insurers, names with no 10-K gross-profit line). This test says nothing for or
   against profitability as its own sleeve. That would need an engine run of the standalone
   ROA/GP-A top-N, pre-registered, and the harness's +0.15 Sharpe optimism makes a pass there
   unlikely too.

## Checks

- **The harness reproduces the documented figure.** B_raw's MaxDD is −37.98%, the 2.0pp margin
  documented in CLAUDE.md for the `pit` row. B_ra's −32.2% / 7.8pp matches the 2026-11-18 engine
  figure.
- **The tilts are inert without data, on the real run too.** Each candidate's equity curve is
  identical to its base's through 2009, including the 2008 crash. The first divergence is
  2010-01-04 for the co-rank (2 names known at the 2009-12 rebalance) and 2010-03-01 for the
  filter, once ≥ 10 names are known. Unit tests pin this on synthetic data for both tilts, both
  bases and two holding sizes (14 tests). With the abs filter mutated away, 4 of them fail.
- **Point-in-time.** A GP/A value is used only from the day after both its gross-profit and its
  assets filings, and only within 540 days of its fiscal period end (tested).

## Coverage and data caveats

- **GP/A known for PIT-50 members** (mean share at rebalances): 2010 36%, 2011-2017 51-59%,
  2018 45%, 2019-2026 66-76%. The 2018 dip is the tag-merge defect below.
  The tilt is weakest in the first half, where the halves rule bites. That is an honest limit
  of free EDGAR data, not a reason to re-run.
- **Ingest:** 12,136 annual rows, 938 names; 8,071 from `GrossProfit` and 4,065 from revenue
  minus cost of revenue. 1,301 of the 1,500 pool tickers resolved to a CIK. The other 199 did
  not resolve (presumably mostly delisted names; not checked one by one). They are neutral, as pre-registered.
  363 resolved names have no gross-profit line at all (banks, insurers, REITs, recent IPOs).
- **Implementation note (not a rule deviation):** www.sec.gov's ticker map refuses a User-Agent
  without a contact address, so the ingest resolves tickers through EDGAR's entity search
  (efts.sec.gov), which accepts a generic one. Set `EDGAR_USER_AGENT` to use the map instead.
- **Known ingest defect, found by the independent review, not fixed.** For each period end,
  `merge_tags` takes the first tag in priority order, not the earliest filing across tags. That is
  literally what the pre-registration says, but it departs from its intent ("as first reported").
  When firms moved to the ASC 606 revenue tag, the later 10-K's comparatives under the new tag won.
  So GOOGL's and AMZN's FY2016 and FY2017 gross profit read as filed 2019-02, not 2017/2018, and
  those names had no visible GP/A from mid-2017 to Feb 2019. Rows filed more than 400 days after
  their period end: 218 for FY2016, 277 for FY2017, against ~70-90 in a normal year. This **delays**
  data and never leaks it. Affected names sit neutral for about 1.5 years around the halves'
  boundary, which also explains the 2018 coverage dip above. It cannot plausibly flip a verdict:
  the best candidate (C_raw) would need its p to move from 0.30 to below 0.0125 *and* its DSR from
  0.63 to 0.95 on restored coverage in roughly two of sixteen years. So I did not re-ingest
  (~45 min). The code is left as it ran so these results reproduce. Before reusing
  `gross_profit.parquet`, change `merge_tags` to take the earliest-filed row across tags (and
  across GrossProfit vs revenue − COGS).
  One row is mis-dated by EDGAR (EEFT, period 2012-12-31, filed 2012-02-29). Its assets match the
  2012-12-31 instant filed in 2013, so there is no lookahead; a `filed >= end` guard would drop it.
- Engine cash earns nothing and the full T-bill rate is subtracted, so Sharpe levels are slightly
  pessimistic, equally across arms. Residual pool survivorship (pre-2021 dead names missing) biases
  every level up, also equally.

**Deviations from the pre-registration:** none in the rules or the scoring. The tag-merge defect
above follows the pre-registration's literal wording and misses its intent.

## Roadmap consequence

Drop profitability as a momentum tilt. The live question stays the risk-adjusted sign-off; this
study adds no reason to change it. If profitability is revisited, do it as a standalone sleeve in
the engine with point-in-time GP/A, and only alongside a better fundamentals source (the
landscape's Sharadar note). Free EDGAR leaves a quarter to half of the universe unscored.
