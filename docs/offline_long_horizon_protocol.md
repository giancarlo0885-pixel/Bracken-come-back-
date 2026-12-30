# Preregistered daily USD crypto research (v1)

Offline, shadow-only. Does not import any execution runtime, call any provider,
write the Oracle database, create orders, promote models, or modify risk gates.
No return is promised. Current macro headlines are context, not historical
inputs (point-in-time vintage macro data were not collected).

Fixed universe: BTC-USD and ETH-USD, daily UTC OHLC, complete common exchange
history Jan 1 2020–Dec 28 2026, no interpolations, gaps or aliases.
Warmup 2020; development Jan 1 2021 open to Dec 30 2023 terminal open;
heldout Jan 1 2024 open to Dec 28 2026 terminal open. Independent cash resets.

## Three candidate equations

For each asset:
`weight = 0.5 * regime * min(1, 0.15 / annualized_vol30)`
where vol is 30-day sample standard deviation of simple daily close returns
times sqrt(365). Nonpositive or missing vol means cash. Candidate regimes:

A: close>SMA200 AND SMA50>SMA200.
B: close>SMA200 AND 90-day close-to-close momentum>0.
C: enter on close above preceding 55 daily highs, exit on close below preceding
20 daily lows, otherwise retain regime. Prior high/low excludes signal bar.

All features available only after the prior daily close; execute at next
open. Rebalance at segment first open and Monday UTC, then hold units. Sleeve
targets at rebalance 0–50%; actual weights may drift between rebalances.
No borrowing, shorting or leverage. Terminal liquidation charged.

Fixed all-in fee+spread+slippage assumptions: 1% one-way base, 2% one-way
stress, applied to actual dollar turnover; solve target weight against NAV
after cost. Cash earns zero. Benchmarks cash zero, fixed 4% annual cash
sensitivity (not historical Treasury return), 50/50 BTC/ETH buy-and-hold,
and weekly plain close>SMA200 trend with 50% per-asset unscaled exposure.
Identical cost and timing. Starting NAV normalized $1.

Day return from pre-rebalance open NAV to next-open NAV, concluding with
terminal exit cost, sample standard deviation annualized sqrt(365), zero-rate
Sharpe, daily mark-to-market drawdown including initial NAV (not intrabar).

Each development candidate must attain ≥80% valid feature coverage, ≥10
new sleeve entries, annualized return greater than fixed 4% cash benchmark,
Sharpe ≥0.75, max daily drawdown ≤25%, Sharpe better than both hold/trend,
positive net return under 2% one-way stress. Choose highest developmental
base net Sharpe among gate passers (lexical tie-break). If no candidate
passes, choose highest Sharpe only as diagnostic. Run heldout only on that
single frozen candidate and preregistered benchmarks. Apply same gates
without adjustment. Diagnostic-only development cannot be rescued by
heldout performance. Even both gate passes only warrant independent
prospective research, never paper/live promotion.

Input manifest must hash normalized local CSV, identify exact symbols,
describe source and retrieval UTC timestamp. CSV date is YYYY-MM-DD UTC
bar-open label, with symbol/open/high/low/close/volume columns. Reject
unclosed future candles, duplicated timestamps, missing days or nonfinite/
invalid OHLC. No internet requests or database connections in runner.

Run:
`python offline_long_horizon_research.py --data daily.csv --manifest manifest.json --output research.json`

Results are historical hypothetical simulations, limited to two crypto
assets, and cannot establish real fill quality, profitability, macro
causality, or real-capital readiness.
