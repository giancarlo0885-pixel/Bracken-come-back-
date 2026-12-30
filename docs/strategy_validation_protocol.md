# Research validation protocol (heldout_cost_v2)

The capital evidence worker and standalone walk-forward evaluator record a
cost-inclusive historical research screen in the existing run JSON. Earlier
validation runs are preserved but cannot meet the new qualification gate.

* Chronological unique timezone-aware timestamps only; unfinished final bars
  are excluded. Crypto promotion requires contiguous bar cadence.
* The active selective crypto model is evaluated on its supported 5-minute,
  three-bar (15-minute) horizon, not mislabeled daily diffusion forecasts. The
  validation worker bounds the causal history window to 5,000 bars.
* Each decision forecast sees only its history prefix, with inner model
  training/selection performed by the existing predictor. Evaluation uses the
  last half of the history, spaced at least one more than the horizon to avoid
  overlap. The start is aligned to the original forecast schedule, and
  the scoring interval is a whole multiple of the forecast stride.
  Earlier v1 evidence is no longer eligible. This is an online walk-forward simulation, **not** a permanent
  preregistered prospective untouched test set.
* Model price forecasts are calibrated against their stated direction horizon.
  For economics, entry is the next bar's open and exit the horizon bar's close.
  No short selling is inferred. The candidate enters only when probability is
  above 0.5 and predicted move exceeds assumed round-trip cost; otherwise cash.
  Benchmark returns use the same opportunity windows (including abstentions):
  cash, always-long per window, past base rate, previous direction, five-bar
  momentum, and a neutral coin-flip probability. The direction benchmarks
  use the same accepted forecast subset for paired calibration.
* Cost stress assumptions are two percent for crypto and one percent for stocks
  for the complete round trip, covering fee/spread/slippage stress. They are
  **not observed fees, fills, or guaranteed worst-case costs**; actual canonical
  post-cost paper results remain a separate requirement. This screen does not
  tune or relax execution thresholds.
* Missing forecasts reduce coverage, missing price windows fail the screen.
  Minimum 80% coverage, 100 validated samples by default (existing configurable
  floor), 30 simulated trades, positive economics above every baseline, and
  existing accuracy/calibration/Brier thresholds are required. Aggregate raw
  returns are equal-notional per-window return sums, not portfolio CAGR.
* Latest qualifying evidence per symbol only, requiring distinct symbols;
  future-dated, legacy, malformed or absent evidence fails closed. Bounded
  exploratory paper policy remains separate.
* The run stores the history digest, holdout dates, opportunity/trade counts,
  coverage, explicit assumed costs, calibration and benchmark returns. No
  execution authority follows from a synthetic test or historical screen.
* Brain promotion additionally requires 80% exact-cost round-trip coverage of
  observed episodes and 80% calibration sample coverage. Historical incomplete
  fees or identity are not imputed. Existing records remain unchanged.

Use the normal test suite with paper/live flags disabled and a disposable
local database for integration tests. This change does not authorize live
capital, deployment, account mutation, or promotion.
