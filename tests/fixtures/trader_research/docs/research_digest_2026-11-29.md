# Trader research digest: what we run, what we tried, what we learned (2026-11-29)

A plain-English summary of every strategy idea trader has investigated, for the owner to read and
judge for himself. It adds no new research and changes nothing live. Every number below is copied
from a committed write-up or its JSON; the source is named beside it. Where two studies measured
the same thing under different conventions, both are given with the convention named.

Charts and the data behind them are rebuilt by `scripts/research_digest.py` (see Sources). Each
book curve is checked against `docs/book_volscale_2026-11-27.json` before it is drawn.

---

## 1. The one-page version

**What is live (paper account, ~$197k as of 2026-11-29).** Two sleeves, both at 1.0x leverage
(`scripts/paper_trade.py` `ALLOCATIONS`; CLAUDE.md "Deployed Book"):

- **75% momentum.** Each month, buy the 15 of 50 large, liquid US stocks that rose most over the
  last six months (skipping the latest month), but only while high-yield bonds are holding up
  against investment-grade bonds (the HYG/LQD "credit gate"). Otherwise sit in cash.
- **25% cross-asset trend.** Hold each of 12 ETFs (US and foreign stocks, bonds, credit, gold,
  commodities, property) while it trades above its 200-day average, in equal weights.

On 18 years of honest backtest (2008-01 → 2026-06) the book earns **9.0% a year at Sharpe 0.56,
worst fall −31.7%**, against SPY's 0.58 and −51.9% on the same engine
(`docs/book_volscale_2026-11-27.json`). On monthly returns the book is 0.54 against SPY's 0.71
(`docs/quant_candidates_2026-10-25.md`). **The book is safer than SPY but not better per unit of
risk, and the momentum sleeve is why** (sleeve Sharpe 0.53 vs trend 0.64,
`docs/residual_bhm_engine_2026-11-18.md`). Live since 2026-07-06 the book is −1.5% against SPY's
−4.4% to 2026-11-25; at this noise level a reliable verdict would need about 31.6 more years
(`scripts/trader_status.py` snapshot, 2026-11-29).

**What was tried.** More than 40 lines of enquiry over six months (43 rows in §3): ~675 single-stock price patterns,
momentum variants, fundamentals (earnings surprises, profitability, value, filing text), options
premium, overnight returns, seasonality, earnings-announcement timing, factor rotation,
machine learning, ETF trend and value, volatility management at three levels, alternative
weightings, sentiment, and supply-chain links. The table in section 3 lists each one.

**What was learned.**

1. **No new return source survived.** Since mid-October, 34 candidates have been tested against
   rules written down first. Only two passed every bar, and they are near-relatives: C1, a
   volatility-managed mix of QQQ, SPY, gold and Treasuries, and C2, a five-sleeve blend on the same
   idea (the write-up names only C1; its JSON marks both as passing). Even C1, added as a 25% third sleeve,
   lifts the book's Sharpe **no more than adding 25% plain SPY does** (+0.115 vs +0.109, p 0.44,
   `docs/quant_candidates_2026-10-25.md`). What C1 buys is a shallower fall.
2. **The real choices are about the momentum sleeve's risk, not about a new strategy.** Its worst
   backtest fall is −38.0%, only **2.0 percentage points** from the 40% kill switch. Three levers
   widen that gap at roughly the same Sharpe: risk-adjusted ranking (7.8pp), scaling the book down
   when SPY is volatile (11.3pp), and BHM residual momentum (12.9pp, not runnable live yet).
3. **Selection without out-of-sample checks is data-mining.** Several "edges" vanished on honest
   data: the original momentum headline was about half hindsight (only 26 of its 50 names were really
   top-50 in 2015), a revenue-surprise "edge" was market beta plus survivorship, and the
   Backtester once silently ignored leverage. Those numbers are retired.

**Waiting on the owner** (live state read 2026-11-29 19:28 PT by `scripts/trader_status.py`):

