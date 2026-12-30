"""Offline negative controls for closed-bar V45 research (no execution)."""
from contextlib import contextmanager
from datetime import timedelta
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import v45_shadow_sampler as sampler
from v45_flow_shadow import MODEL_VERSION, LEGACY_MODEL_VERSION, predict_v45_flow_shadow


def kline(closes, price=100):
    boundary_ms = int(pd.Timestamp(closes).timestamp() * 1000)
    return [boundary_ms - sampler.INTERVAL_MS, "100", "101", "99", str(price),
            "1", boundary_ms - 1, "100", 1, "0.5", "50", "0"]


def frame_for(boundaries, prices=None):
    return sampler._closed_history(
        [kline(t, p) for t, p in zip(boundaries, prices or [100] * len(boundaries))],
        cutoff_ms=int(pd.Timestamp(boundaries[-1]).timestamp() * 1000),
    )


def test_fetch_uses_fixed_request_cutoff_and_close_boundary(monkeypatch):
    closed_at = pd.Timestamp("2026-09-02T00:05:00Z")
    cutoff = closed_at + pd.Timedelta(minutes=2)
    rows = [kline(closed_at, 101), kline(closed_at + pd.Timedelta(minutes=5), 999)]
    monkeypatch.setattr(sampler.time, "time", lambda: cutoff.timestamp())
    def get(_url, params, timeout):
        assert params["endTime"] == int(cutoff.timestamp() * 1000)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: rows)
    monkeypatch.setattr(sampler.requests, "get", get)
    history = sampler._fetch_history("BTCUSDT")
    assert history.index.tolist() == [closed_at]
    assert history["Close"].tolist() == [101]
    assert history.attrs["timing_contract"] == sampler.TIMING_CONTRACT


@pytest.mark.parametrize("malformation", ["duplicate", "reversed", "wrong_close"])
def test_bad_candle_identity_rejected(malformation):
    rows = [kline("2026-09-02T00:05:00Z"), kline("2026-09-02T00:10:00Z")]
    if malformation == "duplicate":
        rows.append(rows[-1].copy())
    elif malformation == "reversed":
        rows.reverse()
    else:
        rows[0][6] -= 1
    with pytest.raises(ValueError, match="timing/identity"):
        sampler._closed_history(rows, cutoff_ms=2_000_000_000_000)


def decision_row(anchor, *, version=MODEL_VERSION, lag_seconds=1):
    anchor = pd.Timestamp(anchor).to_pydatetime()
    target = anchor + sampler.HORIZON
    decision = anchor + timedelta(seconds=lag_seconds)
    return {"id": 1, "observed_at": anchor, "resolve_at": target,
            "spot_price": 100.0, "status": "PENDING", "created_at": decision,
            "payload": {"model_version": version, "execution_allowed": False,
                        "timing_contract": sampler.TIMING_CONTRACT,
                        "feature_bar_closed_at": anchor.isoformat(),
                        "target_bar_closed_at": target.isoformat(),
                        "decision_available_at": decision.isoformat()}}


class FakeConnection:
    def __init__(self, pending=None):
        self.pending = pending or []
        self.statements = []
    def execute(self, sql, params):
        self.statements.append((sql, params))
        return SimpleNamespace(fetchall=lambda: self.pending, rowcount=1)
    @contextmanager
    def connection(self):
        yield self


def test_missing_in_window_target_does_not_resolve_to_later_candle(monkeypatch):
    row = decision_row("2026-09-02T00:05:00Z")
    connection = FakeConnection([row])
    monkeypatch.setattr(sampler, "connect", connection.connection)
    history = frame_for(["2026-09-02T00:15:00Z", "2026-09-02T00:25:00Z"], [99, 150])
    counts = sampler._resolve_pending("BTC-USD", history)
    assert counts["predictions"] == 0
    assert len(connection.statements) == 1  # pending SELECT only
    assert connection.statements[0][1][1] == MODEL_VERSION


def test_exact_horizon_not_later_price(monkeypatch):
    row = decision_row("2026-09-02T00:05:00Z")
    connection = FakeConnection([row])
    monkeypatch.setattr(sampler, "connect", connection.connection)
    history = frame_for(["2026-09-02T00:15:00Z", "2026-09-02T00:20:00Z",
                         "2026-09-02T00:25:00Z"], [99, 95, 150])
    counts = sampler._resolve_pending("BTC-USD", history)
    assert counts["predictions"] == 1
    assert connection.statements[-1][1] == ("RESOLVED", 95.0, False, 1, "PENDING")


def test_aged_out_target_marked_unknown(monkeypatch):
    connection = FakeConnection([decision_row("2026-09-02T00:05:00Z")])
    monkeypatch.setattr(sampler, "connect", connection.connection)
    history = frame_for(["2026-09-02T00:25:00Z", "2026-09-02T00:30:00Z"], [150, 200])
    counts = sampler._resolve_pending("BTC-USD", history)
    assert counts["missing_horizon"] == 1 and counts["predictions"] == 0
    assert "MISSING_HORIZON" in connection.statements[-1][0]
    assert "realized_price" not in connection.statements[-1][0]


