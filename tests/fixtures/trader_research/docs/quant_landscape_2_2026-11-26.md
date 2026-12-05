# The quant strategy landscape, part 2: a sourced literature survey and eight more prototypes (2026-11-26)

Question (owner): run another investigation with more strategies, show the investigation itself, and
say what resources were used. Nothing the live daemon reads was changed: no `.env`, config,
launchd, data-store or `ALLOCATIONS` edits. The prototypes read the store and write only to `/tmp`
and `docs/`.

- Pre-registration, committed before any real number: `docs/quant_landscape_2_2026-11-26_prereg.md`
  (commit f49a19d, "Pre-register quant landscape 2 prototypes (Q1-Q5) before any real result is
  computed"; if a rebase changes the ID, `git log --format='%h %s' -- docs/quant_landscape_2_2026-11-26_prereg.md`
  finds it).
- Feature builder: `scripts/quant_landscape2_features.py`. Study: `scripts/quant_landscape2_study.py`.
  Every monthly series and statistic: `docs/quant_landscape_2_2026-11-26.json`.
- This branch also carries the unlanded 2026-11-17 landscape (`silkworm/tsk_4649467490`), cherry-picked
  unchanged because this study reuses its harness. **Landing this branch lands that one too**, and
  makes `silkworm/tsk_4649467490` redundant.

```bash
/Users/ryansharp/workspace/trader/.venv/bin/python3 -m venv /tmp/qvenv
/tmp/qvenv/bin/pip install numpy pandas pyarrow scipy scikit-learn python-dotenv aiosqlite httpx yfinance
D=/Users/ryansharp/workspace/trader/data
PYTHONPATH=. /tmp/qvenv/bin/python scripts/quant_landscape_panel.py --data $D       # ~45 s
PYTHONPATH=. /tmp/qvenv/bin/python scripts/quant_landscape2_features.py --data $D   # ~15 s
PYTHONPATH=. /tmp/qvenv/bin/python scripts/quant_landscape2_study.py --data $D      # ~90 s
```

## Bottom line

1. **None of the eight pre-registered prototypes passes. They do not come close.** All eight fail
   six of the seven rules; only PBO passes (0.36). No variant beats its own comparator in either
   direction with any significance: the best paired p is 0.25. No variant has CAPM alpha t above
   1.3. As a 25% sleeve, none beats simply adding 25% SPY (best p 0.34).
2. **What was tested:** same-calendar-month seasonality (Q1); the earnings-announcement premium,
   built from a free EDGAR proxy (Q2a/b); factor momentum (Q3a/b); value plus momentum on country
   and sector ETFs (Q4a/b); and earnings-announcement-return momentum (Q5).