| decision | what it means | where to read first |
|---|---|---|
| Momentum ranking: raw or risk-adjusted | Rank on return ÷ volatility. Margin 2.0pp → 7.8pp for ~0.4pp/yr less CAGR | §3 rows M1–M3 |
| Arm the durable-peak kill switch | Today the 40% halt measures the fall **since the last weekly restart**, so it can barely fire. Arming makes a halt likelier | §2 "drawdown" |
| Universe file at next restart | The running daemon loaded the **point-in-time** list (decided 2026-11-28); `.env` now says `static`, so the restart scheduled 2026-12-06 08:00 PT would switch back unless `.env` changes | §2 "point-in-time" |
| Drop `--capital 200000` from the papertrade plist | Matters only if a sleeve's saved state is lost and rebuilt | CLAUDE.md "Persisted state" |
| Install the nightly bar-integrity sweep (`com.traderjoe.barcheck`) | The live symbols are already checked; this sweeps all ~9,300 | CLAUDE.md "Bar-store integrity" |
| Optional: a 25% C1 third sleeve | Better-behaved beta, ~22pp from its own halt; not extra Sharpe. Shadow job loaded since 2026-11-17 (CLAUDE.md) | §3 row T1 |
| Optional: buy survivorship-free data (Sharadar, $69/mo) | Turns every single-stock "upper bound" here into an honest number and unlocks untested ideas | §5 |
| Retire the cash-secured-put shadow | Recommended 2026-10-26; unloading the job is the owner's call | §3 row O2 |

---

## 2. Glossary, in plain words

- **CAGR.** The steady yearly growth rate that would turn the start value into the end value.
- **Volatility (vol).** How much returns bounce around, as a yearly percentage. SPY's is ~16%.
- **Sharpe ratio.** Return earned above Treasury bills, divided by volatility. It answers "how much
  am I paid per unit of bumpiness?" SPY scores 0.58 (daily, on the engine) to 0.71 (monthly) over 2008–2026
  depending on the method; 1.0 is very good for a long-only book. Two studies can disagree on the second decimal
  because of method (daily vs monthly, T-bills subtracted or not), so compare Sharpes **within**
  one study.
- **Drawdown (MaxDD).** The worst fall from a previous high to a later low. −38% means a $100 peak
  fell to $62 before recovering.
- **The 40% halt (kill switch).** If a sleeve falls 40% from its peak, it stops placing new orders
  until someone clears it. It freezes; it does not sell. It is **per sleeve**, so the momentum
  sleeve's own drawdown is what matters, not the blended book's. The "margin" is 40% minus the
  sleeve's worst backtest drawdown. Caveat (CLAUDE.md): today the deployed breaker forgets its peak
  at every weekly restart and is checked only when an order is placed, so in practice it measures
  drawdown since Sunday. Every margin in this report assumes the stricter breaker that remembers
  the all-time peak. Arming that stricter breaker is the `DURABLE_PEAK` decision.
- **Point-in-time (PIT) universe.** Choosing the 50 stocks using only trading volume known *at
  the time*. The old static list was picked in 2026 from 2021–26 volume and then applied back to
  2008, which quietly includes stocks that became big *because* they went up. Only 26 of its 50
  names were really top-50 in 2015 (TRADING_PLAN.md, "Universe hindsight audit"). Every number
  in this report is point-in-time unless it says otherwise.
- **Survivorship bias.** Even the point-in-time pool lacks stocks that died before 2021, so every
  single-stock result is somewhat flattered (an upper bound). The 1,500-name pool was discovered
  over 2021–26 (`docs/quant_landscape_2026-11-17.md`, "Measured vs assumed").
- **Engine vs harness.** The *engine* is the real Backtester: daily, every trade, slippage,
  the same code the paper account runs. The *harness* is a faster monthly approximation used to
  screen ideas. The harness reads about 0.15 Sharpe too high (`docs/quant_landscape_2026-11-17.md`),
  so each harness candidate is compared with a baseline built in the same harness, never with
  engine numbers.
- **Pre-registration.** Writing the test and the pass/fail rules into a committed file *before*
  running it, so the rules cannot be bent to fit the result. Every new-idea study since 2026-10-19
  did this; the BHM engine run and the C1 one-sleeve check were follow-up measurements without one.
- **p-value and Bonferroni.** p is the chance of seeing a gain this big by luck alone. Testing
  eight ideas at once means one may look good by luck, so the bar is divided by the number of
  tries (e.g. p < 0.05 / 8 = 0.00625).
- **Alpha t-stat.** How confidently a strategy earns more than its market exposure explains.
  Above ~2 is the usual bar.
