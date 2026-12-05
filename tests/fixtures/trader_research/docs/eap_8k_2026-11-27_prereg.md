# Earnings-announcement premium on 8-K release dates: pre-registration (2026-11-27)

Written and committed **before** any Q2a8k/Q2b8k number was computed on real returns. Runs made
before this commit: (a) the ingest (`scripts/ingest_earnings_release_dates.py`) and its coverage
counts, below; (b) a reproduction of all eight 2026-11-26 series through the extended harness
(every Sharpe and p identical to `docs/quant_landscape_2_2026-11-26.json` to 4 decimals), and a
check that the refactored predictor (`quant_landscape2_features.predicted_flag`) rebuilds the
committed `eap` flag on all 55,818 panel rows with 0 differences; (c) a `--smoke` run with forward
returns shuffled within each month, to check the new code for look-ahead: on shuffled returns
Q2a8k scored ΔSharpe −0.12 vs EW (p 0.82; it holds ~60 names at ~21x turnover, so costs alone
put it behind) and Q2b8k +0.11 vs raw momentum (p 0.23), noise as it should be; the look-ahead
realised-announcer diagnostic read +0.12%/mo, t 0.48. (d) an independent code review of the
ingest and the new arm (no look-ahead found; its fixes, listed in the results doc, were made
before this commit). The
results doc may report anything, but may not change the rules below; any deviation is listed
there as a deviation.

## Why

`docs/quant_landscape_2_2026-11-26.md` (Q2a/Q2b) tested the earnings-announcement premium (EAP;
Frazzini & Lamont 2007, Barber et al. 2013, Savor & Wilson 2016) with a free proxy: a company
"predicted to report" in month m filed a 10-Q/10-K in month m a year earlier. Q2a came out
**negative** (ΔSharpe −0.14 vs equal weight, p 0.97; predicted reporters behind EW in 9 of 12
calendar months), against 40 years of evidence. That doc argued the proxy is the suspect: filing
dates trail releases by days to weeks, so "files in August" selects late filers. Its follow-up #1
was this test: the same two rules, predicted from the earnings **release** date, which free EDGAR
has as the filing date of the 8-K that reports **Item 2.02** (Results of Operations and Financial
Condition), furnished with the earnings press release since the 2004-08-23 8-K reform.

This is two new trials of one family, not a new family. It can fail for the idea (no premium in a
liquid large-cap universe after 2008, as Heitz et al. 2020 suggest) or pass; either way it settles
whether the 2026-11-26 failure was the data.

## Data

`data/fundamentals/earnings_release_dates.parquet` (gitignored), from data.sec.gov/submissions
(the per-company JSON plus every older page ending on/after 2004-08), generic User-Agent, < 10
req/s, CIKs by EDGAR entity search as in the gross-profit ingest. One row per 8-K / 8-K/A whose
item list holds `2.02` exactly: ticker, cik, form, filed, accepted (UTC), items, accession.
Coverage (data preparation, before any result): 85,328 Item 2.02 filings (84,633 8-K, 695 8-K/A),
2004-08-24 .. 2026-11-25, for 1,199 of the 1,500 pool names. 199 tickers did not resolve to a CIK
(asked twice; mostly delisted: TWTR, ATVI, PXD, SIVB, ...; also BRK.A/B, ROKU, WBD, BK, EA, K that
the entity search misses) and 102 resolved with no Item 2.02 8-K (foreign private issuers file 6-K;
recent listings). On the PIT-200 panel rows the study scores (rebalances 2008-01 .. 2026-05),
**91.6%** have an Item 2.02 8-K on or before the rebalance date (the filing proxy's EDGAR coverage:
84.5%); 85.5% in 2008, where the proxy had 0%. Unresolved tickers are 1.8% of those rows (BRK.B
221, PSKY 131, BRK.A 120, ROKU 77, ...); they are never predicted reporters, as non-covered names
were not under the proxy. `eap8k` flags 31.1% of rows (proxy 26.3%); predicted names per month:
median 61, min 7.

