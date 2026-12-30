# Fixed monthly cash-first rotation, shadow only

Preregistered hypothesis, no optimization after seeing scoring. Fixed nine legacy sector funds
XLB XLE XLF XLI XLK XLP XLU XLV XLY and SPY benchmark; XLE always watch-only
because authentic complete as-published energy scarcity/fundamental coverage
is unavailable. No crypto. Adjusted daily OHLC historical total-return proxies,
not real executions or point-in-time vendor vintages; same common SPY session
calendar. Data begins 2008, development 2010-17, historical validation 2018-25
(overlaps previously examined historical data; not a pristine holdout), 2026
diagnostic ending December 29. First segment open starts cash; each terminal
open liquidates, independently resetting each segment.

At prior close require both 126-session and 252-session simple total return
momentum greater than corresponding fixed 4% annual cash sensitivity.
Rank arithmetic mean descending (tie ticker alphabetical), hold max 3 eligible
sectors with each target min(25%, 10% / annualized 63-return sample volatility).
Remaining cash (at least 25% at rebalance), never short or levered. Monthly first
session open plus first segment open; features are shifted one session. Cash
earns zero, compare explicit fixed 4% hurdle (not actual historic yield). Base
0.25% one-way turnover stress 0.5%, self-financing after fees including terminal
liquidation. SPY buy/hold, 75% SPY + 25% cash monthly, equal 8 eligible sectors
75% monthly, flat cash and fixed 4% cash benchmarks.

Development and historical validation price gates: >=80% complete features, >=6
new entries, annualized return >4%, zero-rate Sharpe >=.75, daily drawdown <=25%,
Sharpe better than SPY and 75% SPY, stress positive. 2026 diagnostic applies same
criteria except >=2 entries. This is **price-only research**. No historical
point-in-time fundamental equivalence is claimed; price gates cannot authorize
promotion. No integration into workers, broker, database or production.

Separate current-energy diagnostic `offline_energy_watch.py` accepts local
original EIA archived summary text plus independently verified manifest hashes.
It excludes same-date releases conservatively, uses only newest strictly prior
release no older than 10 calendar days with observation no older than 21,
checks exact EIA archive URL and bytes and parses the explicit commercial crude
excluding SPR comparison with the seasonal five-year average. Ambiguity,
missing/stale evidence, duplicate release, or mismatch fails closed; a below
average reading is only scarcity context and never grants XLE execution.
This text-only helper is not a PDF historian; historical monthly archive
coverage is documented separately. Sector replay excludes XLE regardless.

## Integrity-only follow-up (v2)

The fixed 4,778 exchange dates (2008-01-02–2026-12-29) are pinned in
research_data/xnys_sessions_2008_2026.txt, SHA256
29e073016773d0c3dd2387fee630891daae0a234280b791c509623f2cb8a75f9.
The source data calendar was independently cross-checked against
exchange_calendars 4.13.4 XNYS; no runtime dependency was added. Every
fund must match the exact session list, including exchange special
closures. The three segment open boundaries are fixed exactly:
2010-01-04–2017-12-29 (2013 sessions), 2018-01-02–2025-12-31 (2011),
2026-01-02–2026-12-29 (249). No common-day omissions, synthetic holidays,
or shifted endpoints are accepted. This corrects data integrity, not selection.

Additional reporting includes per-starting-NAV market P&L, actual modeled
cash interest, traded notional and fee reconciliation; market P&L plus
cash interest less fees must equal net result. Max open position and min
open cash (before/after rebalance and next-open mark) are observed drift,
not continuous exposure limits. The sizing rule controls individual sleeve
volatility, not correlated portfolio volatility. Idle cash still earns zero;
fixed 4% cash is an explicit modeled opportunity-cost hurdle, not an
investable historical cash return or credit to idle cash.

EIA diagnostic refuses multiple or cross-sentence crude comparators and
multiple observation dates (even if hashes match supplied original bytes).
Local hashes protect supplied bytes, not independently authenticate the
provider; acquisition provenance remains external, and missing latest
release cannot be inferred from an incomplete archive. Always watch-only.

No strategy score thresholds, selection, rebalance, cost assumptions, or
risk parameters were changed in this audit.