- **DSR (Deflated Sharpe Ratio).** "Is the best Sharpe I found real, or the luckiest of the N things
  I tried?" It discounts the winner for the number of trials (here 51–73). Our bar is 95%.
- **PBO (Probability of Backtest Overfitting).** Split history into many halves; how often does the
  in-sample winner land in the bottom half out of sample? 50% means the ranking is a coin flip.
- **Why "+25% SPY" is the control.** Almost anything diversified added beside the weak momentum
  sleeve lifts the book, simply because it holds less momentum. So the fair question is not "does
  the book improve?" but "does it improve **more than if we had just added 25% of the index**?"
  Any candidate that cannot beat that control is not adding skill, only market exposure.
- **Vol-matched SPY.** SPY scaled up or down (with cash) to the same bumpiness as the candidate,
  so returns can be compared at equal risk.
- **Credit gate.** Holds momentum stocks only while high-yield bonds (HYG) are doing at least as
  well as investment-grade bonds (LQD) on a trend basis; credit stress usually leads stock crashes.

---

## 3. Every idea in one table

Verdict key: **LIVE** deployed · **PENDING** awaiting owner · **PASS** cleared its pre-registered
bars · **FAIL** did not · **NULL** no measurable effect · **DROP** tested and dropped (older,
not pre-registered) · **LEAD** worth a further test.
"Sharpe" is in excess of T-bills unless marked rf=0. "eng" = engine, daily; "mo" = harness,
monthly (monthly drawdowns understate daily ones).

### Live and its direct variants (the momentum sleeve's ranking, leverage and universe)

| # | idea, in plain language | why it might work | verdict | headline numbers | one-line reason | source |
|---|---|---|---|---|---|---|
| L1 | **Momentum sleeve**: buy the 15 of 50 liquid stocks that rose most over 6 months | Investors under-react; winners keep winning for months | **LIVE** | eng 2008–26: Sharpe 0.53, CAGR 9.8%, MaxDD −38.0%, margin **2.0pp** | Real but weak; the book's weak link (Sharpe below SPY's) | `docs/residual_bhm_engine_2026-11-18.md` |
| L2 | **Trend sleeve**: hold each of 12 ETFs above its 200-day average | Trends persist; stepping aside in downtrends avoids crashes | **LIVE** | eng: Sharpe 0.64, CAGR 5.8%, MaxDD −10.7%, margin 29.3pp | Dampens the book; does not hedge crashes | same |
| L3 | **The 75/25 book** | Two different premia | **LIVE** | eng: Sharpe 0.561, CAGR 9.0%, MaxDD −31.7%. mo: 0.54 vs SPY 0.71, 60/40 0.72 | Safer than SPY, not better per unit of risk | `docs/book_volscale_2026-11-27.md`, `docs/quant_candidates_2026-10-25.md` |
| L4 | **Credit gate** (HYG/LQD) on momentum | Credit stress precedes equity crashes | **LIVE** | "halves MaxDD, Sharpe flat" | Kept for crash robustness | `docs/quant_candidates_2026-10-25.md` §1 |
| L5 | **Leverage 1.25x** on momentum | More return per dollar | **DROP** (cut to 1.0x 2026-09) | PIT top-50, cached run: MaxDD −46.0% at 1.25x vs −38.3% at 1.0x (CAGR/vol 0.48 vs 0.50) | At 1.25x the sleeve trips its own 40% halt | `data/research/dbd_verified_gated.json` (rows `pit_lev125`, `pit`) |
| L6 | **Static hand-picked 50 names** vs point-in-time | — | **superseded** | 2015→, whole book: static Sharpe 0.84 / −26.2% vs PIT 0.51 / −35.5% (the PIT momentum sleeve alone −38.0%) | The static list's edge was hindsight | TRADING_PLAN.md "How the LIVE sleeve picks its universe" (2026-10-07 re-run) |
| L7 | **Wider universe** (top 200 / 500 / 1,000 instead of 50) | More choice | **DROP** | raw ranking: Sharpe 0.48 / 0.44 / 0.42, MaxDD −43.7% / −57.3% / −63.3% | Extra names are smaller and wilder; return flat, risk doubles | TRADING_PLAN.md "A wider EDGAR universe makes the momentum sleeve WORSE" |
| M1 | **Risk-adjusted ranking**: rank on 6-month return ÷ volatility | Raw ranking secretly picks the most volatile stocks | **PENDING** | eng: Sharpe 0.56, CAGR 9.3%, MaxDD −32.2%, margin **7.8pp**; vs raw +0.03 (p 0.29) | Same Sharpe, 5.8pp more room before the halt; a one-word config change | `docs/residual_bhm_engine_2026-11-18.md` |
| M2 | **BHM residual momentum**: rank on the part of a stock's return the market, size and style factors don't explain | Strips out factor bets, so fewer momentum crashes | **LEAD / not live-ready** | harness P1b +0.22 Sharpe vs raw (p 0.025) but P1a (deployed size) +0.02; eng: Sharpe 0.60, MaxDD −27.1%, margin **12.9pp**; vs risk-adjusted +0.04 (p 0.34) | No Sharpe edge; clearly the most halt margin. Needs ~820 bars and IWD/IWF, which the live runner lacks | `docs/quant_landscape_2026-11-17.md`, `docs/residual_bhm_engine_2026-11-18.md` |
| M3 | **Book-level vol scaling**: shrink both sleeves when SPY's 21-day vol is above its median | Out-of-sample winner in DeMiguel et al. (2024) | **FAIL** (Sharpe); halt lever | Sharpe 0.569 vs 0.561 (+0.008, p 0.44); CAGR 9.0% → 8.1%; momentum margin 2.0 → **11.3pp**; with risk-adj ranking 16.4pp | Cuts return and risk in proportion; buys margin, not Sharpe | `docs/book_volscale_2026-11-27.md` |
| M4 | **Gross profitability tilt** on momentum (filter or co-rank by gross profit ÷ assets) | Profitable firms are under-priced (Novy-Marx 2013) | **FAIL** | filter −0.11 Sharpe (p 0.88); co-rank +0.03 (p 0.30); DSR 0.41–0.63 | Adds nothing inside a momentum selection; a quarter to half of names lack the data | `docs/gross_profitability_momentum_2026-11-18.md` |
| M5 | **Trend band / confirmation** (1% or 2% band, or 3 closes) on the trend sleeve | Fewer whipsaw trades | **NULL** | best ΔSharpe +0.035 (p 0.22); turnover −60–75% | Whipsaw is frequent but cheap; operational tidy-up only | TRADING_PLAN.md (2026-10-19) |
| M6 | **Weighting optimisers** (risk parity, HRP, min-var, vol targets) instead of 75/25 | Balance risk, not dollars | **NULL** | risk parity Sharpe 0.83 vs 0.67 (p 0.06, 15 rows tried); per-sleeve 20% vol target: margin 7.0pp | Gains come from holding less momentum; none significant | TRADING_PLAN.md (2026-10-09) |

