from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import requests

from database import connect
from v45_flow_shadow import (CANDLE_MINUTES, HORIZON_BARS, LEGACY_MODEL_VERSION,
                             MODEL_NAME, MODEL_VERSION, predict_v45_flow_shadow)
from v45_shadow_governance import evaluate_shadow_predictions


LOG = logging.getLogger("v45-shadow-sampler")
BINANCE_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
SYMBOLS = {"BTC-USD": "BTCUSDT", "ETH-USD": "ETHUSDT"}
INTERVAL = "5m"
INTERVAL_MS = CANDLE_MINUTES * 60_000
TIMING_CONTRACT = "closed_bar_exact_horizon_v2"
BAR_INTERVAL = timedelta(minutes=CANDLE_MINUTES)
HORIZON = BAR_INTERVAL * HORIZON_BARS
HISTORY_BARS = 2200
POLL_SECONDS = max(60, int(os.getenv("V45_SHADOW_POLL_SECONDS", "300")))
ACTIONABLE_MOVE_PCT = 1.25


def ensure_schema() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v45_shadow_predictions (
                id BIGSERIAL PRIMARY KEY,
                symbol TEXT NOT NULL,
                provider_symbol TEXT NOT NULL,
                model TEXT NOT NULL,
                model_version TEXT NOT NULL,
                observed_at TIMESTAMPTZ NOT NULL,
                resolve_at TIMESTAMPTZ NOT NULL,
                spot_price DOUBLE PRECISION NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                probability_up DOUBLE PRECISION,
                realized_price DOUBLE PRECISION,
                realized_up BOOLEAN,
                validation_samples INTEGER,
                validation_accuracy DOUBLE PRECISION,
                validation_brier_skill DOUBLE PRECISION,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ,
                UNIQUE(symbol, model_version, observed_at)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_v45_shadow_resolution
            ON v45_shadow_predictions(model_version, status, resolve_at)
            """
        )


def _fetch_history(provider_symbol: str) -> pd.DataFrame:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - HISTORY_BARS * INTERVAL_MS
    rows: list[list[Any]] = []
    cursor = start_ms
    while cursor < end_ms and len(rows) < HISTORY_BARS:
        response = requests.get(
            BINANCE_KLINES_URL,
            params={
                "symbol": provider_symbol,
                "interval": INTERVAL,
                "startTime": cursor,
                "endTime": end_ms,
                "limit": 1000,
            },
            timeout=15,
        )
        response.raise_for_status()
        batch = response.json()
        if not batch:
            break
        rows.extend(batch)
        next_cursor = int(batch[-1][0]) + INTERVAL_MS
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(batch) < 1000:
            break
    return _closed_history(rows[-HISTORY_BARS:], cutoff_ms=end_ms)


def _closed_history(rows: list[list[Any]], *, cutoff_ms: int) -> pd.DataFrame:
    """Use provider close_time, inclusive millisecond, as an availability boundary.

    The fixed cutoff is captured before any HTTP calls. A forming candle or
    a candle that finishes while pages are fetched is never a feature/outcome.
    """
    frame = pd.DataFrame(
        rows,
        columns=[
            "open_time", "open", "high", "low", "Close", "volume",
            "close_time", "QuoteVolume", "trades", "taker_base",
            "TakerBuyQuoteVolume", "ignore",
        ],
    )
    if frame.empty:
        return frame
    opens = pd.to_numeric(frame["open_time"], errors="coerce")
    closes = pd.to_numeric(frame["close_time"], errors="coerce")
    if (opens.isna().any() or closes.isna().any()
            or not opens.map(math.isfinite).all() or not closes.map(math.isfinite).all()
            or (opens < 0).any() or (opens % INTERVAL_MS != 0).any()
            or (closes != opens + INTERVAL_MS - 1).any()
            or not opens.is_unique or not opens.is_monotonic_increasing):
        raise ValueError("invalid Binance kline timing/identity")
    frame = frame.loc[closes < cutoff_ms].copy()
    # close_time is the final millisecond *inside* the bar; represent
    # availability at the next millisecond (the UTC interval boundary).
    frame.index = pd.to_datetime(closes.loc[frame.index] + 1, unit="ms", utc=True)
    for column in ("Close", "QuoteVolume", "TakerBuyQuoteVolume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame.attrs["timing_contract"] = TIMING_CONTRACT
    frame.attrs["closed_through"] = pd.Timestamp(cutoff_ms, unit="ms", tz="UTC")
    return frame


def _checked_history(history: pd.DataFrame) -> bool:
    """Reject any frame without explicit closed-bar receipt timing."""
    if history.empty or history.attrs.get("timing_contract") != TIMING_CONTRACT:
        return False
    index = history.index
    cutoff = _timestamp(history.attrs.get("closed_through"))
    return (isinstance(index, pd.DatetimeIndex) and index.tz is not None
            and not index.hasnans and index.is_unique and index.is_monotonic_increasing
            and bool((index == index.floor(pd.Timedelta(BAR_INTERVAL))).all())
            and cutoff is not None and index[-1] <= cutoff <= datetime.now(timezone.utc))


def _timestamp(value: Any) -> datetime | None:
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp) or stamp.tzinfo is None:
            return None
        return stamp.to_pydatetime().astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _positive_price(value: Any) -> float | None:
    try:
        if isinstance(value, bool):
            return None
        price = float(value)
        return price if math.isfinite(price) and price > 0.0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _timing_evidence(item: dict[str, Any]) -> bool:
    """Only new version decisions, observed before the next bar, are eligible."""
    payload = item.get("payload")
    if not isinstance(payload, dict) or payload.get("timing_contract") != TIMING_CONTRACT:
        return False
    if payload.get("model_version") != MODEL_VERSION or payload.get("execution_allowed") is not False:
        return False
    anchor = _timestamp(item.get("observed_at"))
    target = _timestamp(item.get("resolve_at"))
    decision = _timestamp(payload.get("decision_available_at"))
    created = _timestamp(item.get("created_at"))
    if any(value is None for value in (anchor, target, decision, created)):
        return False
    return (anchor == _timestamp(payload.get("feature_bar_closed_at"))
            and target == _timestamp(payload.get("target_bar_closed_at"))
            and target == anchor + HORIZON
            and anchor <= decision <= created < anchor + BAR_INTERVAL
            and pd.Timestamp(anchor) == pd.Timestamp(anchor).floor(pd.Timedelta(BAR_INTERVAL))
            and decision < target and created < target)


def _persist_observation(symbol: str, provider_symbol: str, history: pd.DataFrame, prediction: dict[str, Any]) -> None:
    if not _checked_history(history):
        return
    observed_at = pd.Timestamp(history.index[-1]).to_pydatetime().astimezone(timezone.utc)
    resolve_at = observed_at + HORIZON
    decision_available_at = datetime.now(timezone.utc)
    spot = _positive_price(history["Close"].iloc[-1])
    predict_status = prediction.get("status")
    # The sampled decision can only describe the last closed bar, not a
    # backdated forecast after the next bar is already available.
    if (spot is None or not observed_at <= decision_available_at < observed_at + BAR_INTERVAL
            or prediction.get("execution_allowed") is not False
            or prediction.get("model_version") != MODEL_VERSION
            or predict_status not in {"PREDICT", "ABSTAIN"}):
        return
    if predict_status == "PREDICT":
        probability = prediction.get("probability_up")
        if (isinstance(probability, bool) or not isinstance(probability, (float, int))
                or not math.isfinite(probability) or not 0.0 <= probability <= 1.0):
            return
    else:
        probability = None
    payload = {**prediction, "timing_contract": TIMING_CONTRACT,
               "feature_bar_closed_at": observed_at.isoformat(),
               "target_bar_closed_at": resolve_at.isoformat(),
               "decision_available_at": decision_available_at.isoformat(),
               "outcome_is_bar_close_mark_not_execution": True}
    status = "PENDING" if predict_status == "PREDICT" else "ABSTAIN_PENDING"
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO v45_shadow_predictions
            (symbol, provider_symbol, model, model_version, observed_at, resolve_at,
             spot_price, status, reason, probability_up, validation_samples,
             validation_accuracy, validation_brier_skill, payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
            ON CONFLICT (symbol, model_version, observed_at) DO NOTHING
            """,
            (
                symbol,
                provider_symbol,
                MODEL_NAME,
                MODEL_VERSION,
                observed_at,
                resolve_at,
                spot,
                status,
                str(prediction.get("reason") or ""),
                probability,
                prediction.get("validation_samples"),
                prediction.get("validation_accuracy"),
                prediction.get("validation_brier_skill"),
                json.dumps(payload, sort_keys=True, default=str, allow_nan=False),
            ),
        )


