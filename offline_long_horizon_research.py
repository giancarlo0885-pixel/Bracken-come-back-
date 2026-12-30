"""Fixed, offline, SHADOW-ONLY research. Never imported by execution workers.

This module consumes local, hash-checked daily USD OHLC files and writes a
research report. It does not import an Oracle worker, database, broker, network
client, or execution policy and cannot place or approve a trade.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

PROTOCOL = "daily_usd_trend_shadow_v1"
SYMBOLS = ("BTC-USD", "ETH-USD")
CANDIDATES = ("A_dual_sma_vol", "B_momentum_vol", "C_breakout_vol")
BENCHMARKS = ("cash_zero", "cash_fixed_4pct", "buy_hold", "plain_trend")
START_DATA = "2020-01-01"
DEV = ("2021-01-01", "2023-12-30")
HOLDOUT = ("2024-01-01", "2026-12-28")
BASE_COST = .01
STRESS_COST = .02
TARGET_VOL = .15
DAYS = 365
MIN_COVERAGE = .80
MIN_ENTRIES = 10
MIN_SHARPE = .75
MAX_DRAWDOWN = .25
CASH_HURDLE = .04


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_input(data_path: Path, manifest_path: Path) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    manifest = json.loads(manifest_path.read_text())
    digest = file_digest(data_path)
    if manifest.get("normalized_sha256") != digest:
        raise ValueError("normalized data hash does not match manifest")
    if set(manifest.get("symbols", [])) != set(SYMBOLS):
        raise ValueError("manifest must identify exactly BTC-USD and ETH-USD")
    if not manifest.get("source") or not manifest.get("sources"):
        raise ValueError("source provenance is needed")
    fetched = pd.Timestamp(manifest["retrieved_at"])
    if fetched.tzinfo is None or fetched > pd.Timestamp.now(tz="UTC"):
        raise ValueError("invalid source retrieval UTC timestamp")
    raw = pd.read_csv(data_path)
    required = {"date", "symbol", "open", "high", "low", "close", "volume"}
    if not required.issubset(raw.columns):
        raise ValueError("required date,symbol,open,high,low,close,volume columns missing")
    if not raw["date"].astype(str).str.fullmatch(r"\d{4}-\d{2}-\d{2}").all():
        raise ValueError("dates must be YYYY-MM-DD UTC opens")
    raw["date"] = pd.to_datetime(raw["date"], utc=True, format="%Y-%m-%d")
    if set(raw["symbol"]) != set(SYMBOLS) or raw.duplicated(["symbol", "date"]).any():
        raise ValueError("wrong symbols or duplicate daily bars")
    if (raw["date"] + pd.Timedelta(days=1) > fetched).any():
        raise ValueError("source contained unfinished or future bar")
    dates = pd.date_range(START_DATA, HOLDOUT[1], freq="D", tz="UTC")
    frames = {}
    for symbol in SYMBOLS:
        frame = raw.loc[raw["symbol"] == symbol].set_index("date").sort_index()
        # No interpolation, synthetic bars, asset aliases or truncating through gaps.
        if not frame.index.equals(dates):
            raise ValueError(f"{symbol}: exact daily warmup and test range required")
        frame = frame[["open", "high", "low", "close", "volume"]].apply(pd.to_numeric, errors="raise")
        values = frame.to_numpy()
        if not np.isfinite(values).all() or (frame[["open", "high", "low", "close"]] <= 0).any().any() or (frame["volume"] < 0).any():
            raise ValueError(f"{symbol}: invalid OHLCV")
        if (frame["high"] < frame[["open", "low", "close"]].max(axis=1)).any() or (frame["low"] > frame[["open", "high", "close"]].min(axis=1)).any():
            raise ValueError(f"{symbol}: inconsistent OHLC")
        frames[symbol] = frame
    return frames, {**manifest, "normalized_sha256": digest, "manifest_sha256": file_digest(manifest_path)}


def feature_weights(frame: pd.DataFrame, candidate: str) -> pd.Series:
    """Weights available at next open, using only completed prior UTC candles."""
    close = frame["close"]
    sma200 = close.rolling(200, min_periods=200).mean()
    sma50 = close.rolling(50, min_periods=50).mean()
    vol = close.pct_change(fill_method=None).rolling(30, min_periods=30).std(ddof=1) * math.sqrt(DAYS)
    scale = (TARGET_VOL / vol.where(vol > 0)).clip(upper=1)
    if candidate == CANDIDATES[0]:
        zone = ((close > sma200) & (sma50 > sma200)).where(sma200.notna() & sma50.notna())
    elif candidate == CANDIDATES[1]:
        momentum = close / close.shift(90) - 1
        zone = ((close > sma200) & (momentum > 0)).where(sma200.notna() & momentum.notna())
    elif candidate == CANDIDATES[2]:
        upper = frame["high"].shift(1).rolling(55, min_periods=55).max()
        lower = frame["low"].shift(1).rolling(20, min_periods=20).min()
        state = False
        regimes = []
        for price, high, low in zip(close, upper, lower):
            if pd.isna(high) or pd.isna(low):
                regimes.append(np.nan)
                continue
            if price > high:
                state = True
            elif price < low:
                state = False
            regimes.append(float(state))
        zone = pd.Series(regimes, index=frame.index)
    elif candidate == "plain_trend":
        zone = (close > sma200).where(sma200.notna())
        return (.5 * zone.astype(float)).shift(1)
    else:
        raise ValueError("unregistered candidate")
    return (.5 * zone.astype(float) * scale).shift(1)


def rebalance(holdings: np.ndarray, weights: np.ndarray, wealth: float, cost: float) -> tuple[np.ndarray, float, float, float]:
    """Self-financing post-cost weight solution, in dollars at the same open.

    wealth_after = wealth_before - cost * sum(abs(target - current)).
    Bisection avoids spending the fee twice or generating negative cash.
    """
    if not (0 <= cost < 1 and math.isfinite(wealth) and wealth > 0
            and np.isfinite(holdings).all() and (holdings >= 0).all()
            and np.isfinite(weights).all() and (weights >= 0).all() and weights.sum() <= 1 + 1e-12
            and holdings.sum() <= wealth + 1e-10):
        raise ValueError("invalid long-only rebalance")
    lo, hi = 0.0, wealth
    for _ in range(80):
        mid = (lo + hi) / 2
        if mid + cost * np.abs(weights * mid - holdings).sum() > wealth:
            hi = mid
        else:
            lo = mid
    after = (lo + hi) / 2
    target = weights * after
    traded = float(np.abs(target - holdings).sum())
    fees = cost * traded
    cash = after - float(target.sum())
    if cash < -1e-10 or not math.isclose(wealth, float(target.sum()) + cash + fees, rel_tol=1e-10, abs_tol=1e-10):
        raise ValueError("self-financing balance did not reconcile")
    return target, max(0, cash), traded, fees


def simulate(frames: dict[str, pd.DataFrame], strategy: str, bounds: tuple[str, str], cost: float) -> dict[str, Any]:
    first, terminal = (pd.Timestamp(x, tz="UTC") for x in bounds)
    calendar = pd.date_range(first, terminal, freq="D")
    if any(not calendar.isin(frames[s].index).all() for s in SYMBOLS):
        raise ValueError("missing segment bars")
    opens = np.column_stack([frames[s].loc[calendar, "open"].to_numpy() for s in SYMBOLS])
    fixed = strategy in {"cash_zero", "cash_fixed_4pct", "buy_hold"}
    weights = None if fixed else np.column_stack([feature_weights(frames[s], strategy).loc[calendar].to_numpy() for s in SYMBOLS])
    coverage = 1.0 if fixed else float(np.isfinite(weights[:-1]).sum() / weights[:-1].size)
    units = np.zeros(len(SYMBOLS))
    cash = 1.0
    previous = 1.0
    equity = [1.0]
    daily_returns, exposures = [], []
    turnover, fees, traded, entries = 0.0, 0.0, 0.0, 0
    for i in range(len(calendar) - 1):
        holding_value = units * opens[i]
        before = float(holding_value.sum() + cash)
        if not math.isclose(before, previous, rel_tol=1e-10, abs_tol=1e-10):
            raise ValueError("marking continuity failure")
        if strategy == "buy_hold" and i == 0:
            target_w = np.full(len(SYMBOLS), .5)
        elif not fixed and (i == 0 or calendar[i].weekday() == 0):
            target_w = np.where(np.isfinite(weights[i]), weights[i], 0.0)
        else:
            target_w = None
        if target_w is not None:
            target, cash, dollars, fee = rebalance(holding_value, target_w, before, cost)
            entries += int(((units <= 1e-14) & (target > 1e-14)).sum())
            units = target / opens[i]
            traded += dollars
            turnover += dollars / before
            fees += fee
        post_value = float((units * opens[i]).sum())
        exposures.append(post_value / (post_value + cash))
        if strategy == "cash_fixed_4pct":
            cash *= (1 + CASH_HURDLE) ** (1 / DAYS)
        after = float((units * opens[i + 1]).sum() + cash)
        if i == len(calendar) - 2:
            terminal_trade = float((units * opens[i + 1]).sum())
            terminal_fee = terminal_trade * cost
            turnover += terminal_trade / after
            fees += terminal_fee
            traded += terminal_trade
            after -= terminal_fee
        daily_returns.append(after / before - 1)
        equity.append(after)
        previous = after
    values = np.asarray(equity)
    returns = np.asarray(daily_returns)
    sd = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    sharpe = float(returns.mean() / sd * math.sqrt(DAYS)) if sd > 1e-12 else 0.0
    return {
        "strategy": strategy, "segment": list(bounds), "days": len(returns),
        "coverage": coverage, "entry_transitions": entries,
        "cost_one_way": cost, "terminal_nav": float(values[-1]),
        "net_total_return": float(values[-1] - 1),
        "annualized_return": float(values[-1] ** (DAYS / len(returns)) - 1),
        "annualized_volatility": sd * math.sqrt(DAYS),
        "sharpe_zero_rate": sharpe,
        "max_daily_drawdown": float(np.max(1 - values / np.maximum.accumulate(values))),
        "mean_open_exposure": float(np.mean(exposures)),
        "turnover_sum_nav": turnover, "fees_per_starting_nav": fees,
        "traded_per_starting_nav": traded,
        "equity_digest": hashlib.sha256(values.astype("<f8").tobytes()).hexdigest(),
    }


def assess(base: dict, stress: dict, benchmarks: dict[str, dict]) -> dict[str, Any]:
    checks = {
        "coverage": base["coverage"] >= MIN_COVERAGE,
        "minimum_entries": base["entry_transitions"] >= MIN_ENTRIES,
        "beats_fixed_cash_hurdle": base["annualized_return"] > benchmarks["cash_fixed_4pct"]["annualized_return"],
        "risk_adjusted": base["sharpe_zero_rate"] >= MIN_SHARPE,
        "drawdown": base["max_daily_drawdown"] <= MAX_DRAWDOWN,
        "beats_hold_and_trend_sharpe": base["sharpe_zero_rate"] > max(benchmarks[k]["sharpe_zero_rate"] for k in ("buy_hold", "plain_trend")),
        "stress_positive": stress["net_total_return"] > 0,
    }
    return {"passed": all(checks.values()), "checks": checks}


def run_study(frames: dict[str, pd.DataFrame], provenance: dict[str, Any]) -> dict[str, Any]:
    def evaluate(strategy: str, bounds: tuple[str, str]) -> dict:
        return {"base": simulate(frames, strategy, bounds, BASE_COST),
                "stress": simulate(frames, strategy, bounds, STRESS_COST)}
    dev_bench = {b: evaluate(b, DEV) for b in BENCHMARKS}
    development = {c: evaluate(c, DEV) for c in CANDIDATES}
    for c in CANDIDATES:
        development[c]["gate"] = assess(development[c]["base"], development[c]["stress"], {b: x["base"] for b, x in dev_bench.items()})
    passed = [c for c in CANDIDATES if development[c]["gate"]["passed"]]
    # Freeze one development-only candidate. Never choose by holdout performance.
    chosen = sorted(passed or list(CANDIDATES), key=lambda c: (-development[c]["base"]["sharpe_zero_rate"], c))[0]
    hold_bench = {b: evaluate(b, HOLDOUT) for b in BENCHMARKS}
    heldout = evaluate(chosen, HOLDOUT)
    heldout["gate"] = assess(heldout["base"], heldout["stress"], {b: x["base"] for b, x in hold_bench.items()})
    qualified = bool(chosen in passed and heldout["gate"]["passed"])
    return {
        "protocol": PROTOCOL, "mode": "SHADOW_ONLY_OFFLINE", "execution_authority": "NONE",
        "selection_rule": "maximum development net Sharpe among passers, otherwise diagnostic maximum; lexical tie break",
        "selected_candidate": chosen, "development_eligible": chosen in passed,
        "research_gates_passed": qualified,
        "recommendation": "CANDIDATE_FOR_INDEPENDENT_PROSPECTIVE_RESEARCH" if qualified else "NO_QUALIFYING_STRATEGY",
        "provenance": provenance,
        "development": development, "development_benchmarks": dev_bench,
        "heldout_selected_only": heldout, "heldout_benchmarks": hold_bench,
        "cost_assumption": "all-in turnover stress, not a quote or actual fill",
        "limitations": ["Historical replay only; no verified live expectancy",
                        "Idle portfolio cash earns zero; 4% benchmark is fixed sensitivity, not historical yield",
                        "No point-in-time macro features; no intraday drawdown or market impact model",
                        "Two crypto assets; no diversification claim"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.resolve() in {args.data.resolve(), args.manifest.resolve()}:
        parser.error("output cannot overwrite input or provenance")
    try:
        frames, provenance = load_input(args.data, args.manifest)
        report = run_study(frames, provenance)
        args.output.write_text(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
    except (OSError, TypeError, KeyError, ValueError, ArithmeticError) as exc:
        parser.exit(2, f"research refused: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