### Third-sleeve candidates and premium harvesting

| # | idea | why it might work | verdict | headline numbers | one-line reason | source |
|---|---|---|---|---|---|---|
| T1 | **C1: vol-managed QQQ/SPY/gold/Treasuries** (each sized to a volatility target) | Cutting exposure when vol is high steadies Sharpe (Moreira-Muir 2017) | **PASS** standalone; = SPY as an addition | mo: Sharpe 0.96, CAGR 10.5%, MaxDD −17.6%, alpha t 2.80, DSR 96%. +25% to book: +0.115 vs +SPY's +0.109 (p 0.44). eng one-sleeve: Sharpe 0.96, −17.6% (22.4pp) | Better-behaved beta, not a new return source. Must run as one sleeve: run as four, the gold leg alone drew −40.4% (TRADING_PLAN.md, 2026-10-26 engine run; −39.5% in the 2026-11-15 re-run), i.e. at its own halt | `docs/quant_candidates_2026-10-25.md`, `docs/c1_one_sleeve_verify_2026-11-15.json` |
| T2 | **Five-sleeve blend** (C2) | Blend comparable premia rather than pick one | **PASS** (all five rules, per the JSON); = SPY as addition | mo: Sharpe 0.99, MaxDD −18.2%; +25% to book +0.110 | Same story as C1; shadowed since 2026-06-02 | `docs/quant_candidates_2026-10-25.md` |
| O1 | **Put-writing** (CBOE ^PUT, real option prices) | Option buyers overpay for crash insurance | **FAIL** | 2008–26 mo: Sharpe 0.55, alpha t −0.52; 1996–2007: alpha t 2.05 | Premium was real before 2008, gone since | `docs/quant_candidates_2026-10-25.md` |
| O2 | **Cash-secured-put shadow** (live data, no capital) | Same premium, live | **retire (recommended)** | +7.8% annualised on collateral vs ^PUT +19.6%, T-bills +4.0%; ~2 independent months | Too little data; ^PUT history already answers it | `docs/shadow_options_verdict_2026-10-26.md` |
| O3 | **Overnight-only SPY/QQQ** | Much of the equity premium accrues overnight | **FAIL** | net of 1bp/side: Sharpe 0.15 / 0.50; QQQ beats QQQ only below 0.2bp/side | Costs eat it | `docs/quant_candidates_2026-10-25.md` |
| O4 | **Options overlays** (collars, protective puts, BSM-priced) | Insurance | **DROP** | collar Sharpe 1.25 → 0.82 once skew is priced | Artifacts of synthetic pricing. Covered calls (0.93 → 1.04 on BSM) were never tested on real prices: see §5 | `docs/quant_landscape_2026-11-17.md` rows 11–13 |