def _resolve_pending(symbol: str, history: pd.DataFrame) -> dict[str, int]:
    counts = {"predictions": 0, "abstentions": 0, "invalid_timing": 0, "missing_horizon": 0}
    if not _checked_history(history):
        return counts
    latest_at = pd.Timestamp(history.index[-1]).to_pydatetime().astimezone(timezone.utc)
    with connect() as conn:
        pending = conn.execute(
            """
            SELECT id, observed_at, resolve_at, spot_price, status, payload, created_at
            FROM v45_shadow_predictions
            WHERE symbol=%s AND model_version=%s
              AND status IN ('PENDING','ABSTAIN_PENDING') AND resolve_at <= %s
            ORDER BY resolve_at ASC
            LIMIT 500
            """,
            (symbol, MODEL_VERSION, latest_at),
        ).fetchall()
        for item in pending:
            old_status = str(item["status"])
            resolve_at = _timestamp(item["resolve_at"])
            spot_price = _positive_price(item["spot_price"])
            if not _timing_evidence(item) or spot_price is None:
                cursor = conn.execute(
                    """UPDATE v45_shadow_predictions SET status='INVALID_TIMING', resolved_at=NOW()
                       WHERE id=%s AND status=%s""",
                    (int(item["id"]), old_status),
                )
                counts["invalid_timing"] += int(cursor.rowcount == 1)
                continue
            # Exact horizon only. Never substitute the next candle, a live
            # quote, a more favorable later price, or an interpolated mark.
            if resolve_at not in history.index:
                if resolve_at < history.index[0]:
                    cursor = conn.execute(
                        """UPDATE v45_shadow_predictions SET status='MISSING_HORIZON', resolved_at=NOW()
                           WHERE id=%s AND status=%s""",
                        (int(item["id"]), old_status),
                    )
                    counts["missing_horizon"] += int(cursor.rowcount == 1)
                # A temporarily missing in-window bar may arrive next time.
                continue
            realized_price = _positive_price(history.loc[resolve_at, "Close"])
            if realized_price is None:
                continue
            realized_up = realized_price > spot_price
            new_status = "RESOLVED" if old_status == "PENDING" else "ABSTAIN_RESOLVED"
            cursor = conn.execute(
                """
                UPDATE v45_shadow_predictions
                SET status=%s, realized_price=%s, realized_up=%s, resolved_at=NOW()
                WHERE id=%s AND status=%s
                """,
                (new_status, realized_price, realized_up, int(item["id"]), old_status),
            )
            if cursor.rowcount == 1:
                key = "predictions" if old_status == "PENDING" else "abstentions"
                counts[key] += 1
    return counts


