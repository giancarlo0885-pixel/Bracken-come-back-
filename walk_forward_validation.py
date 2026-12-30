from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import hashlib
import math
import os
import uuid
from typing import Any

import numpy as np
import pandas as pd

from database import connect, utc_now
from forecast_calibration import evaluate_probability_calibration
from forecasting import forecast_price, interval_minutes


@dataclass(frozen=True)
class WalkForwardResult:
    run_id: str
    model: str
    model_version: str
    symbol: str
    market: str
    asset_class: str
    source_interval: str
    horizon_bars: int
    minimum_history_bars: int
    sample_count: int
    fold_count: int
    metrics: dict[str, Any]
    regime_metrics: dict[str, Any]
    benchmarks: dict[str, Any]
    leakage_checks: dict[str, Any]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _close(history: pd.DataFrame) -> pd.Series:
    if "Close" not in history.columns:
        return pd.Series(dtype=float)
    series = history["Close"]
    if isinstance(series, pd.DataFrame):
        series = series.iloc[:, -1]
    return pd.to_numeric(series, errors="coerce")


def _regime_from_past(close: pd.Series) -> str:
    values = close.dropna()
    if len(values) < 30:
        return "unknown"
    returns = values.pct_change().dropna()
    recent = returns.tail(20)
    context = returns.tail(min(120, len(returns)))
    if recent.empty or context.empty:
        return "unknown"
    recent_vol = _finite(recent.std())
    context_vol = _finite(context.std())
    recent_mean = _finite(recent.mean())
    if context_vol > 0 and recent_vol >= context_vol * 1.5:
        return "high_volatility"
    threshold = max(context_vol * 0.15, 0.0005)
    if recent_mean > threshold:
        return "risk_on"
    if recent_mean < -threshold:
        return "risk_off"
    return "neutral"


def _baseline_probabilities(past_close: pd.Series) -> dict[str, float]:
    values = past_close.dropna()
    returns = values.pct_change().dropna()
    if returns.empty:
        return {"coin_flip": 0.5, "base_rate": 0.5, "previous_direction": 0.5, "momentum_5": 0.5}
    recent_for_rate = returns.tail(min(120, len(returns)))
    base_rate = float((recent_for_rate > 0).mean()) if len(recent_for_rate) else 0.5
    previous_direction = 0.60 if float(returns.iloc[-1]) > 0 else 0.40
    momentum = _finite(values.pct_change(5).iloc[-1]) if len(values) >= 6 else 0.0
    momentum_probability = 0.65 if momentum > 0 else (0.35 if momentum < 0 else 0.5)
    return {
        "coin_flip": 0.5,
        "base_rate": min(0.95, max(0.05, base_rate)),
        "previous_direction": previous_direction,
        "momentum_5": momentum_probability,
    }


def _metric_payload(records: list[dict[str, Any]]) -> dict[str, Any]:
    metrics = evaluate_probability_calibration(records, bins=10)
    return metrics.to_dict()


def _benchmark_payload(records: list[dict[str, Any]], field: str) -> dict[str, Any]:
    converted = [
        {
            "probability_up": item.get(field),
            "realized_move_pct": item.get("realized_move_pct"),
        }
        for item in records
    ]
    return _metric_payload(converted)


VALIDATION_PROTOCOL = "heldout_cost_v3"


def closed_validation_history(history, interval):
    if not isinstance(history.index, pd.DatetimeIndex) or history.index.tz is None:
        raise ValueError("validation needs timezone-aware timestamps")
    if not history.index.is_monotonic_increasing or not history.index.is_unique:
        raise ValueError("validation needs strictly increasing unique timestamps")
    return history.loc[history.index + pd.Timedelta(minutes=interval_minutes(interval)) <= pd.Timestamp.now(tz="UTC")].copy()