### Quant landscape 1 (2026-11-17), pre-registered, monthly harness

| # | idea | why it might work | verdict | headline numbers | one-line reason | source |
|---|---|---|---|---|---|---|
| Q-P2 | **Quality + value + low-vol composite** (P2a with momentum, P2b without) | Profitable, cheap, calm firms are mispriced | **FAIL** (strongest equity lead) | P2b Sharpe 1.03 vs SPY 0.96 (same window), alpha t 1.42; vs +SPY +0.031 (p 0.13) | No alpha at t > 2; no better than adding SPY | `docs/quant_landscape_2026-11-17.md` |
| Q-ROA | **Profitability (ROA) alone** (post-hoc) | as above | **LEAD → tested as M4, failed** | Sharpe 0.91, alpha t 2.46 (borderline after 7 looks) | Did not carry into the momentum sleeve | same |
| Q-ML | **Machine learning** (gradient boosting, ridge) on price + fundamental features | Non-linear combinations | **FAIL** | Sharpe 0.54 / 0.47 vs comparator 0.62; forecast IC 0.010 (t 1.2) | Features carry almost no information in large caps | same |
| Q-TS | **ETF trend long/short** (12-month, or 1/3/12-month) | Crisis insurance (managed futures) | **FAIL** as return | Sharpe 0.21 / 0.25; as 25%: book MaxDD −16.0% / −18.0% (T-bills: −20.3%) | ~0 return after 2018; a little insurance beyond cash | same |

### Quant landscape 2 (2026-11-26) and the 8-K follow-up, pre-registered, monthly harness

| # | idea | why it might work | verdict | headline numbers | one-line reason | source |
|---|---|---|---|---|---|---|
| Q1 | **Same-calendar-month seasonality** | Recurring seasonal flows | **FAIL** | Sharpe 0.68 vs EW 0.62 (+0.06, p 0.25); holdout −0.40 | Dead after publication | `docs/quant_landscape_2_2026-11-26.md` |
| Q2 | **Earnings-announcement premium**: hold stocks about to report | Announcers carry news risk; paid ~61bp/mo 1973–2004 | **FAIL → closed** | filing-date proxy −0.14 (p 0.97); real 8-K dates: −0.08 (p 0.83) and +0.00 (p 0.50); with perfect foresight +0.05%/mo (t 0.34) | The premium is not there to trade in large caps after 2018 | `docs/quant_landscape_2_2026-11-26.md`, `docs/eap_8k_2026-11-27.md` |
| Q3 | **Factor momentum**: hold the factors that did well last year | Factor returns persist | **FAIL** | −0.04 / −0.01 vs holding all seven factors | Spanned by plain momentum | `docs/quant_landscape_2_2026-11-26.md` |
| Q4 | **Value + momentum on country / sector ETFs** | Works across asset classes (AMP 2013) | **FAIL** | countries 0.00, sectors −0.09 vs equal weight; sectors as 25%: book MaxDD −19.0% | Drawdown help only, post-hoc | same |
| Q5 | **Announcement-return momentum** | Under-reaction to earnings news | **FAIL** | −0.05 vs raw momentum (p 0.79) | Nothing above small caps | same |

### Older studies (before pre-registration; summarised in `docs/quant_candidates_2026-10-25.md` §1 from TRADING_PLAN.md)