3. **The literature, now read rather than recalled, mostly predicted this.** Seasonality is ~0
   after publication in the open-source anomaly data (a reader's own Chen-Zimmermann check). Factor
   momentum is largely spanned by stock momentum. Chen & Velikov (2023) put the average published
   anomaly at 4-8 bp/month net of costs and decay. Our results add a large-cap, long-only,
   point-in-time confirmation, not a surprise.
4. **One result is a test of the data, not of the idea.** The earnings-announcement premium (Q2)
   came out negative, against 40 years of evidence. The EDGAR 10-Q/10-K *filing* date is a poor
   stand-in for the earnings *release* date. Predicting "files in August" selects late filers, and
   late filers are a known bad-news group. The proper free test uses **EDGAR 8-K Item 2.02 dates**,
   the actual earnings release. That is the one genuinely open lead, and it is filed as a proposal.
5. **The deployed book's problem is unchanged.** Every equity candidate here, like those in October
   and 2026-11-17, lifts the 75/25 book about as much as SPY does, and no more. The decisions that
   move the book are still the owner's open ones: the risk-adjusted ranking sign-off and the
   momentum weight. No new family competes with them.
6. **Two free data sources were found that the repo does not use:** Cboe's implied-correlation
   indices (COR1M/COR3M daily from 2006, DSPX from 2014) and FINRA's short-interest and Reg SHO
   files (only ~5 years free, so no 2008 backtest). Neither was prototyped; see the map.

## 0. How this investigation was run (the investigation itself)

1. **Started from what was done.** Read `docs/quant_landscape_2026-11-17.md` (27 families, on
   `silkworm/tsk_4649467490`), `docs/quant_candidates_2026-10-25.md`,
   `docs/gross_profitability_momentum_2026-11-18.md`, the TRADING_PLAN.md summary sections and the
   gauntlet caches (`data/research/gauntlet_returns.json`, 44 series). Nothing below repeats a family
   tested there. Where a new family touches an old one, the overlap is named.
2. **Literature survey with sources actually read.** Three reader agents covered: (A) seasonality,
   intraday/overnight, earnings-announcement premium, revision proxies, publication decay; (B) short
   interest, ETF flows, factor/sector rotation, regime timing, sector trend, cross-asset value and
   momentum; (C) options dispersion, defensive and crisis overlays, 2023-2026 out-of-sample work, and
   implementation costs. Each was told to fetch and read every source and to label it full text,
   abstract, summary, snippet or failed. SSRN, Alpha Architect, MDPI and etf.com refused automated
   fetches (HTTP 403), so those papers were read through NBER, journal, author or AQR copies where
   available. The read-status of every source is in §8. Reader A also computed post-publication
   returns from the free Chen-Zimmermann portfolio files.
3. **Chose 4 families (8 trials) that the data can test honestly** and wrote the pass rules. A first
   draft had two seasonality variants. After the survey reported seasonality dead post-publication,
   one was swapped for earnings-announcement-return momentum, the one earnings family the survey
   found still significant. Both drafts are described in the pre-registration, which was committed
   before any real run.
4. **Checked the code before seeing any result.** A `--smoke` run used forward returns shuffled
   within each month and random-walk ETF prices. On those, every signal should score about zero
   against its comparator, and it did (ΔSharpe −0.04…+0.04; Q2a −0.18 from its turnover cost). That
   rules out look-ahead in the selection code.
5. **One real run, then an independent code review** (§6) against the committed rules.
6. **Reproduction check:** the rebuilt panel reproduces the 2026-11-17 study's raw-momentum
   comparator exactly (`CMP200_raw` 14.5% CAGR, 24.8% vol, Sharpe 0.62, halves 0.38/0.83, MaxDD
   −57.8%, the same figures to the digit). The 11-17 harness correlates 0.956 with the engine's deployed
   sleeve but reads ~+0.15 Sharpe optimistic, so every candidate here is compared with a comparator
   built in the same harness.

## 1. The ranked map: families not covered before

Ranking = mechanism × evidence net of post-publication decay × what was measured here ×
feasibility for trader (~$200k IBKR paper, Yahoo daily bars 2002+, EDGAR 2009+, no paid data). Effort
is to an honest prototype: S < 1 day, M 1-3 days, L > 3 days. full source list with read-status in §8.

| # | family | mechanism | evidence and decay (as read) | trader feasibility, data cost | effort | measured here | rank |
|---|---|---|---|---|---|---|---|
| 1 | **Earnings-announcement premium, proper dates** | announcers carry undiversifiable news risk (Savor-Wilson) or attention/volume (Frazzini-Lamont) | 61 bp/mo L/S 1973-2004, stronger in large caps (FL, full text); 7.2%/yr in 46 countries (Barber et al., digest). **Decay:** Heitz et al. 2020 report it 36 bp lower after 2004 (snippet only, unverified) | free: EDGAR 8-K Item 2.02 dates (the release itself) via the submissions API; not yet ingested | M | the filing-date proxy fails (Q2a −0.14 vs EW, p 0.97), but the proxy is the suspect (§3) | **1: re-test with 8-K dates** |
| 2 | **Book-level market-vol scaling** | cut all exposure when market vol is high | the only vol-management result that survives OOS and costs (DeMiguel et al. 2024, full text); single-factor scaling fails OOS (Cederburg et al. 2020) | C1 already does this per asset; book-level scaling of the deployed two is untested | S | not run | 2 |
| 3 | **Implied correlation (COR1M/COR3M) as a regime gate** | the correlation risk premium predicts market returns (DMV 2013, full text) | in-sample only; anomaly-style market timing is fragile (Cakici et al. 2024, snippet) | free Cboe CSVs from 2006-01 (verified by download) | S | not run | 3 |
| 4 | **Days-to-cover as an exclusion filter** | shorts are informed; DTC adjusts for trading cost | VW DTC L/S 0.67%/mo, t 2.24, 1988-2012 (Hong et al., full text); no OOS in paper | FINRA: free files hold ~5 rolling years; exchange-listed history before that unverified, so no 2008 backtest | M | not run | 4: forward-shadow only |
| 5 | Factor momentum | factors with a good year keep earning | 53 vs 1 bp/mo after winning vs losing years (Ehsani-Linnainmaa, abstract); largely spanned by stock momentum except at 1-month lag (Falck et al., abstract) | built from our 7 panel factors | done | Q3a/b: −0.04 / −0.01 vs the static composite | drop |
| 6 | Value + momentum everywhere (ETFs) | value and momentum negatively correlated across asset classes | country-index 50/50 Sharpe 1.16, 1972-2011 (AMP, full text); no cross-asset post-2013 update found | Yahoo country and sector ETFs | done | Q4a 0.00 vs EW country; Q4b −0.09 vs EW sectors | drop as return; Q4b cuts DD |
| 7 | Earnings-announcement return ("earnings momentum") | under-reaction to the news in the release | Chen-Zimmermann AnnouncementReturn VW 0.79%/mo t 2.2 since 2015, but t ~1 above the NYSE-20th size cut (reader's own calc) | EDGAR filing window proxy | done | Q5 −0.05 vs raw momentum | drop (with filing-date proxy) |
| 8 | Same-calendar-month seasonality | recurring seasonal flows / mispricing | t 7.6 in-sample; ~0 post-2008 in every weighting (reader's own Chen-Zimmermann calc); JKP's weakest-replicating theme | trivial | done | Q1 +0.06 vs EW, p 0.25, alpha t 0.68 | drop |
| 9 | Quality / junk avoidance (QMJ) | junk is overpriced | top-decile US Sharpe 0.53 vs bottom 0.06 (AFP 2019, full text); large caps replicate 77-82% (JKP) | built (P2, 11-17); GP tilt failed 11-18 | — | static composite CMP_P2a: alpha t 2.52 in 2008-26 (post-hoc; see §4) | covered before |
| 10 | Aggregate short interest as a market gate | short sellers forecast cash flows | OOS R² 13% annual, 1973-2013 (Rapach et al., abstract) | no free long history | L | not run | low (data) |
| 11 | ETF flows / creation-redemption | non-fundamental demand reverses | driven by levered/inverse ETFs; ~19 bp/mo in plain ETFs (Brown et al. draft, full text) | needs daily shares-outstanding history (no free source confirmed) | L | not run | low |
| 12 | Regime-model (HMM) factor rotation | factors behave differently by regime | positive paper's OOS is ~2.6 years (snippet only); contrarian timing adds nothing once you hold the factor (Asness et al. 2017, abstract) | buildable | M | not run | drop |
| 13 | Sector / Faber trend | trend avoids drawdowns | post-publication won 3 of 7 years, depended on 2008 (Faber via CXO summary) | essentially deployed as CrossAssetTrend | — | — | already deployed |
| 14 | Crisis-alpha overlays (puts, Treasuries, credit, trend) | pay in the worst months | trend and quality the best crisis performers; puts too costly (Harvey et al. 2019, summaries + exhibit notes) | trend + credit gate already in the book; TSMOM L/S tested 11-17 | — | — | covered |
| 15 | Dispersion / correlation trading with options | correlation risk premium | priced, but uncapturable after frictions (DMV 2009, abstract); loses in crises (Quantpedia summary) | needs 21+ option legs; reconstructed chains only 2024-05→2025-12 | L | not run | drop |
| 16 | Market intraday momentum | gamma hedging into the close | OOS R² 1.2%, needs intraday execution (Gao et al., working-paper full text); OOS vanishes (Rosa 2022, abstract) | Massive minute bars exist, but same-day execution | L | not run | drop |
| 17 | Overnight drift | close-to-open premium | ~0 since 2021 OOS (NY Fed 2026, full text); tested here 2026-10 (breaks even at 0.2 bp) | — | — | — | drop (confirmed) |
| 18 | Betting against beta | leverage constraints | Sharpe 0.78 1926-2012 (FP 2014, full text) but $1.05 per $1 sits in the bottom 1% of cap (Novy-Marx-Velikov, abstract) | large-cap long-only version = low-vol, tested before | — | — | drop |

**Cross-cutting evidence on decay and costs (read):** anomalies earn 26% less out of sample and 58%
less after publication (McLean-Pontiff); JKP find ~1/3 shrinkage but 77-82% replication in large
caps; Chen-Velikov put the average anomaly at 4-8 bp/mo net of spreads and decay, the best at
10-20 bp; UMD costs ~46-48 bp/mo to trade (Novy-Marx-Velikov 2016; DeMiguel et al. 2024).
Strategies above ~50% monthly turnover rarely survive costs. Q1, Q2a, Q2b and Q5 here all turn over
15-17x a year.

## 2. Prototype setup (pre-registered; full text in the prereg file)

Stocks (Q1, Q2, Q3, Q5): point-in-time top-200 of the 1,500-name pool by trailing 126-bar median
dollar volume (≥ $5, ≥ $25M/day), splice gate `max_gap=5`, no integrity defect in the trailing 252
bars. 4,708 defect rows across the pool (zero_volume 2,796, frozen_with_volume 697, price_jump 459,
ohlc_inconsistent 434, nonpositive 322). 41 held name-months had a defect in the holding month and
were paid 0. Monthly, equal weight, 10 bp per side on drift-adjusted turnover (stress 25 bp).
ETFs (Q4): Yahoo total-return closes; 19 country ETFs and 9 sector SPDRs; 3 bp (stress 10 bp); the
only ETF defects are 2002-04 zero-volume days in thin country funds (EWK also 7 frozen bars, 2002-03),
all before any trading window. Window 2008-02 → 2026-06, split 2018-01; Q3 2011-07 → 2026-06. Sharpe
in excess of T-bills. DSR over **71 trials** (44 gauntlet + 7 Oct + 8 Nov-17 + 4 GP + 8 here).
Bonferroni p < 0.00625.

## 3. Results

### Standalone (Sharpe ex-T-bills; MaxDD monthly, understates daily)

| | comparator | CAGR | vol | Sharpe | pre / post 2018 | MaxDD | β | α t | DSR | corr mom / trend / SPY | ENB | ΔSR vs comparator (p) | Δ pre / post | turnover/yr |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|---|---:|---|---|---:|
| EW PIT-200 (comparator) | | 11.7% | 18.6% | 0.62 | 0.61 / 0.62 | −51.6% | 1.14 | −0.81 | | 0.52 / 0.64 / 0.96 | 1.82 | | | 1.4x |
| raw 6-1 mom top-30 (comparator) | | 14.5% | 24.8% | 0.62 | 0.38 / 0.83 | −57.8% | 1.17 | 0.62 | | 0.70 / 0.64 / 0.75 | 1.68 | | | 8.9x |
| **Q1** same-month seasonality | EW | 15.8% | 23.9% | 0.68 | 0.60 / 0.77 | −54.2% | 1.31 | 0.68 | 0.66 | 0.52 / 0.55 / 0.86 | 1.91 | +0.06 (0.25) | −0.02 / +0.15 | 15.1x |
| **Q2a** EAP, predicted reporters (filing-date proxy) | EW | 9.1% | 19.2% | 0.48 | 0.52 / 0.44 | −51.6% | 1.12 | −1.66 | 0.33 | 0.53 / 0.63 / 0.92 | 1.83 | −0.14 (0.97) | −0.09 / −0.18 | 17.2x |
| **Q2b** momentum among predicted reporters | raw mom | 8.5% | 18.4% | 0.46 | 0.15 / 0.80 | −57.8% | 0.85 | −0.28 | 0.30 | 0.60 / 0.62 / 0.73 | 1.78 | −0.16 (0.89) | −0.23 / −0.03 | 15.1x |
| **Q3a** factor momentum, positive factors | static P2a | 18.0% | 18.9% | 0.89 | 1.30 / 0.79 | −26.7% | 1.03 | 1.17 | 0.89 | 0.62 / 0.58 / 0.79 | 1.80 | −0.04 (0.60) | +0.08 / −0.05 | 4.7x |
| **Q3b** factor momentum, best 3 | static P2a | 17.8% | 17.7% | 0.93 | 1.41 / 0.79 | −25.5% | 1.04 | 1.22 | 0.91 | 0.61 / 0.62 / 0.85 | 1.78 | −0.01 (0.52) | +0.19 / −0.04 | 5.3x |
| **Q5** announcement return × momentum | raw mom | 12.3% | 22.4% | 0.57 | 0.36 / 0.77 | −57.8% | 1.12 | 0.17 | 0.48 | 0.65 / 0.66 / 0.79 | 1.70 | −0.05 (0.79) | −0.03 / −0.06 | 9.4x |
| EW 19 country ETFs (comparator) | | 6.1% | 19.8% | 0.33 | 0.24 / 0.45 | −57.2% | 1.07 | −2.08 | | 0.35 / 0.64 / 0.85 | 1.94 | | | — |
| **Q4a** country value + momentum | EW country | 6.0% | 19.7% | 0.33 | 0.15 / 0.55 | −51.5% | 1.01 | −1.69 | 0.14 | 0.38 / 0.66 / 0.81 | 1.91 | −0.00 (0.52) | −0.09 / +0.09 | 5.7x |
| EW 9 sector SPDRs (comparator) | | 10.7% | 15.3% | 0.66 | 0.65 / 0.66 | −46.4% | 0.94 | −0.24 | | 0.38 / 0.64 / 0.96 | 1.93 | | | — |
| **Q4b** sector value + momentum | EW sectors | 9.3% | 15.6% | 0.57 | 0.55 / 0.59 | −26.3% | 0.78 | 0.10 | 0.47 | 0.33 / 0.57 / 0.79 | 2.03 | −0.09 (0.75) | −0.10 / −0.07 | 7.1x |
| SPY TR | | 11.6% | 15.7% | 0.70 | | −46.3% | | | | | | | | |

Q3's window (2011-07 → 2026-06): SPY Sharpe 0.89, MaxDD −24.8%; static P2a composite 0.93 over the
same months. SPY levered to each candidate's vol would earn: Q1 16.2% (MaxDD −62.5%), Q3a 17.9%
(−32.0%), Q3b 17.0% (−30.1%), Q4b 11.5% (−45.9%), Q5 15.4% (−59.9%). Q1 and Q3 earn about what
vol-matched SPY earns; Q2, Q4a and Q5 earn less.

Stress costs (25 bp stocks / 10 bp ETFs): Q1 0.57, Q2a 0.32, Q2b 0.33, Q3a 0.84, Q3b 0.86, Q4a 0.31,
Q4b 0.54, Q5 0.51. Every one is behind its comparator at stress.

### As a 25% sleeve beside the deployed two (engine sleeve series, pro-rata cut)

| book | Sharpe | Δ vs deployed (p) | Δ vs +25% SPY (p) | MaxDD |
|---|---:|---|---|---:|
| deployed 75/25 | 0.54 | | | −27.0% |
| + 25% SPY (control) | 0.65 | | | −25.3% |
| + Q1 | 0.67 | +0.125 (0.064) | +0.019 (0.35) | −28.1% |
| + Q2a | 0.58 | +0.038 (0.29) | −0.068 (0.98) | −28.3% |
| + Q2b | 0.56 | +0.022 (0.36) | −0.084 (0.94) | −25.4% |
| + Q4a | 0.55 | +0.005 (0.48) | −0.101 (0.98) | −24.4% |
| + Q4b | 0.63 | +0.091 (0.094) | −0.015 (0.63) | **−19.0%** |
| + Q5 | 0.60 | +0.055 (0.20) | −0.051 (0.85) | −28.8% |
| deployed, Q3 window | 0.60 | | | |
| + 25% SPY, Q3 window | 0.73 | | | |
| + Q3a | 0.75 | +0.147 (0.014) | +0.012 (0.41) | −26.3% |
| + Q3b | 0.75 | +0.153 (0.009) | +0.017 (0.34) | −25.9% |

PBO across the eight registered variants: **0.36** (CSCV, 180 common months 2011-07 → 2026-06).

### Verdicts against the pre-registered rules

| | R1 p vs comp | R2 both halves | R3 DSR ≥ 0.95 | R4 α t > 2 | R5 stress | R6 beats +SPY | R7 PBO | verdict |
|---|---|---|---|---|---|---|---|---|
| Q1 | ✗ 0.25 | ✗ | ✗ 0.66 | ✗ 0.68 | ✗ | ✗ 0.35 | ✓ | **fail** |
| Q2a | ✗ 0.97 | ✗ | ✗ 0.33 | ✗ −1.66 | ✗ | ✗ 0.98 | ✓ | **fail** |
| Q2b | ✗ 0.89 | ✗ | ✗ 0.30 | ✗ −0.28 | ✗ | ✗ 0.94 | ✓ | **fail** |
| Q3a | ✗ 0.60 | ✗ | ✗ 0.89 | ✗ 1.17 | ✗ | ✗ 0.41 | ✓ | **fail** |
| Q3b | ✗ 0.52 | ✗ | ✗ 0.91 | ✗ 1.22 | ✗ | ✗ 0.34 | ✓ | **fail** |
| Q4a | ✗ 0.52 | ✗ | ✗ 0.14 | ✗ −1.69 | ✗ | ✗ 0.98 | ✓ | **fail** |
| Q4b | ✗ 0.75 | ✗ | ✗ 0.47 | ✗ 0.10 | ✗ | ✗ 0.63 | ✓ | **fail** |
| Q5 | ✗ 0.79 | ✗ | ✗ 0.48 | ✗ 0.17 | ✗ | ✗ 0.85 | ✓ | **fail** |

### What each result says

- **Q1, seasonality: dead, as the literature said.** A +0.06 Sharpe edge over equal weight comes
  entirely from post-2018 and from beta 1.31. In the 2004-08 holdout it scored −0.40 against
  equal weight's 0.69. Turnover is 15x a year.
- **Q2, earnings-announcement premium: a failed proxy, not a failed idea.** Predicted reporters
  underperform equal weight in 9 of 12 calendar months (August −0.44%/mo, t −3.9; May −0.36%,
  t −2.2). That is the wrong sign for every published EAP study. The likely cause is the proxy. A
  firm predicted to *file* in August is a calendar-year firm that files its Q2 10-Q late, or an
  off-cycle filer. Late filing is itself associated with bad news (the classic "timeliness"
  result; not re-read in this survey, so treat it as a hypothesis). The published tests use
  announcement dates (Compustat RDQ / I/B/E/S). Free EDGAR has those as **8-K Item 2.02**.
  Before 2009 Q2 and Q5 hold their comparators (no EDGAR), so their "pre" half is diluted.
- **Q3, factor momentum: no help over holding all seven factors.** Accruals and momentum were the
  factors chosen most often. The static composite it is compared with is the 11-17 study's P2a:
  Sharpe 0.93 and alpha t 2.52 here (post-hoc and window-dependent; see §4).
- **Q4, value + momentum on ETFs: nothing on countries; drawdown, not return, on sectors.**
  Country ETFs as a class returned 6%/yr since 2008, and selection within them added nothing.
  Sector value+momentum loses 0.09 Sharpe to equal-weight sectors. As a 25% sleeve it cuts the
  book's MaxDD from −27.0% to −19.0% (the +SPY control gives −25.3%). That is about what 25%
  T-bills gave in the 11-17 study (−20.3%), at a higher Sharpe (0.63 vs 0.54). It is a lead for
  a defensive sleeve only, and post-hoc.
- **Q5, announcement-return momentum: nothing in this universe.** Consistent with the reader's
  Chen-Zimmermann check (t ~1 above the NYSE-20th size cut). The same filing-date caveat as Q2
  applies: the 10-session lead-in may miss the release.

## 4. Post-hoc observations (not registered, not scored: leads only)

- **The static quality/value/low-vol + momentum composite (11-17's P2a) keeps showing up.** Here,
  over the full 2008-02 → 2026-06 window, it reads Sharpe 0.92, alpha t 2.52, MaxDD −25.5%. As a
  25% sleeve it gives book +0.159 (p 0.002 vs deployed) but only +0.053 vs +SPY (p 0.12). Caveat:
  this row includes 2008-02 → 2010-06, before fundamentals exist, when the arm sat in T-bills. That
  flatters it, so do not compare it to the 11-17 study's 1.02 (2010-07 on). It failed its own
  registered test on 11-17. It remains the strongest equity lead in three studies, and the
  survivorship-biased pool flatters it most.
- **Sector value+momentum as a defensive 25%**: −19.0% book MaxDD, as above.
- **Holdout 2004-02 → 2008-01:** Q1 −0.40 vs EW 0.69. Q2, Q2b and Q5 are identical to their
  comparators there (EDGAR starts 2009). Q4 has no holdout: its value signal needs five years of
  prices, and the Yahoo series start 2002-06.

## 5. Measured vs assumed

**Measured:** everything in the tables, on stored and Yahoo bars with integrity screening, over the
stated windows. **Assumed:**
- Costs as stated, no impact beyond them (fine at ~$50k per 25% sleeve).
- Monthly MaxDD understates daily.
- Harness optimism (~+0.15 Sharpe, measured 11-17) applies to candidates and comparators alike.
- The pool's residual survivorship (pre-2021 delistings missing) biases every single-stock level up.
- Filing dates are a stand-in for announcement dates (Q2, Q5). §3 argues this is wrong enough to
  invalidate Q2 as a test of the premium.
- Literature magnitudes are what the authors report. Where only an abstract, summary or snippet
  was read, the number was not checked against the paper (§8 marks each).

**Deviations from the pre-registration:** none in the scored runs. Two caveats from the code
review: (1) Q3 sat in cash for its first two holding months (2011-07, 2011-08), because the
asset-growth factor return has gaps in 2010. Starting at 2011-09 instead moves Q3a's ΔSharpe from
−0.040 to −0.055 and Q3b's from −0.006 to −0.021. (2) Rule R2 as coded also requires the
full-sample gain to be positive, which is slightly stricter than the prereg wording. It changes no
verdict.

## 6. Independent code review

An independent review agent read both new scripts against the pre-registration. It re-derived
every feature by its own implementation on 560 sampled rows (`seas_hs`, `ear` and `eap`, 0
mismatches) and rebuilt Q4's selections independently (231/231 months match). It re-ran the study,
which reproduced the JSON to 1e-12, and confirmed that the DSR set holds 71 Sharpes. **No material
bug; no verdict changes.** Low-severity findings, all quantified:

- **Q3's cash start.** Covered under "Deviations" in §5.
- **Q2a, Q2b and Q5 equal their comparators before EDGAR coverage.** Restricted to covered
  months, ΔSharpe is: Q2a −0.18, Q2b −0.08, Q5 −0.02 (p 0.64). Q5's pre-2018 half turns +0.004.
  Every one still fails R1-R3.
- **A defect on a month's last bar is excluded from that month's return but not the next.** This
  affects 52 of 815 defects; Q1 moves from 0.064 to 0.062.
- **The ETF comparators pay no costs.** About 1-3 bp a year, and this works against Q4.
- **EDGAR coverage tilts Q2a toward surviving names.** Equal weight over covered names only
  scores 0.871 vs 0.860; Q2a is still −0.18 below that.
- **June 2026 is one day in the engine sleeve series.** This was already known from 11-17.

Review scratch (scripts, patched features, re-runs): `/tmp/ql2review`.

## 7. Roadmap

**Live decisions (owner's; nothing here changes them):** the risk-adjusted ranking sign-off and the
momentum weight remain the levers that move the book. This study adds no candidate to the live path.

**Next research, in order (each to be pre-registered):**
1. **EAP with real announcement dates.** Ingest EDGAR 8-K filings with Item 2.02 (Results of
   Operations) for the pool (submissions API, free), then re-run Q2a/Q2b on those dates. It is the
   one family here whose failure is about our data, and the literature is strongest in large caps.
2. **Book-level market-vol scaling of the deployed two** (DeMiguel et al. 2024): scale both sleeves
   by trailing SPY vol, de-risk only, through the engine, vs the deployed book and vs C1.
3. **COR3M implied-correlation gate**: a pre-registered test against the HYG/LQD gate it would join
   or replace, using the free Cboe CSV (2006 on).
4. **Days-to-cover**: only as a forward shadow (FINRA's free history is ~5 years), if ever.

**Drop:** same-month seasonality, factor momentum on our factors, country value+momentum, sector
value+momentum as a return source, announcement-return momentum with the filing-date proxy,
dispersion trading, intraday momentum, ETF-flow signals (no free data, effect lives in levered ETFs),
HMM factor rotation.

## 8. Sources and resources

**How to read this section.**
- **Read status** says how much of each source was actually read this session:
  - *full* — full text, or the relevant sections of it;
  - *abstract*;
  - *summary* — a third-party digest or blog summary;
  - *snippet* — a web-search result only; no URL was requested;
  - *failed* — fetched but not readable, with the reason.
- Nothing in the report rests on a source recalled from memory without a fetch attempt. Where
  only a snippet exists, the claim is marked unverified.
- PDFs were downloaded by the reader agents and their text extracted with throwaway scripts
  under `/tmp`, which have since been deleted.
- Access date for everything: **2026-11-26**.
- The "§" column says what each source supports in this report.

### 8.1 Seasonality, intraday/overnight, earnings announcements, decay (reader A)

| # | authors (year) | title | venue | URL used | read | supports |
|---|---|---|---|---|---|---|
| A1 | Heston, Sadka (2008) | Seasonality in the cross-section of stock returns | JFE 87(2) | https://ideas.repec.org/a/eee/jfinec/v87y2008i2p418-445.html | failed (bibliographic record only) | Q1 design; figures via A4/A20 |
| A2 | Keloharju, Linnainmaa, Nyberg (2016) | Return Seasonalities | JF 71(4); NBER w20815 | https://www.nber.org/papers/w20815 | abstract | Q1 mechanism |
| A3 | Keloharju, Linnainmaa, Nyberg (2021) | Are return seasonalities due to risk or mispricing? | JFE 139(1) | https://econpapers.repec.org/RePEc:eee:jfinec:v:139:y:2021:i:1:p:138-161 | abstract | seasonal reversals offset the gain (map #8) |
| A4 | Quantpedia (n.d.) | 12 Month Cycle in Cross-Section of Stocks Returns | Quantpedia | https://quantpedia.com/strategies/12-month-cycle-in-cross-section-of-stocks-returns | summary | L/S 8.6%/yr gross; costs eat it |
| A5 | Gao, Han, Li, Zhou (2018) | Market intraday momentum | JFE 129(2) | https://econpapers.repec.org/RePEc:eee:jfinec:v:129:y:2018:i:2:p:394-414 ; WP copy https://c.mql5.com/forextsd/forum/173/intraday_momentum_-_the_first_half-hour_return_predicts_the_last_half-hour_return.pdf (nd.edu copy unparseable; Alpha Architect 403) | abstract + WP full (third-party host) | map #16 |
| A6 | Baltussen, Da, Lammers et al. (2021) | Hedging demand and market intraday momentum | JFE 142(1) | https://ideas.repec.org/a/eee/jfinec/v142y2021i1p377-403.html | abstract | map #16 mechanism |
| A7 | Rosa (2022) | Understanding intraday momentum strategies | J. Futures Markets 42(12) | https://ideas.repec.org/a/wly/jfutmk/v42y2022i12p2218-2234.html | abstract | map #16: OOS vanishes |
| A8 | Lou, Polk, Skouras (2019) | A tug of war: overnight versus intraday expected returns | JFE 134(1); LSE FMG DP744 | https://econpapers.repec.org/RePEc:eee:jfinec:v:134:y:2019:i:1:p:192-213 ; https://www.fmg.ac.uk/sites/default/files/publications/DP744.pdf | abstract + 2015 WP full (large-cap appendix figure: snippet) | momentum earned overnight; not harvestable |
| A9 | Frazzini, Lamont (2007) | The Earnings Announcement Premium and Trading Volume | NBER w13090 | https://www.nber.org/system/files/working_papers/w13090/w13090.pdf | full | map #1; Q2 design (prior-year dating) |
| A10 | Savor, Wilson (2016) | Earnings Announcements and Systematic Risk | JF 71(1) | https://faculty.wharton.upenn.edu/wp-content/uploads/2012/04/Draft20111215p_edited.pdf ; https://econpapers.repec.org/RePEc:bla:jfinan:v:71:y:2016:i:1:p:83-138 | 2011 draft full; published "9.9%" snippet only | map #1 risk mechanism |
| A11 | Barber, De George, Lehavy, Trueman (2013) | The earnings announcement premium around the globe | JFE 108(1) | https://rpc.cfainstitute.org/research/cfa-digest/2013/11/the-earnings-announcement-premium-around-the-globe-digest-summary | summary (CFA Digest) | map #1: 7.2%/yr, 46 countries |
| A12 | Heitz, Narayanamoorthy, Zekhnini (2020) | The Disappearing Earnings Announcement Premium | WP | https://www.iimb.ac.in/ARC2020/Papers/The_Disappearing_Earnings_Announcement_Premium.pdf | failed (403); snippet only | map #1 decay: **unverified** |
| A13 | Quantpedia (n.d.) | Earnings Announcement Premium | Quantpedia | https://quantpedia.com/strategies/earnings-announcement-premium | summary | map #1 |
| A14 | Chan, Jegadeesh, Lakonishok (1996) | Momentum Strategies | JF 51(5) | https://ideas.repec.org/a/bla/jfinan/v51y1996i5p1681-1713.html | abstract (CFA PDF unparseable) | Q5 mechanism |
| A15 | Novy-Marx (2015) | Fundamentally, Momentum is Fundamental Momentum | NBER w20984 | https://www.nber.org/papers/w20984 | abstract | Q5 as a momentum co-rank |
| A16 | Martineau (2022) | Rest in Peace Post-Earnings Announcement Drift | Critical Finance Review 11(3-4) | https://nowpublishers.com/article/Details/CFR-0122 | failed (403); snippet only | PEAD gone in large caps: **unverified** |
| A17 | UCLA Anderson Review (2025) | (brief; URL slug "is-post-earnings-announcement-drift-a-thing-again") | Anderson Review | https://anderson-review.ucla.edu/is-post-earnings-announcement-drift-a-thing-again | summary | PEAD debate |
| A18 | McLean, Pontiff (2016) | Does Academic Research Destroy Stock Return Predictability? | JF 71(1) | https://ivey.uwo.ca/media/3775549/pontiff.pdf ; https://rpc.cfainstitute.org/research/cfa-digest/2016/06/does-academic-research-destroy-stock-return-predictability-digest-summary (Gwern copy unparseable) | draft full + summary of published | §1 decay: −26% OOS, −58% post-publication |
| A19 | Jensen, Kelly, Pedersen (2023) | Is There a Replication Crisis in Finance? | JF 78(5); NBER w28432 | https://www.nber.org/system/files/working_papers/w28432/w28432.pdf | full (2021 WP) | §1 replication 77-82% in large caps; seasonality weakest theme |
| A20 | Chen, Zimmermann (2022) | Open Source Cross-Sectional Asset Pricing | Critical Finance Review | https://www.openassetpricing.com/ (SSRN 3604626: 403) | site summary | data source for A-calc below |
| A21 | Chen, Velikov (2023) | Zeroing in on the expected returns of anomalies | JFQA 58(3) | https://www.federalreserve.gov/econres/feds/zeroing-in-on-the-expected-returns-of-anomalies.htm | abstract; "72% post-2005" snippet only | §1 net 4-8 bp/mo |

**Reader A's own calculation (dataset):** Chen-Zimmermann open-source portfolios, release
2026.10 (Hugging Face main, lastModified 2026-10-28), 1926-01 → 2025-12. Files:
- https://huggingface.co/datasets/OpenSourceAP/CrossSection/resolve/main/Portfolios/Full%20Sets%20OP/PredictorLSretWide.parquet
- `.../Portfolios/Full%20Sets%20Alt/PredictorAltPorts_DecilesVW.parquet`
- `.../Full%20Sets%20Alt/PredictorAltPorts_LiqScreen_ME_gt_NYSE20pct.parquet`
- https://raw.githubusercontent.com/OpenSourceAP/CrossSection/master/SignalDoc.csv (unpinned master)

Signals: MomSeasonShort, MomSeason, MomSeason06YrPlus, MomSeason11YrPlus, Mom12mOffSeason,
MomOffSeason, AnnouncementReturn, REV6, AnalystRevision, EarningsSurprise, EarningsStreak,
DivSeason, Mom12m. Gross monthly long-short. Supports: seasonality ~0 after publication;
AnnouncementReturn VW 0.79%/mo, t 2.2, since 2015, t ~1 above the NYSE-20th size cut.
**Not re-checked by me.**

### 8.2 Short interest, ETF flows, rotation, trend, cross-asset value/momentum (reader B)

| # | authors (year) | title | venue | URL used | read | supports |
|---|---|---|---|---|---|---|
| B1 | Hong, Li, Ni, Scheinkman, Yan (2015) | Days to Cover and Stock Returns | NBER w21166 | https://www.nber.org/papers/w21166.pdf | full | map #4 |
| B2 | Rapach, Ringgenberg, Zhou (2016) | Short interest and aggregate stock returns | JFE 121(1) | https://econpapers.repec.org/RePEc:eee:jfinec:v:121:y:2016:i:1:p:46-65 | abstract | map #10 |
| B3 | Boehmer, Jones, Zhang (2008) | Which Shorts Are Informed? | JF 63(2) | https://ideas.repec.org/a/bla/jfinan/v63y2008i2p491-527.html | abstract | map #4 (proprietary data) |
| B4-B9 | FINRA (accessed 2026-11-26) | Equity Short Interest; …/data; …/files; Short Sale Volume Data; Daily Short Sale Volume Files; About Short Sale Volume Data | finra.org | https://www.finra.org/finra-data/browse-catalog/equity-short-interest (+ /data, /files); https://www.finra.org/finra-data/browse-catalog/short-sale-volume-data (+ /daily-short-sale-volume-files); https://www.finra.org/finra-data/browse-catalog/short-sale-volume | full pages | free history ~5 rolling years; Reg SHO consolidated file from 2018-08-01. File patterns `cdn.finra.org/equity/otcmarket/biweekly/shrtYYYYMMDD.csv`, `cdn.finra.org/equity/regsho/daily/CNMSshvolYYYYMMDD.txt` (copied from the pages, not requested) |
| B10 | Ben-David, Franzoni, Moussawi (2018) | Do ETFs Increase Volatility? | JF 73(6); NBER w20071 | https://www.nber.org/papers/w20071 | abstract | map #11 |
| B11 | Brown, Davies, Ringgenberg (2021) | ETF Arbitrage, Non-Fundamental Demand, and Return Predictability | RoF 25(4) | https://ideas.repec.org/a/oup/revfin/v25y2021i4p937-972..html ; http://www.aeaweb.org/conference/2018/preliminary/paper/HGzHsdRe (revfin.org 425) | abstract + Dec-2017 draft full | map #11: ~19 bp/mo in plain ETFs |
| B12 | Wang, Yao, Yelekenova (2022) | Exchange Traded Funds and Stock Returns | EFMA 2022 WP | https://www.efmaefm.org/0EFMAMEETINGS/EFMA%20ANNUAL%20MEETINGS/2022-Rome/Adina.pdf | full | map #11: effect in illiquid stocks |
| B13 | Ehsani, Linnainmaa (2022) | Factor Momentum and the Momentum Factor | JF 77(3); NBER w25551 | https://www.nber.org/papers/w25551 | abstract | Q3 design, map #5 |
| B14 | Arnott, Kalesnik, Linnainmaa, Ramadorai (2023) | Factor Momentum | RFS 36(8) | https://ideas.repec.org/a/oup/rfinst/v36y2023i8p3034-3070..html | abstract | map #5 |
| B15 | Gupta, Kelly (2019) | Factor Momentum Everywhere | JPM 45(3) | https://cxoadvisory.com/momentum-investing/ubiquitous-equity-factor-momentum (Alpha Architect 403) | summary | map #5: Sharpe 0.84 gross |
| B16 | Falck, Rej, Thesmar (2020) | Is Factor Momentum More than Stock Momentum? | arXiv 2009.04824 | https://ideas.repec.org/p/arx/papers/2009.04824.html | abstract | map #5: spanned except 1-month lag |
| B17 | Moskowitz, Grinblatt (1999) | Do Industries Explain Momentum? | JF 54(4) | https://ideas.repec.org/a/bla/jfinan/v54y1999i4p1249-1290.html | abstract | context (tested before as sector rotation) |
| B18 | Asness, Chandra, Ilmanen, Israel (2017) | Contrarian Factor Timing is Deceptively Difficult | JPM 43(5) | https://www.aqr.com/Insights/Research/Journal-Article/Contrarian-Factor-Timing-is-Deceptively-Difficult | abstract | map #12 |
| B19 | Wang, Lin, Mikhelson (2020) | Regime-Switching Factor Investing with Hidden Markov Models | JRFM 13(12) | https://www.mdpi.com/1911-8074/13/12/311/htm | failed (403); snippet only | map #12: **unverified** |
| B20 | Faber (2007, upd. 2013) | A Quantitative Approach to Tactical Asset Allocation | J. Wealth Mgmt; SSRN 962461 | https://www.cxoadvisory.com/technical-trading/long-term-outperformance-from-trends-defined-by-moving-averages (SSRN 403; mirrors failed) | summary | map #13 |
| B21 | Hurst, Ooi, Pedersen (2017) | A Century of Evidence on Trend-Following Investing | JPM | https://fairmodel.econ.yale.edu/ec439/hurst.pdf ; AQR page | full (exhibit tables are images) | map #14 |
| B22 | Babu et al. (2020) | You Can't Always Trend When You Want | JPM | https://quantpedia.com/why-did-trend-following-underperform-in-the-last-decade/?a=6080 | summary | map #13/14 |
| B23 | Asness, Moskowitz, Pedersen (2013) | Value and Momentum Everywhere | JF 68(3) | https://w4.stern.nyu.edu/facdir/lpederse/papers/ValMomEverywhere.pdf | full | Q4 design (5-year reversal value), map #6 |
| B24 | Asness (2015) | It's Not Data Mining, Not Even Close | AQR Perspective | https://www.aqr.com/-/media/AQR/Documents/Insights/Perspectives/Its-Not-Data-Mining-Not-Even-Close.pdf | full | decay context (US factors) |

### 8.3 Options/dispersion, defensive overlays, recent OOS work, costs (reader C)

| # | authors (year) | title | venue | URL used | read | supports |
|---|---|---|---|---|---|---|
| C1 | Driessen, Maenhout, Vilkov (2009) | The Price of Correlation Risk: Evidence from Equity Options | JF 64(3) | https://ideas.repec.org/a/bla/jfinan/v64y2009i3p1377-1406.html | abstract | map #15 |
| C2 | Driessen, Maenhout, Vilkov (2013) | Option-Implied Correlations and the Price of Correlation Risk | Netspar DP 07/2013-061 | https://www.netspar.nl/wp-content/uploads/061_Driessen.pdf | full (abstract + intro) | map #3 |
| C3 | Buraschi, Trojani, Vedolin (n.d.), via Quantpedia | Equilibrium Index and Single-Stock Volatility Risk Premia | Quantpedia | https://quantpedia.com/strategies/dispersion-trading/ | summary | map #15 |
| C4 | Interactive Brokers Campus (n.d.) | Dispersion Trading in Practice: The Dirty Version | IBKR Quant News | https://www.interactivebrokers.com/campus/ibkr-quant-news/dispersion-trading-in-practice-the-dirty-version/ | failed (403) | — |
| C5 | Cboe (n.d.) | Cboe Implied Correlation Indices; DSPX dashboard | cboe.com | https://cboe.com/us/indices/implied/ ; https://www.cboe.com/us/indices/dashboard/dspx/ | page read; dashboard empty | map #3 |
| C6 | Harvey, Hoyle, Rattray, Sargaison, Taylor, Van Hemert (2019) | The Best of Strategies for the Worst of Times | JPM 45(5) | https://people.duke.edu/~charvey/Research/Published_Papers/P140_The_best_of.pdf ; https://www.man.com/insights/best-strategies-for-the-worst-crises ; https://quantpedia.com/the-best-of-strategies-for-the-times-of-crisis/ (SSRN, Alpha Architect 403) | partial (exhibit notes) + summaries | map #14 |
| C7 | Kaminski (2011) | In Search of Crisis Alpha | CME Group | cmegroup.com page (timeout); efficient.com PDF (wrong document) | failed | concept only, no numbers used |
| C8 | Moreira, Muir (2017) | Volatility-Managed Portfolios | JF 72(4); NBER w22208 | https://www.nber.org/papers/w22208 | abstract | map #2 |
| C9 | Cederburg, O'Doherty, Wang, Yan (2020) | On the Performance of Volatility-Managed Portfolios | JFE 138(1) | https://econpapers.repec.org/RePEc:eee:jfinec:v:138:y:2020:i:1:p:95-117 (Lehigh PDF unparseable) | abstract | map #2: single-factor fails OOS |
| C10 | DeMiguel, Martín-Utrera, Uppal (2024) | A Multifactor Perspective on Volatility-Managed Portfolios | JF | https://lbsresearch.london.edu/id/eprint/3716/1/The%20Journal%20of%20Finance%20-%202024%20-%20DeMIGUEL%20-%20A%20Multifactor%20Perspective%20on%20Volatility%E2%80%90Managed%20Portfolios.pdf | full (abstract, intro, costs) | map #2; UMD ~46 bp/mo cost |
| C11 | Frazzini, Pedersen (2014) | Betting Against Beta | JFE 111(1) | https://research-api.cbs.dk/ws/portalfiles/portal/60082899/lasse_heje_pedersen_et_al_betting_against_beta_publishersversion.pdf | full (abstract + intro) | map #18 |
| C12 | Novy-Marx, Velikov (2018) | Betting Against Betting Against Beta | WP | https://mysimon.rochester.edu/novy-marx/research/BABAB.pdf | abstract | map #18 |
| C13 | Asness, Frazzini, Pedersen (2019) | Quality Minus Junk | RAS 24(1) | https://research-api.cbs.dk/ws/portalfiles/portal/60211462/lasse_heje_pedersen_et_al_quality_minus_junk_publishersversion.pdf | full (abstract + tables) | map #9 |
| C14 | Jensen, Kelly, Pedersen (2023) | Is There a Replication Crisis in Finance? | JF 78(5) | https://nber.org/system/files/working_papers/w28432/w28432.pdf | full | same as A19 |
| C15 | Chen, Velikov (2023) | Zeroing In on the Expected Returns of Anomalies | JFQA 58(3) | https://www.cambridge.org/core/journals/journal-of-financial-and-quantitative-analysis/article/zeroing-in-on-the-expected-returns-of-anomalies/945133D5A3ECEEAF466AEE91551FD225 | abstract | same as A21 |
| C16 | Chen, Lopez-Lira, Zimmermann (2022, v7 2025-12-29) | Does Peer-Reviewed Research Help Predict Stock Returns? | arXiv 2212.10317 | https://arxiv.org/abs/2212.10317 | abstract | decay: ~50% survives post-sample |
| C17 | Cakici, Fieberg, Metko, Zaremba (2024) | Do Anomalies Really Predict Market Returns? New Data and New Evidence | RoF 28(1) | none requested | snippet only | map #3 caution: **unverified** |
| C18 | Dong, Li, Rapach, Zhou (2022) | Anomalies and the Expected Market Return | JF 77(1) | wrong NBER URL fetched (a different paper) | snippet only | **unverified** |
| C19 | Swade, Hanauer, Lohre, Blitz (2024) | Factor Zoo (.zip) | JPM 50(3) | https://www.robeco.com/en-us/insights/2023/11/honey-we-shrunk-the-factor-zoo | summary | context |
| C20 | Boyarchenko, Larsen, Whelan (2026-07-01) | The Disappearing Overnight Drift | Liberty Street Economics (NY Fed) | https://libertystreeteconomics.newyorkfed.org/2026/07/the-disappearing-overnight-drift/ | full | map #17 |
| C21 | Novy-Marx, Velikov (2016) | A Taxonomy of Anomalies and Their Trading Costs | RFS 29(1); NBER w20721 | https://www.nber.org/papers/w20721.pdf | full (cost sections) | §1 costs |
| C22 | Frazzini, Israel, Moskowitz (2018) | Trading Costs | SSRN 3229719 | etf.com summary (403) | snippet only | not used |

**Free datasets found by download** (reader C; daily rows as of 2026-11-25; **not used** in the
prototypes):
- `https://cdn.cboe.com/api/global/us_indices/daily_prices/COR3M_History.csv`: 2006-01-03 →
  2026-11-25. Early rows have O=H=L=C.
- `.../COR1M_History.csv`: same range.
- `.../DSPX_History.csv`: 2014-06-19 →. Values before 2023-09-27 are back-tested.
- `.../VIX_History.csv`: 1990-01-02 →.

**Failed requests that are not sources:**
- NBER w22796: wrong paper number.
- The Yale copy of the QMJ paper (ECONNREFUSED).
- NBER w26708, fetched for Dong et al.: it is a different paper (Haddad, Kozak and Santosh,
  "Factor Timing").

### 8.4 Repo documents read (the starting point)

- `docs/quant_landscape_2026-11-17.md`, its prereg and JSON (from branch `silkworm/tsk_4649467490`)
- `docs/quant_candidates_2026-10-25.md` + JSON
- `docs/gross_profitability_momentum_2026-11-18.md` + JSON
- `TRADING_PLAN.md`; `CLAUDE.md`

### 8.5 Data used by the prototypes

| data | source | range used | notes |
|---|---|---|---|
| Daily bars for the 1,500-name pool, plus SPY/IWM/HYG/LQD | trader store `data/bars/daily` (Yahoo/Massive; read with `_dedupe_by_date`) | 2002-06-01 → 2026-10-31 (ranking); holdings 2008-02 → 2026-06 | 4,708 integrity-defect rows screened |
| Survivorship pool | `data/research/survivorship_universe.json` | — | 1,500 names, discovered 2021-26 (residual bias) |
| EDGAR fundamentals: filing dates and values | `data/fundamentals/{eps,ni,revenue,assets,cfo}.parquet` | eps filed 2009-04-15 → 2026-06-08 | filing dates power `eap` / `ear` |
| IWD, IWF (factor regressions; Nov-17 panel) | Yahoo via yfinance, cached `/tmp/quant_landscape` | 2002-06 → 2026-10 | |
| 19 country ETFs, 9 sector SPDRs | Yahoo via yfinance (auto-adjusted), cached `/tmp/quant_landscape/yahoo_*.pkl` | 2002-06-03 → 2026-10-30 | |
| T-bill rate | `data/research/irx_daily.json` | 2002 → 2026 | decimal rate (checked in code) |
| Deployed sleeve series | `data/research/deployed_sleeve_returns.json` (`mom_pit_1`, `trend`) | 2008 → 2026-06-01 | the engine's honest point-in-time runs |
| Prior trial Sharpes (DSR) | `data/research/gauntlet_returns.json` (44); Oct, Nov-17, Nov-18 JSONs (7 + 8 + 4) | 2008-02 → 2026-06 | 63 prior + 8 = 71 trials |

### 8.6 Compute and scripts

- **Machine:** the trading Mac mini, read-only on the store. Scratch venv `/tmp/qvenv` (Python
  3.12 with numpy, pandas, pyarrow, scipy, scikit-learn, yfinance), so the daemon's `.venv` was not
  touched.
- **Run times:** panel ~45 s, features ~15 s, study ~90 s. Nothing ran long enough to need
  detaching.
- **New scripts:** `scripts/quant_landscape2_features.py` and `scripts/quant_landscape2_study.py`.
- **Reused from the 2026-11-17 branch:** `scripts/quant_landscape_panel.py`,
  `scripts/quant_landscape_study.py`.
- **Repo modules:** `trader/data/integrity.py`, `trader/research/overfitting.py` (DSR, PBO),
  `trader/research/portfolio_construction.py` (paired Sharpe test, MaxDD),
  `trader/research/network.py` (ENB).
- **Agents:** three literature-reader agents (web search and fetch) and one independent
  code-review agent.
- **Outputs:**
  - this file;
  - `docs/quant_landscape_2_2026-11-26.json` (every monthly series, statistic, verdict, factor
    selection and ETF holding);
  - `docs/quant_landscape_2_2026-11-26_prereg.md`.
