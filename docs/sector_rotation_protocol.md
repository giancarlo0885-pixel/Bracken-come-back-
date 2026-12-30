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