| # | idea | verdict | headline numbers (as summarised there) | one-line reason |
|---|---|---|---|---|
| H1 | ~675 single-stock price patterns (RSI, breakouts, exits, sizing) | **DROP** | ~0.4 Sharpe ceiling, DSR 60–62%, PBO 57% | Mined out; the winners are selection luck |
| H2 | Market-neutral stock selection (long winners, short losers) | **DROP** | 0.32, second-worst of 44 | No selection alpha once market exposure is removed |
| H3 | Short-term reversal | **DROP** | 0.49, flips sign by regime | Unstable |
| H4 | Low-volatility stocks | **DROP** | long-only 0.83 = its beta (landscape 1 gives 0.82, rf=0) | Just less market exposure |
| H5 | Pairs / stat-arb (20 large-cap pairs) | **DROP** | 0.1%/yr after 4,083 trades | Costs and decay |
| H6 | Sector rotation, dual momentum | **DROP** | below SPY | — |
| H7 | Turn-of-month seasonality | **DROP** | 0.34 in the gauntlet | Dilutes blends |
| H8 | Earnings / revenue surprise (EDGAR SUE), long-short | **DROP** | Sharpe 0.16 / −0.20 | The earlier "+0.10 IC edge" was beta + survivorship |
| H9 | Fundamental level factors (value, ROA, accruals) | **DROP** | IC ≤ +0.026; after the 2026-11 data fix, earnings yield +0.027 (t 1.6) (that re-run: CLAUDE.md and the landscape-1 update note) | None clears t > 2 |
| H10 | 10-K text change ("Lazy Prices") | **DROP** | IC −0.001 in the liquid universe | Effect, if any, is in micro-caps |
| H11 | Supply-chain links, cross-stock lead-lag | **DROP** | contemporaneous only | Already priced in |
| H12 | Six alternative risk signals (VIX, VRP, credit, trend, correlation, ensembles) | **DROP** | none beats realised volatility | The simplest risk signal wins |
| H13 | Volatility management (SPY/QQQ/gold, de-risk only) | **kept as a tool** | +0.1–0.2 Sharpe over buy-and-hold | The one robust lever; became C1 |
| H14 | Sentiment (StockTwits, news keywords, guidance) | **NULL, still collecting** | StockTwits 1-day IC +0.007 (t 0.47); news +0.001 | Forward-only; rules out \|IC\| > ~0.03 at one day |
| H15 | Residual momentum, regime switch, PEAD gate, FOMC drift (first pass) | **DROP** | all null (`docs/DEEP_DIVE.md`) | Residual momentum was later re-tested properly (M2) |

---

## 4. Charts

The three line charts are backtests on the engine, 2008-01 → 2026-06, point-in-time 50-name
universe, slippage modelled; the scatter also carries monthly-harness prototypes (some on a
200-name universe). The book curves are exactly the runs behind `docs/book_volscale_2026-11-27.md`
(each book curve's CAGR, vol, Sharpe and MaxDD reproduce that JSON to 1e-9; the SPY line's Sharpe
and MaxDD match its SPY sleeve there). Hover any line or dot in
the HTML version for values and sources.

![Growth of $1](research_digest_2026-11-29/equity.png)

Growth of $1. SPY ends highest (7.33x) because it is fully invested in stocks; the books hold cash
when the credit gate or the trend rule says so. Among the four books drawn, adding 25% C1 ends highest (5.08x) and the vol-scaled book lowest
(4.18x); the live book ends at 4.88x. (Not drawn: +25% SPY ends at 5.49x, risk-adjusted plus vol
scaling at 4.03x.) Read the shape, not the last
point: in this backtest the live book went from 3.28x to 4.88x between 2026-04-01 and 2026-06-01
(`docs/research_digest_2026-11-29.json`).

![Book drawdown](research_digest_2026-11-29/drawdown.png)

Every candidate book falls less than the live book in 2022 (worst −31.7%), and all fall far less
than SPY in 2008–09 (−51.9%).

![Sleeve drawdown vs the 40% halt](research_digest_2026-11-29/sleeve_halt.png)

The halt is per sleeve, so this is the chart that matters for the kill switch. The live momentum
sleeve's 2022 low (−38.0%) is the closest any line gets to the red line. Risk-adjusted ranking
(−32.2%) and vol scaling (−28.7%) both pull it back; C1's own worst is −17.6%.