**Release day.** EDGAR dates an 8-K accepted after 17:30 ET on the next business day: 4.8% of the
8-Ks have `filed` later than their acceptance day in New York, 163 across a month end. The study
dates each release by the New York date of `accepted` (`release_day`), falling back to `filed`.
`acceptanceDateTime` is UTC: in New York time releases cluster at 16:00 (36.5%) and 06:00-08:00
(40%), after the close and before the open.

**Do the dates predict releases?** (no returns used): among covered rows, 88.5% of `eap8k`
predictions release (an Item 2.02 8-K) in the holding month, against 60.8% for the filing proxy
`eap` and a 34.4% base rate for any name in any month. The date fix does what it is for.

Only `form == "8-K"` rows are used (an amendment is not a release). Some firms furnish more than
one Item 2.02 8-K a quarter (pre-announcements, Tesla's delivery figures); every one counts as a
release, since the 8-K says the firm put results-related news out that day. Known gaps, not fixed:
the entity search returns a ticker's **current** holder (reused tickers map to the new firm;
delisted names whose ticker no longer resolves have no dates), the same survivorship gap as every
EDGAR file here.

## Registered variants (2 trials)

Identical to Q2a/Q2b in `docs/quant_landscape_2_2026-11-26_prereg.md` (same panel, PIT-200,
integrity treatment, costs, windows, comparators, harness `scripts/quant_landscape2_study.py`),
except that `eap8k` replaces `eap`:

- `eap8k` = 1 if the company has an Item 2.02 8-K released (`release_day`) inside the holding
  month shifted back 365 days, dated on or before the rebalance date (`predicted_flag`, the same function that
  rebuilds `eap`). Only dates <= the month-end are read.

| id | construction | comparator |
|---|---|---|
| Q2a8k | EW all `eap8k` names in PIT-200 (fewer than 10: hold EW PIT-200) | EW PIT-200 (`CMP_EW200`) |
| Q2b8k | top-30 by raw 6-1 momentum (positive only) among `eap8k` names (fewer than 10: among all) | raw 6-1 momentum top-30 (`CMP200_raw`) |

Window 2008-02 .. 2026-06, split 2018-01, Sharpe on monthly returns in excess of T-bills, stocks
10 bp per side on drift-adjusted turnover (stress 25 bp). Unlike the filing proxy (EDGAR XBRL from
2009), 8-K dates exist from 2004-10, so these variants are live in 2008 too.

DSR trial set: the 71 of 2026-11-26 + these 2 = **73**. Bonferroni one-sided p < 0.05/2 = **0.025**.

## Pass rules (all must hold; unchanged except the two counts above)

1. Sharpe beats its comparator, paired one-sided p < 0.025 (`sharpe_difference_test`).
2. The Sharpe gain is positive in both halves (pre / post 2018-01).
3. DSR >= 0.95 over the 73 trials.
4. CAPM alpha vs SPY t > 2, net of base costs.
5. At stress costs it still beats the comparator at stress costs.
6. As a 25% sleeve beside the deployed two (engine series `mom_pit_1` / `trend`, pro-rata cut), the
   book's Sharpe beats the +25% SPY control with one-sided p < 0.05.
7. PBO across the 10 registered landscape-2 variants (the 8 of 2026-11-26 + these 2; CSCV, common
   months) < 50%.

A pass means an engine run + forward shadow, not deployment. The eight 2026-11-26 verdicts are not
re-scored (their series are recomputed only as a reproduction check).

## Registered reading of the diagnostics (post-hoc numbers, never scored)

- **Is the data fixed?** Answered above from dates alone (88.5% vs 60.8%): yes. Re-reported in
  the results JSON.
- **Is there a premium to predict?** The equal-weight return of names that DID release in the
  month (look-ahead: not tradeable) minus EW PIT-200. If that is ~0 or negative, no prediction rule
  can earn the premium in this universe, and the failure is the idea, not the data.
- Also reported: Q2a8k minus EW by calendar month (the January/April/July/October season), and a
  2005-09 .. 2008-01 holdout (8-K dates allow it; the filing proxy did not).

## Nothing live changes

No file under `trader/`, `ops/` or `scripts/paper_trade.py` is touched. The ingest writes only its
own parquet; the study writes only `docs/eap_8k_2026-11-27.json`.
