# Quant landscape 2: pre-registration (2026-11-26)

Written and committed **before** any prototype number was computed on real returns. The only runs
made before this commit were (a) data preparation (panel rebuild, feature coverage counts: seasonality
non-null 77%, predicted-reporter share 21%, EDGAR coverage 68%; ETF integrity defect counts) and
(b) a `--smoke` run of the study code with forward returns shuffled within each month and ETF
closes replaced by random walks, to check the code for look-ahead (on shuffled data the
stock signals scored ΔSharpe −0.04…+0.04 vs their comparators, Q2a −0.18 because it holds fewer names
at ~17x turnover, and the ETF arms on random walks +0.18 / +0.29 with p 0.22 / 0.11 — noise, as they
should be). This file was revised once before commit, after the literature
survey and before any real run: Q1b (Keloharju et al.) was replaced by Q5. The results doc may report
anything, but may not change the rules below; any deviation is listed there as a deviation.

## Why these four

Families NOT tested in `docs/quant_landscape_2026-11-17.md` (27 families), `docs/quant_candidates_2026-10-25.md`,
`docs/gross_profitability_momentum_2026-11-18.md`, TRADING_PLAN.md or the 44-portfolio gauntlet,
that trader's data can test honestly today (Yahoo daily bars 2002+, EDGAR filing dates 2009+):

| id | family | primary sources (verification status in the results doc) |
|---|---|---|
| Q1 | Same-calendar-month seasonality in the cross-section | Heston & Sadka 2008 (JFE); Keloharju, Linnainmaa & Nyberg 2016 (JF) |
| Q2 | Earnings-announcement premium (predicted announcers) | Frazzini & Lamont 2007 (NBER); Barber, De George, Lehavy & Trueman 2013 (JFE); Savor & Wilson 2016 (JF) |
| Q3 | Factor momentum (time the factors you hold by their own past return) | Ehsani & Linnainmaa 2022 (JF); Gupta & Kelly 2019 |
| Q4 | Value and momentum everywhere, on ETFs (country equity / sectors) | Asness, Moskowitz & Pedersen 2013 (JF) |
| Q5 | Earnings-announcement return ("earnings momentum") as a co-rank on price momentum | Chan, Jegadeesh & Lakonishok 1996 (JF); Novy-Marx 2015 (NBER); Chen & Zimmermann `AnnouncementReturn` |

The literature survey (three readers, sources in the results doc) found same-month seasonality ~0
after publication in Chen-Zimmermann's portfolios. It is kept as ONE trial (Q1) so the claim is
checked on trader's universe; the Keloharju et al. variant planned in the first draft of this file
was replaced by Q5, the one earnings family the survey found still significant after publication.

Not prototyped here, with the reason, is in the results doc's ranked map (short interest: no free
history before FINRA's recent files; ETF flows: no shares-outstanding history; dispersion: needs
real single-stock option history; regime-model rotation: Asness et al. 2017 evidence against timing).

## Common setup (identical to the 2026-11-17 harness unless stated)

- **Stock universe (Q1-Q3):** the panel from `scripts/quant_landscape_panel.py`: point-in-time top-200
  of the 1,500-name pool by trailing 126-bar median dollar volume (price >= $5, $vol >= $25M), splice
  gate `max_gap=5`, no `trader/data/integrity.py` defect in the trailing 252 bars. A held name with a
  defect in its holding month earns 0. Residual survivorship (pool discovered 2021-26) is NOT fixed:
  all single-stock levels are upper bounds, comparators included.
- **Features** (`scripts/quant_landscape2_features.py`, only data dated <= the month-end):
  `seas_hs` = mean return of the holding month's calendar month at lags 12..240 months (>= 5 years);
  lagged months containing an integrity defect are excluded. `ear` = the stock's return minus SPY's
  from 10 sessions before its latest EDGAR filing to 1 session after (filing 2-95 days before the
  month-end; the 10-session lead-in because 10-Q/10-K filings trail the earnings release). `eap` = the company had an EDGAR filing
  (eps/ni/revenue/assets `filed`) dated within the holding month shifted back 365 days.
- **ETFs (Q4):** Yahoo total-return closes (auto-adjusted), 2002-06 on. Country: EWJ EWG EWU EWC EWA
  EWH EWS EWL EWQ EWI EWP EWD EWN EWW EWY EWT EWZ EWK EWO (19). Sectors: XLK XLF XLE XLV XLI XLY XLP
  XLU XLB (9). Integrity: an ETF with a defect in the trailing 252 sessions is excluded that month;
  a defect in the holding month pays 0.
- **Rebalance** month-end close to month-end close, equal weight. **Costs** stocks 10 bp per side on
  drift-adjusted turnover (stress 25 bp); ETFs 3 bp (stress 10 bp). Long-only, no leverage.
- **Windows:** 2008-02 .. 2026-06, split at 2018-01. Q3 needs 12 months of factor returns after
  fundamentals exist: 2011-07 .. 2026-06. Sharpe on monthly returns in excess of T-bills.

## Registered variants (8 trials)

| id | construction | comparator (same harness) |
|---|---|---|
| Q1 | top-30 by `seas_hs`, PIT-200 | EW PIT-200 |
| Q2a | EW all predicted reporters in PIT-200 (fewer than 10: hold EW PIT-200) | EW PIT-200 |
| Q2b | top-30 by raw 6-1 momentum (positive only) among predicted reporters | raw 6-1 momentum top-30, PIT-200 (`CMP200_raw`) |
| Q3a | composite z (as P2a, 2026-11-17) of the factors whose trailing-12-month tercile spread is > 0; none positive = cash | static P2a composite, all seven factors |
| Q3b | same, the 3 factors with the best trailing 12 months | static P2a composite |
| Q4a | country ETFs: rank-average of 12-1 momentum and value (−log P(t−12)/P(t−60)); top quarter, EW | EW all 19 country ETFs |
| Q4b | same on the 9 sector SPDRs (top 2) | EW 9 sectors |
| Q5 | top-30 by mean(percentile of raw 6-1 momentum, percentile of `ear`), positive momentum only; no `ear` = momentum percentile alone | raw 6-1 momentum top-30 (`CMP200_raw`) |

DSR trial set: every trial Sharpe on record — 44 gauntlet + 7 (2026-10-25) + 8 (2026-11-17) + 4
(2026-11-18 GP tilts) + these 8 = **71**. Bonferroni one-sided p < 0.05/8 = **0.00625**.

## Pass rules (a variant is worth an engine run + shadow only if ALL hold)

1. Sharpe beats its comparator, paired one-sided p < 0.00625 (`sharpe_difference_test`).
2. The Sharpe gain is positive in both halves (pre / post 2018-01).
3. DSR >= 0.95 over the 71 trials.
4. CAPM alpha vs SPY t > 2, net of base costs.
5. At stress costs it still beats the comparator at stress costs.
6. As a 25% sleeve beside the deployed two (engine series `mom_pit_1` / `trend`, pro rata cut), the
   book's Sharpe beats the **+25% SPY control** with one-sided p < 0.05.
7. PBO across the 8 registered variants (CSCV, common months) < 50%.

Reported regardless: CAGR, vol, Sharpe, monthly MaxDD (understates daily), SPY levered to the same
vol, correlation with each live sleeve and SPY, ENB with the two sleeves, turnover, the same-harness
difference vs raw momentum and vs SPY. Post-hoc (labelled, never scored): a 2004-02..2008-01
holdout where history allows, and Q2a's spread by calendar month.