![Sharpe vs halt margin](research_digest_2026-11-29/scatter.png)

Every arm with both a Sharpe and a drawdown in the sources (46 dots). Up is better return per unit
of risk; right is more room before the halt. Two things stand out. Among the engine-tested momentum and
book variants (orange), none sits far above the live dots; the moves that help go **right** (more
margin), not up. The orange dot that is far higher is C1 as its own sleeve (0.96), which as an
addition to the book does no better than SPY.
The monthly prototypes (green) look better than the engine arms because the harness reads ~0.15
Sharpe high and monthly drawdowns understate daily ones; compare within a colour. "+25% SPY" sits
left of the line because its own SPY sleeve would fall 51.9% and trip a 40% halt.

**Table view of the chart data.** The full list of the 46 scatter points (label, study, Sharpe,
MaxDD, margin, verdict, source) is in `docs/research_digest_2026-11-29.json` under `scatter`, and
in the HTML version's expandable table.

---

## 5. What would make us revisit each idea, and what is untested

### Revisit triggers

| idea | revisit if… |
|---|---|
| Risk-adjusted ranking (M1) | Nothing new needed; it is a decision. The risk-adjusted shadow (`com.traderjoe.shadowmom`, provided, not loaded) would add live evidence |
| BHM residual momentum (M2) | The runner is given ~820 bars of history and IWD/IWF are added to the data job, then a shadow period confirms the margin |
| Book vol scaling (M3) | The owner wants more halt margin than the ranking switch gives (16.4pp combined with risk-adjusted ranking) and accepts ~0.9pp/yr less CAGR |
| C1 third sleeve (T1) | Six months of shadow show its live vol, drawdown and tracking match the backtest; the decision is "safer beta", not "more Sharpe" |
| Quality / profitability (Q-P2, Q-ROA, M4) | Survivorship-free fundamentals (Sharadar) are bought; then test as a **standalone** engine sleeve, pre-registered |
| Put-write / CSP (O1, O2) | Option premia widen again (e.g. VIX persistently far above realised vol) — the 1996–2007 premium was real |
| Overnight drift (O3) | Execution at under 0.2bp per side becomes possible (it is not at retail) |
| ETF trend long/short (Q-TS) | Crisis insurance becomes an explicit goal; it buys ~2–4pp of drawdown beyond cash |
| Sector value+momentum (Q4) | Same: a defensive sleeve is wanted (book MaxDD −19.0%), tested pre-registered |
| Earnings-announcement premium (Q2) | Not on this universe: even perfect foresight of who reports earned +0.05%/mo (t 0.34). Only a different universe or cost structure would justify a re-test |
| Sentiment (H14) | The 20-day horizon accumulates enough independent windows (four at the 2026-10-25 re-score); the collectors keep running at no cost |
| Wider universe (L7) | Only with risk-adjusted ranking and a fixed-fraction hold count, not a fixed 15 |
| Weighting optimisers (M6) | A third sleeve is added; weighting three sleeves is a new question |
| Trend band (M5) | Trade count or alert noise becomes a problem in itself (a 1% band cuts fills ~60%) |
| Price patterns, pairs, reversal, ML, seasonality, factor momentum | Not without genuinely new data; re-testing would be mining |

### Ideas not yet tested (from the two landscape maps)

| idea | why it might work | what blocks it | source |
|---|---|---|---|
| Net share issuance / buybacks | Firms issue when expensive, buy back when cheap; one of the more robust anomalies | Needs shares-outstanding history (EDGAR, slow; or Sharadar) | `docs/quant_landscape_2026-11-17.md` row 5 |
| Honest value (book-to-market) | Classic value premium | Needs book equity and survivorship-free prices (Sharadar) | same, row 6 |
| Industry momentum | Slow news diffusion within industries | Needs industry labels (EDGAR SIC, free) | same, row 9 |
| Implied correlation (Cboe COR1M/COR3M) as a market gate | The correlation risk premium predicts market returns | Free data from 2006; in-sample evidence only | `docs/quant_landscape_2_2026-11-26.md` row 3 |
| Days-to-cover (short interest) as an exclusion filter | Short sellers are informed | Free FINRA history is only ~5 years: forward shadow only | same, row 4 |
| Covered calls on real prices (^BXM) | Variance premium | Free on Yahoo; small effort | `docs/quant_landscape_2026-11-17.md` row 11 |
| Currency / bond / commodity carry | Compensation for crash risk | Needs futures curves and permissions | same, row 15 |
| Index add/delete effects | Forced index-fund buying | Needs constituent history (Norgate, $630/yr); effect largely gone | same, row 17 |
| Profitability as its own engine sleeve | The strongest equity lead in three studies | Best done after a data purchase | `docs/gross_profitability_momentum_2026-11-18.md` |