def evidence_summary() -> dict[str, Any]:
    with connect() as conn:
        counts = conn.execute(
            """
            SELECT
              COUNT(*) AS total,
              COUNT(*) FILTER (WHERE status='PENDING') AS predictions_pending,
              COUNT(*) FILTER (WHERE status='RESOLVED') AS predictions_resolved,
              COUNT(*) FILTER (WHERE status='ABSTAIN_PENDING') AS abstentions_pending,
              COUNT(*) FILTER (WHERE status='ABSTAIN') AS legacy_abstentions_unresolved,
              COUNT(*) FILTER (WHERE status='ABSTAIN_RESOLVED') AS abstentions_resolved,
              COUNT(*) FILTER (WHERE status='INVALID_TIMING') AS invalid_timing,
              COUNT(*) FILTER (WHERE status='MISSING_HORIZON') AS missing_horizon,
              COUNT(*) FILTER (
                WHERE status='ABSTAIN_RESOLVED' AND spot_price > 0 AND realized_price > 0
                  AND ABS(((realized_price / spot_price) - 1.0) * 100.0) < %s
              ) AS abstentions_below_actionable_move
            FROM v45_shadow_predictions
            WHERE model_version=%s
            """,
            (ACTIONABLE_MOVE_PCT, MODEL_VERSION),
        ).fetchone() or {}
        legacy = conn.execute(
            "SELECT COUNT(*) AS n FROM v45_shadow_predictions WHERE model_version=%s",
            (LEGACY_MODEL_VERSION,),
        ).fetchone() or {}
    resolved_abstentions = int(counts.get("abstentions_resolved") or 0)
    quiet_abstentions = int(counts.get("abstentions_below_actionable_move") or 0)
    return {
        "total_observations": int(counts.get("total") or 0),
        "legacy_version_observations_excluded": int(legacy.get("n") or 0),
        "invalid_timing": int(counts.get("invalid_timing") or 0),
        "missing_horizon": int(counts.get("missing_horizon") or 0),
        "predictions_pending": int(counts.get("predictions_pending") or 0),
        "predictions_resolved": int(counts.get("predictions_resolved") or 0),
        "abstentions_pending": int(counts.get("abstentions_pending") or 0),
        "legacy_abstentions_unresolved": int(counts.get("legacy_abstentions_unresolved") or 0),
        "abstentions_resolved": resolved_abstentions,
        "abstentions_below_actionable_move": quiet_abstentions,
        "abstention_quiet_rate": (quiet_abstentions / resolved_abstentions) if resolved_abstentions else None,
        "actionable_move_pct": ACTIONABLE_MOVE_PCT,
    }