def heldout_cost_evidence(history, records, *, minimum_history_bars, horizon_bars, stride, asset_class, source_interval):
    """Research screen, never fills. Fixed last half, non-overlapping labels,
    next-bar entry rather than the decision close, identical periods/costs
    for all benchmarks. Missing bars/forecasts count against coverage."""
    # Match the evaluator's decision lattice: anchor + k*stride.
    # Round the holdout boundary up to the next scheduled decision and
    # skip a whole number of scheduled decisions until labels cannot overlap.
    anchor = minimum_history_bars - 1
    start = max(anchor, len(history) // 2)
    start += (anchor - start) % stride
    step = ((horizon_bars + stride) // stride) * stride
    positions = list(range(start, len(history) - horizon_bars, step))
    by_pos = {}
    duplicate_positions = set()
    for item in records:
        if not isinstance(item, dict) or type(item.get("decision_position")) is not int:
            continue
        pos = item["decision_position"]
        if pos in by_pos:
            duplicate_positions.add(pos)
        by_pos[pos] = item
    invalid_evidence = 0
    trade_count = 0
    costs = 2.0 if asset_class == "crypto" else 1.0
    # Stress assumptions, not historical fee/fill provenance. No cost value
    # can authorize trades; this is a minimum research screen only.
    baselines = ("coin_flip", "base_rate", "previous_direction", "momentum_5")
    returns = {key: [] for key in ("candidate", "cash", "buy_hold", *baselines)}
    eligible = []
    index = history.index
    chronological = isinstance(index, pd.DatetimeIndex) and index.is_monotonic_increasing and index.is_unique and index.tz is not None
    if chronological and asset_class == "crypto":
        cadence = pd.Timedelta(minutes=interval_minutes(source_interval))
        chronological = bool((index.to_series().diff().dropna() == cadence).all())
    if not chronological or "Open" not in history.columns:
        positions = []
    for pos in positions:
        item = by_pos.get(pos)
        price = _finite(history["Open"].iloc[pos+1])
        exit_price = _finite(history["Close"].iloc[pos+horizon_bars])
        if price <= 0 or exit_price <= 0:
            continue
        probability = _finite((item or {}).get("probability_up"), float("nan"))
        predicted = _finite((item or {}).get("predicted_move_pct"), float("nan"))
        decision_price = _finite(history["Close"].iloc[pos])
        baseline = _baseline_probabilities(_close(history).iloc[:pos+1])
        actual_return = (exit_price / decision_price - 1) * 100 if decision_price > 0 else float("nan")
        def same_timestamp(value, expected):
            try:
                stamp = pd.Timestamp(value)
                return stamp.tzinfo is not None and stamp == expected
            except (ValueError, TypeError, OverflowError):
                return False
        def same_number(value, expected):
            return (type(value) in (int,float) and math.isfinite(_finite(value,float("nan")))
                    and math.isclose(float(value),expected,rel_tol=1e-10,abs_tol=1e-10))
        # Calibration and baseline targets must be identical to the causal
        # data actually scored, not arbitrary metadata on supplied records.
        valid = (item is not None and pos not in duplicate_positions
                 and type(item.get("probability_up")) in (int,float)
                 and type(item.get("predicted_move_pct")) in (int,float)
                 and 0 <= probability <= 1 and math.isfinite(predicted)
                 and type(item.get("outcome_position")) is int
                 and item["outcome_position"] == pos+horizon_bars
                 and same_timestamp(item.get("decision_timestamp"),index[pos])
                 and same_timestamp(item.get("outcome_timestamp"),index[pos+horizon_bars])
                 and math.isfinite(actual_return)
                 and same_number(item.get("realized_move_pct"),actual_return)
                 and all(same_number(item.get(f"baseline_{name}"), value) for name,value in baseline.items()))
        if item is not None and not valid:
            invalid_evidence += 1
        move = (exit_price / price - 1) * 100
        traded = valid and probability > .5 and predicted > costs
        trade_count += int(traded)
        candidate = move - costs if traded else 0.0
        returns["candidate"].append(candidate)
        returns["cash"].append(0.0)
        returns["buy_hold"].append(move-costs)
        for name in baselines:
            returns[name].append(move-costs if baseline[name] > .5 else 0.0)
        if valid:
            eligible.append({**item,"realized_move_pct":actual_return,
                             **{f"baseline_{name}":value for name,value in baseline.items()}})
    # Abstention means remain cash, never selectively omit benchmark return.
    # Require complete price coverage; all baseline economics include abstentions.
    coverage = len(eligible) / len(positions) if positions else 0.0
    calibration = _metric_payload(eligible)
    benchmark_calibration = {name: _benchmark_payload(eligible, f"baseline_{name}") for name in baselines}
    sums = {name: math.fsum(values) for name, values in returns.items()}
    trades = trade_count
    min_samples = max(30, int(os.getenv("CAPITAL_MIN_WALK_FORWARD_SAMPLES", "100")))
    brier = calibration.get("brier_score")
    baseline_scores = [m.get("brier_score") for m in benchmark_calibration.values()]
    passed = bool(chronological and invalid_evidence == 0 and len(returns["candidate"]) == len(positions) and coverage >= .8 and len(eligible) >= min_samples and trades >= 30
                  and sums["candidate"] > max(sums[name] for name in sums if name != "candidate")
                  and brier is not None and all(v is not None and brier < v for v in baseline_scores)
                  and _finite(calibration.get("expected_calibration_error"), 1.0) <= float(os.getenv("CAPITAL_MAX_ECE", ".12"))
                  and _finite(calibration.get("brier_skill_score"), -1.0) >= float(os.getenv("CAPITAL_MIN_BRIER_SKILL", ".02"))
                  and _finite(calibration.get("directional_accuracy"), 0.0) >= float(os.getenv("CAPITAL_MIN_DIRECTIONAL_ACCURACY", ".52")))
    identity = hashlib.sha256(pd.util.hash_pandas_object(history[["Open","Close"]], index=True).values.tobytes()).hexdigest() if "Open" in history.columns else ""
    return {"protocol": VALIDATION_PROTOCOL, "passed": passed, "coverage": coverage,
            "eligible": len(eligible), "opportunities": len(positions), "trades": trades,
            "invalid_evidence":invalid_evidence,
            "cost_assumption_pct": costs, "cost_provenance": "stress_assumption_not_fills",
            "net_return_sum_pct": sums, "calibration": calibration,
            "benchmark_calibration": benchmark_calibration,
            "chronological": bool(chronological), "holdout_start": str(index[start]) if start < len(index) else None,
            "holdout_end": str(index[-1]) if len(index) else None,
            "decision_anchor": anchor, "decision_stride": stride, "holdout_step": step,
            "horizon_bars": horizon_bars, "history_digest": identity}


def valid_heldout_evidence(metrics):
    """Verify persisted heldout evidence, not just its caller-supplied pass flag."""
    if not isinstance(metrics, dict):
        return False
    evidence = metrics.get("heldout_cost_evidence")
    if not isinstance(evidence, dict):
        return False
    def finite(v):
        try:
            return type(v) in (int, float) and math.isfinite(v)
        except (ValueError, OverflowError):
            return False
    def integer(v):
        return finite(v) and int(v) == v
    net = evidence.get("net_return_sum_pct")
    if not isinstance(net, dict) or set(net) != {"candidate", "cash", "buy_hold", "coin_flip", "base_rate", "previous_direction", "momentum_5"}:
        return False
    if not all(finite(v) for v in net.values()) or net["cash"] != 0:
        return False
    if net["candidate"] <= max(v for k,v in net.items() if k!="candidate"):
        return False
    eligible, opportunities, trades = (evidence.get(k) for k in ("eligible","opportunities","trades"))
    coverage, cost = (evidence.get(k) for k in ("coverage","cost_assumption_pct"))
    if not integer(evidence.get("invalid_evidence")) or evidence["invalid_evidence"]!=0:
        return False
    if not all(integer(v) for v in (eligible,opportunities,trades)) or not all(finite(v) for v in (coverage,cost)):
        return False
    anchor,stride,step,horizon=(evidence.get(k) for k in ("decision_anchor","decision_stride","holdout_step","horizon_bars"))
    if not all(integer(v) for v in (anchor,stride,step,horizon)) or anchor<0 or stride<=0 or horizon<=0 or step<horizon+1 or step%stride:
        return False
    calibration=evidence.get("calibration")
    benchmarks=evidence.get("benchmark_calibration")
    names={"coin_flip","base_rate","previous_direction","momentum_5"}
    if not isinstance(calibration,dict) or not isinstance(benchmarks,dict) or set(benchmarks)!=names:
        return False
    brier,ece,skill,accuracy=(calibration.get(k) for k in ("brier_score","expected_calibration_error","brier_skill_score","directional_accuracy"))
    if not all(finite(v) for v in (brier,ece,skill,accuracy)) or calibration.get("sample_count")!=eligible:
        return False
    if not (0<=brier<=1 and 0<=ece<=float(os.getenv("CAPITAL_MAX_ECE",".12"))
            and float(os.getenv("CAPITAL_MIN_BRIER_SKILL",".02"))<=skill<=1
            and float(os.getenv("CAPITAL_MIN_DIRECTIONAL_ACCURACY",".52"))<=accuracy<=1):
        return False
    for item in benchmarks.values():
        if not isinstance(item,dict) or not finite(item.get("brier_score")) or item.get("sample_count")!=eligible or not brier<item["brier_score"]<=1:
            return False
    digest=evidence.get("history_digest")
    return (evidence.get("protocol")==VALIDATION_PROTOCOL and evidence.get("passed") is True
            and evidence.get("chronological") is True
            and .8<=coverage<=1 and evidence.get("cost_provenance")=="stress_assumption_not_fills"
            and cost>=1 and eligible>=max(30,int(os.getenv("CAPITAL_MIN_WALK_FORWARD_SAMPLES","100")))
            and 30<=trades<=eligible<=opportunities and abs(coverage-eligible/opportunities)<1e-9
            and isinstance(digest,str) and len(digest)==64 and all(c in "0123456789abcdef" for c in digest))

def bind_heldout_scope(evidence, *, model, model_version, symbol, asset_class, source_interval):
    """Bind the evidence to the exact producer scope; no execution authority."""
    return {**evidence,"scope":{"model":model,"model_version":model_version,
                               "symbol":str(symbol).upper(),"asset_class":asset_class,
                               "source_interval":source_interval}}

def heldout_scope_matches(metrics, *, model, model_version, symbol, now=None,
                          max_age_days=30, created_at=None):
    """Fresh outcomes, correct scope and correct asset-specific cost only."""
    if not valid_heldout_evidence(metrics):
        return False
    evidence=metrics["heldout_cost_evidence"]; scope=evidence.get("scope")
    symbol=str(symbol or "").strip().upper()
    if not isinstance(scope,dict) or not symbol:
        return False
    asset="crypto" if symbol.endswith("-USD") else "stock"
    if (scope.get("model")!=model or scope.get("model_version")!=model_version
            or scope.get("symbol")!=symbol or scope.get("asset_class")!=asset
            or evidence["cost_assumption_pct"]!=(2.0 if asset=="crypto" else 1.0)):
        return False
    try:
        start=pd.Timestamp(evidence["holdout_start"])
        end=pd.Timestamp(evidence["holdout_end"])
        current=pd.Timestamp(now if now is not None else pd.Timestamp.now(tz="UTC"))
        created=pd.Timestamp(created_at) if created_at is not None else current
        interval=scope.get("source_interval")
        if not isinstance(interval,str) or not interval:
            return False
        closed=end+pd.Timedelta(minutes=interval_minutes(interval))
        return (start.tzinfo is not None and end.tzinfo is not None
                and current.tzinfo is not None and created.tzinfo is not None
                and start<end and closed<=created<=current
                and end>=current-pd.Timedelta(days=max_age_days))
    except (KeyError,TypeError,ValueError,OverflowError):
        return False


def unique_scope_symbols(passing):
    """A copied exact source history cannot count as independent symbols."""
    by_digest={}
    for symbol, metrics in passing.items():
        digest=metrics["heldout_cost_evidence"]["history_digest"]
        by_digest.setdefault(digest,[]).append(symbol)
    return {symbols[0] for symbols in by_digest.values() if len(symbols)==1}

def temporal_leakage_probe(
    history: pd.DataFrame,
    *,
    decision_position: int,
    horizon_bars: int = 5,
    source_interval: str = "1d",
    asset_class: str = "stock",
    market: str = "cash",
) -> dict[str, Any]:
    """Adversarially mutate future bars and prove the past forecast is unchanged."""
    if history is None or history.empty or decision_position < 40 or decision_position >= len(history) - 1:
        return {"ok": False, "reason": "insufficient probe data"}
    past = history.iloc[: decision_position + 1].copy()
    original = forecast_price(
        past,
        source_interval=source_interval,
        horizon_bars=horizon_bars,
        asset_class=asset_class,
        market=market,
    )
    if original is None:
        return {"ok": False, "reason": "forecast unavailable for probe"}

    mutated = history.copy(deep=True)
    future_start = decision_position + 1
    for column in ("Open", "High", "Low", "Close"):
        if column in mutated.columns:
            mutated.iloc[future_start:, mutated.columns.get_loc(column)] = (
                pd.to_numeric(mutated.iloc[future_start:][column], errors="coerce").fillna(1.0).to_numpy() * 1000.0 + 12345.0
            )
    mutated_past = mutated.iloc[: decision_position + 1].copy()
    after = forecast_price(
        mutated_past,
        source_interval=source_interval,
        horizon_bars=horizon_bars,
        asset_class=asset_class,
        market=market,
    )
    if after is None:
        return {"ok": False, "reason": "mutated forecast unavailable"}
    fields = ("target_price", "low_price", "high_price", "probability_up", "expected_move_pct", "spot_price")
    differences = {
        field: abs(_finite(getattr(original, field)) - _finite(getattr(after, field)))
        for field in fields
    }
    return {
        "ok": all(value <= 1e-12 for value in differences.values()),
        "decision_position": decision_position,
        "future_start_position": future_start,
        "differences": differences,
    }


def evaluate_forecast_walk_forward(
    symbol: str,
    history: pd.DataFrame,
    *,
    source_interval: str = "1d",
    asset_class: str | None = None,
    market: str | None = None,
    horizon_bars: int = 5,
    minimum_history_bars: int = 60,
    stride: int = 1,
    model: str = "log-return diffusion",
    model_version: str = "v36-timeframe-aware",
    persist: bool = False,
) -> WalkForwardResult:
    """Chronological out-of-sample validation with no shuffled observations.

    Every forecast only receives bars at or before its decision position. The
    realized outcome is then taken strictly from a later bar. Baselines are
    generated from the same past-only window.
    """
    if history is None or history.empty or "Close" not in history.columns:
        raise ValueError("walk-forward validation requires OHLC history with Close")
    horizon_bars = max(1, int(horizon_bars))
    minimum_history_bars = max(40, int(minimum_history_bars))
    stride = max(1, int(stride))
    if len(history) <= minimum_history_bars + horizon_bars:
        raise ValueError("insufficient history for walk-forward validation")

    from forecasting import CRYPTO_CAUSAL_MODEL, CRYPTO_CAUSAL_MODEL_VERSION, FORECAST_MODEL_VERSION
    if (model, model_version) not in {("log-return diffusion", FORECAST_MODEL_VERSION), (CRYPTO_CAUSAL_MODEL, CRYPTO_CAUSAL_MODEL_VERSION)}:
        raise ValueError("unsupported model identity")
    symbol = str(symbol or "").upper().strip()
    asset = str(asset_class or ("crypto" if symbol.endswith("-USD") else "stock")).lower()
    market_name = str(market or ("crypto" if asset == "crypto" else "cash")).lower()
    # Most providers timestamp bar starts. Conservatively omit any bar
    # whose entire interval is not yet elapsed, even for close-labeled history.
    history = closed_validation_history(history, source_interval)
    close = _close(history)
    records: list[dict[str, Any]] = []
    ordering_violations = 0

    for decision_position in range(minimum_history_bars - 1, len(history) - horizon_bars, stride):
        outcome_position = decision_position + horizon_bars
        past = history.iloc[: decision_position + 1].copy()
        forecast = forecast_price(
            past,
            source_interval=source_interval,
            horizon_bars=horizon_bars,
            asset_class=asset,
            market=market_name,
            model=model,
            model_version=model_version,
        )
        if forecast is None or getattr(forecast, "model", None) != model or getattr(forecast, "model_version", None) != model_version:
            continue
        decision_price = _finite(close.iloc[decision_position])
        outcome_price = _finite(close.iloc[outcome_position])
        if decision_price <= 0 or outcome_price <= 0:
            continue
        if outcome_position <= decision_position:
            ordering_violations += 1
            continue
        realized_move_pct = (outcome_price / decision_price - 1.0) * 100.0
        baseline = _baseline_probabilities(close.iloc[: decision_position + 1])
        records.append(
            {
                "decision_position": decision_position,
                "outcome_position": outcome_position,
                "decision_timestamp": str(history.index[decision_position]),
                "outcome_timestamp": str(history.index[outcome_position]),
                "probability_up": float(forecast.probability_up),
                "predicted_move_pct": float(forecast.expected_move_pct),
                "realized_move_pct": realized_move_pct,
                "regime": _regime_from_past(close.iloc[: decision_position + 1]),
                **{f"baseline_{name}": value for name, value in baseline.items()},
            }
        )

    metrics = _metric_payload(records)
    benchmarks = {
        name: _benchmark_payload(records, f"baseline_{name}")
        for name in ("coin_flip", "base_rate", "previous_direction", "momentum_5")
    }
    regime_metrics: dict[str, Any] = {}
    for regime in sorted({str(item.get("regime") or "unknown") for item in records}):
        subset = [item for item in records if item.get("regime") == regime]
        regime_metrics[regime] = _metric_payload(subset)

    probe_position = max(minimum_history_bars, len(history) - horizon_bars - 2)
    probe_position = min(probe_position, len(history) - 2)
    probe = temporal_leakage_probe(
        history,
        decision_position=probe_position,
        horizon_bars=horizon_bars,
        source_interval=source_interval,
        asset_class=asset,
        market=market_name,
    )
    leakage = {
        "strict_ordering": ordering_violations == 0,
        "ordering_violations": ordering_violations,
        "future_mutation_probe": probe,
    }

    sample_count = int(metrics.get("sample_count") or 0)
    min_samples = max(30, int(os.getenv("CAPITAL_MIN_WALK_FORWARD_SAMPLES", "100")))
    max_ece = max(0.0, min(1.0, float(os.getenv("CAPITAL_MAX_ECE", "0.12"))))
    min_brier_skill = float(os.getenv("CAPITAL_MIN_BRIER_SKILL", "0.02"))
    min_accuracy = max(0.0, min(1.0, float(os.getenv("CAPITAL_MIN_DIRECTIONAL_ACCURACY", "0.52"))))
    oracle_brier = metrics.get("brier_score")
    best_baseline_brier = min(
        [float(item["brier_score"]) for item in benchmarks.values() if item.get("brier_score") is not None],
        default=None,
    )
    beats_all_baselines = (
        oracle_brier is not None
        and best_baseline_brier is not None
        and float(oracle_brier) < float(best_baseline_brier)
    )
    regime_counts_ok = all(
        int(item.get("sample_count") or 0) >= 10
        for name, item in regime_metrics.items()
        if name != "unknown"
    ) if regime_metrics else False
    heldout = heldout_cost_evidence(history, records, minimum_history_bars=minimum_history_bars, horizon_bars=horizon_bars, stride=stride, asset_class=asset, source_interval=source_interval)
    heldout = bind_heldout_scope(heldout,model=model,model_version=model_version,symbol=symbol,
                                 asset_class=asset,source_interval=source_interval)
    passed = heldout["passed"] and all(
        [
            sample_count >= min_samples,
            bool(leakage["strict_ordering"]),
            bool(probe.get("ok")),
            metrics.get("expected_calibration_error") is not None and float(metrics["expected_calibration_error"]) <= max_ece,
            metrics.get("brier_skill_score") is not None and float(metrics["brier_skill_score"]) >= min_brier_skill,
            metrics.get("directional_accuracy") is not None and float(metrics["directional_accuracy"]) >= min_accuracy,
            beats_all_baselines,
            regime_counts_ok,
        ]
    )
    status = "PASS" if passed else "INSUFFICIENT_OR_FAILED_EVIDENCE"
    run_id = f"wf:{uuid.uuid4()}"
    result = WalkForwardResult(
        run_id=run_id,
        model=model,
        model_version=model_version,
        symbol=symbol,
        market=market_name,
        asset_class=asset,
        source_interval=source_interval,
        horizon_bars=horizon_bars,
        minimum_history_bars=minimum_history_bars,
        sample_count=sample_count,
        fold_count=max(1, math.ceil(sample_count / 50)) if sample_count else 0,
        metrics={**metrics, "beats_all_baselines": beats_all_baselines, "heldout_cost_evidence": heldout},
        regime_metrics=regime_metrics,
        benchmarks=benchmarks,
        leakage_checks=leakage,
        status=status,
    )
    if persist:
        with connect() as conn:
            conn.execute(
                """
                INSERT INTO walk_forward_validation_runs (
                    run_id, model, model_version, market, asset_class, symbol,
                    source_interval, horizon_bars, minimum_history_bars,
                    sample_count, fold_count, metrics, regime_metrics, benchmarks,
                    leakage_checks, status, created_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s)
                """,
                (
                    result.run_id,
                    result.model,
                    result.model_version,
                    result.market,
                    result.asset_class,
                    result.symbol,
                    result.source_interval,
                    result.horizon_bars,
                    result.minimum_history_bars,
                    result.sample_count,
                    result.fold_count,
                    json.dumps(result.metrics, sort_keys=True, default=str),
                    json.dumps(result.regime_metrics, sort_keys=True, default=str),
                    json.dumps(result.benchmarks, sort_keys=True, default=str),
                    json.dumps(result.leakage_checks, sort_keys=True, default=str),
                    result.status,
                    utc_now(),
                ),
            )
    return result