**The data purchase that unlocks most of this:** Sharadar full history (personal, $69/mo or ~$499/yr,
prices checked 2026-11-17): survivorship-free prices including delisted names, plus point-in-time
fundamentals with gross profit and shares outstanding (`docs/quant_landscape_2026-11-17.md`,
"Data worth buying").

---

## 6. Sources and resources

Every file below was read for this digest. Nothing was recalled from memory; no external source
was fetched.

**Write-ups (`docs/`)**
- `quant_candidates_2026-10-25.md` + `.json` — put-write, overnight, C1/C2 vs +SPY, sentiment re-score, summary of all earlier families (§1)
- `quant_landscape_2026-11-17.md` + `.json` + `_prereg.md` — 27-family map; P1 BHM, P2 quality/value, P3 ML, P4 ETF trend L/S; monthly series used for the scatter
- `quant_landscape_2_2026-11-26.md` + `.json` + `_prereg.md` — sourced literature survey; Q1–Q5
- `eap_8k_2026-11-27.md` + `.json` + `_prereg.md` — earnings premium on 8-K release dates
- `gross_profitability_momentum_2026-11-18.md` + `.json` + `_prereg.md` — GP/A tilt on momentum
- `residual_bhm_engine_2026-11-18.md` + `.json` — BHM vs risk-adjusted vs raw on the engine (the source of L1, L2, M1, M2)
- `book_volscale_2026-11-27.md` + `.json` + `_prereg_2026-11-27.md` — book vol scaling, +25% SPY and +25% C1 controls (the source of every chart curve)
- `c1_one_sleeve_verify_2026-11-15.json` — C1 as one allocation
- `shadow_options_verdict_2026-10-26.md` — CSP shadow scorecard
- `signal_scoreboard_2026-09-29.md` — first sentiment score
- `DEEP_DIVE.md` — first-pass residual momentum and regime tests

**Plan and configuration**
- `TRADING_PLAN.md` — sections "Universe hindsight audit", "Costs, walk-forward selection, and the leverage frontier", "Wider universe and small-cap suppliers", "How the LIVE sleeve picks its universe", "Sleeve weighting by optimiser", "The trend sleeve's bare SMA crossing whipsaws", "Book-level market-vol scaling"
- `CLAUDE.md` — "Deployed Book" (allocations, kill switch, durable peak, persisted state)
- `scripts/paper_trade.py` `ALLOCATIONS` — the live configuration

**Data files read (gitignored, on the trading host)**
- `data/research/book_volscale_cache/*.json` — daily engine curves behind the charts
- `data/research/dbd_verified_gated.json` — `scripts/deployed_book_decision.py` cache (rows `pit`, `pit_lev125`, `pit_riskadj`, `pit_riskadj_lev125`; "Sharpe" there is CAGR/vol; one engine fix stale: `pit` reads −38.3% there, −38.0% on current main)
- `scripts/trader_status.py` read-only snapshot, 2026-11-29 19:28 PT — owner decisions and live performance (copied into `docs/research_digest_2026-11-29.json` under `status_snapshot`)

**Rebuild**

```bash
PYTHONPATH=. .venv/bin/python3 scripts/trader_status.py > /tmp/digest_status.json   # optional
PYTHONPATH=. .venv/bin/python3 scripts/research_digest.py build --status /tmp/digest_status.json
python3 scripts/research_digest.py render     # SVGs + docs/research_digest_2026-11-29.html
# PNGs: snapshot each docs/research_digest_2026-11-29/<chart>.html at 960x560 (Silkworm's bin/websnap.swift)
```

Chart colours follow the dataviz skill's reference palette; its validator passes the four line
colours (adjacent pairs) and the three scatter colours (all pairs) in light mode, with a contrast
warning for green and yellow that the legends and the table view relieve.