def governance_summary() -> dict[str, Any]:
    with connect() as conn:
        total_row = conn.execute(
            "SELECT COUNT(*) AS n FROM v45_shadow_predictions WHERE model_version=%s",
            (MODEL_VERSION,),
        ).fetchone() or {"n": 0}
        rows = conn.execute(
            """
            SELECT probability_up, realized_up, spot_price, realized_price,
                   observed_at, resolve_at, payload, created_at, resolved_at
            FROM v45_shadow_predictions
            WHERE model_version=%s AND status='RESOLVED' AND probability_up IS NOT NULL
            ORDER BY id ASC
            """,
            (MODEL_VERSION,),
        ).fetchall()
    records = [
        {"status": "RESOLVED", "probability_up": row["probability_up"], "realized_up": row["realized_up"]}
        for row in rows
        if _timing_evidence(row)
        and _timestamp(row["resolved_at"]) is not None
        and _timestamp(row["resolve_at"]) <= _timestamp(row["resolved_at"]) <= datetime.now(timezone.utc)
        and _positive_price(row["spot_price"]) is not None
        and _positive_price(row["realized_price"]) is not None
        and isinstance(row["realized_up"], bool)
        and row["realized_up"] == (_positive_price(row["realized_price"]) > _positive_price(row["spot_price"]))
        and isinstance(row["probability_up"], (int, float))
        and not isinstance(row["probability_up"], bool)
        and math.isfinite(row["probability_up"])
        and 0.0 <= row["probability_up"] <= 1.0
    ]
    # Baseline and leakage checks remain fail-closed until the independent
    # validation service supplies affirmative evidence. The sampler cannot
    # promote itself merely by accumulating predictions or abstentions.
    return {**evaluate_shadow_predictions(
        records,
        total_opportunities=int(total_row.get("n") or 0),
        temporal_leakage_ok=False,
        beats_baselines=False,
    ), "model_version": MODEL_VERSION,
        "timing_contract": TIMING_CONTRACT,
        "timing_or_invalid_records_excluded": len(rows) - len(records)}


def sample_once() -> dict[str, Any]:
    ensure_schema()
    output: dict[str, Any] = {"model_version": MODEL_VERSION, "symbols": {}}
    for symbol, provider_symbol in SYMBOLS.items():
        try:
            history = _fetch_history(provider_symbol)
            resolved = _resolve_pending(symbol, history)
            prediction = predict_v45_flow_shadow(history, symbol)
            _persist_observation(symbol, provider_symbol, history, prediction)
            output["symbols"][symbol] = {
                "status": prediction.get("status"),
                "reason": prediction.get("reason"),
                "resolved": resolved,
            }
        except Exception as exc:
            output["symbols"][symbol] = {"status": "ERROR", "reason": exc.__class__.__name__}
            LOG.exception("V45 SHADOW symbol failure | symbol=%s", symbol)
    output["evidence"] = evidence_summary()
    output["governance"] = governance_summary()
    LOG.info("V45 SHADOW | %s", json.dumps(output, sort_keys=True, default=str))
    return output


def run_forever() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        stream=sys.stdout,
        format="%(levelname)s:%(name)s:%(message)s",
    )
    LOG.info("V45 SHADOW START | execution_allowed=False | broker_submission=False | symbols=BTC-USD,ETH-USD")
    while True:
        started = time.monotonic()
        try:
            sample_once()
        except Exception:
            LOG.exception("V45 SHADOW cycle failure")
        elapsed = time.monotonic() - started
        time.sleep(max(1.0, POLL_SECONDS - elapsed))


if __name__ == "__main__":
    run_forever()