@pytest.mark.parametrize("version,lag_seconds", [(LEGACY_MODEL_VERSION, 1), (MODEL_VERSION, 300),
                                                (MODEL_VERSION, -1)])
def test_legacy_or_backdated_predictions_do_not_supply_resolved_outcomes(monkeypatch, version, lag_seconds):
    connection = FakeConnection([decision_row("2026-09-02T00:05:00Z", version=version,
                                              lag_seconds=lag_seconds)])
    monkeypatch.setattr(sampler, "connect", connection.connection)
    history = frame_for(["2026-09-02T00:20:00Z", "2026-09-02T00:25:00Z"])
    counts = sampler._resolve_pending("BTC-USD", history)
    assert counts["predictions"] == 0 and counts["invalid_timing"] == 1
    assert "INVALID_TIMING" in connection.statements[-1][0]


def test_store_current_prediction_with_real_decision_and_exact_anchor(monkeypatch):
    anchor = pd.Timestamp.now(tz="UTC").floor("5min")
    connection = FakeConnection()
    monkeypatch.setattr(sampler, "connect", connection.connection)
    history = frame_for([anchor])
    sampler._persist_observation("BTC-USD", "BTCUSDT", history,
                                {"status": "PREDICT", "model_version": MODEL_VERSION,
                                 "probability_up": 0.65, "execution_allowed": False})
    assert connection.statements
    args = connection.statements[0][1]
    assert args[3] == MODEL_VERSION
    assert args[4] == anchor
    assert args[5] == anchor + sampler.HORIZON
    payload = json.loads(args[-1])
    assert pd.Timestamp(payload["decision_available_at"]) >= anchor
    assert payload["outcome_is_bar_close_mark_not_execution"] is True


def test_do_not_persist_stale_or_unverified_history(monkeypatch):
    connection = FakeConnection()
    monkeypatch.setattr(sampler, "connect", connection.connection)
    stale = frame_for(["2026-09-02T00:20:00Z"])
    prediction = {"status": "ABSTAIN", "execution_allowed": False, "model_version": MODEL_VERSION}
    sampler._persist_observation("BTC-USD", "BTCUSDT", stale, prediction)
    stale.attrs.clear()
    sampler._resolve_pending("BTC-USD", stale)
    assert not connection.statements


@pytest.mark.parametrize("invalid", ["gap", "duplicate", "nan_price", "nan_volume", "impossible_flow"])
def test_model_abstains_on_missing_or_invalid_features(invalid):
    index = pd.date_range("2026-09-02", periods=1600, freq="5min", tz="UTC")
    history = pd.DataFrame({"Close": np.linspace(100, 120, len(index)),
                            "QuoteVolume": 1000.0, "TakerBuyQuoteVolume": 500.0}, index=index)
    if invalid == "gap":
        history = history.drop(history.index[100])
    elif invalid == "duplicate":
        history.index = index[:100].append(index[99:1599])
    elif invalid == "nan_price":
        history.iloc[100, 0] = np.nan
    elif invalid == "nan_volume":
        history.iloc[100, 1] = np.nan
    else:
        history.iloc[100, 2] = 1100
    result = predict_v45_flow_shadow(history, "BTC-USD")
    assert result["status"] == "ABSTAIN"
    assert result["reason"] in {"invalid_flow_or_price_evidence", "invalid_or_noncontiguous_bar_times"}
    assert result["execution_allowed"] is False

def test_governance_excludes_legacy_wrong_timing_and_bad_outcome(monkeypatch):
    valid = {**decision_row("2026-09-02T00:05:00Z"),
             "probability_up": 0.8, "realized_up": True, "realized_price": 101.0,
             "resolved_at": pd.Timestamp("2026-09-02T00:20:01Z")}
    invalid = [{**valid, "probability_up": float("nan")},
               {**valid, "realized_up": "false"},
               {**valid, "realized_up": False},
               {**valid, "resolved_at": pd.Timestamp("2026-09-02T00:19:59Z")},
               {**valid, "payload": {**valid["payload"], "model_version": LEGACY_MODEL_VERSION}}]
    connection = FakeConnection([valid, *invalid])
    def execute(sql, params):
        assert params == (MODEL_VERSION,)
        if "COUNT" in sql:
            return SimpleNamespace(fetchone=lambda: {"n": 6})
        return SimpleNamespace(fetchall=lambda: connection.pending)
    connection.execute = execute
    monkeypatch.setattr(sampler, "connect", connection.connection)
    report = sampler.governance_summary()
    assert report["n"] == 1
    assert report["timing_or_invalid_records_excluded"] == 5
    assert report["model_version"] == MODEL_VERSION
    assert report["eligible_for_promotion"] is False
    assert report["temporal_leakage_ok"] is False
    assert report["beats_baselines"] is False
