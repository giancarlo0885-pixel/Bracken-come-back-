from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sys
import types

import paper_strategy_economics as econ


def _paper(monkeypatch):
    monkeypatch.setenv("EXECUTION_MODE", "paper")
    monkeypatch.setenv("PAPER_AUTONOMOUS_LEARNING", "true")
    monkeypatch.setenv("ENABLE_BROKER_SUBMISSION", "false")
    monkeypatch.setenv("LIVE_TRADING_ARMED", "false")


def test_active_is_fail_closed_for_live(monkeypatch):
    _paper(monkeypatch)
    assert econ.active() is True
    monkeypatch.setenv("LIVE_TRADING_ARMED", "true")
    assert econ.active() is False


def test_net_expected_value_is_not_reused_as_gross_edge():
    assert econ.expected_edge_pct({"net_expected_value_pct": 0.40}) is None


def test_fee_edge_blocks_explicit_edge_below_cost(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_MIN_EDGE_TO_COST_MULTIPLIER", "1.25")
    signal = {
        "expected_return_pct": 0.40,
        "expected_slippage_pct": 0.165,
        "fee_pct": 0.10,
        "spread_pct": 0.02,
    }
    allowed, reason, edge, cost = econ.fee_edge_allows_entry(signal)
    assert allowed is False
    assert edge == 0.40
    assert cost > 0.50
    assert reason.startswith("edge_below_round_trip_cost")


def test_fee_edge_blocks_negative_directional_forecast_instead_of_abs_flip(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_MIN_EDGE_TO_COST_MULTIPLIER", "1.25")
    signal = {
        "forecast_return_pct": -1.25,
        "expected_slippage_pct": 0.05,
        "fee_pct": 0.05,
        "spread_pct": 0.01,
    }
    allowed, reason, edge, cost = econ.fee_edge_allows_entry(signal)
    assert allowed is False
    assert edge == -1.25
    assert cost > 0
    assert reason.startswith("edge_below_round_trip_cost")


def test_fee_edge_allows_positive_directional_forecast_that_clears_cost(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_MIN_EDGE_TO_COST_MULTIPLIER", "1.25")
    signal = {
        "forecast_return_pct": 1.25,
        "expected_slippage_pct": 0.05,
        "fee_pct": 0.05,
        "spread_pct": 0.01,
    }
    allowed, reason, edge, cost = econ.fee_edge_allows_entry(signal)
    assert allowed is True
    assert edge == 1.25
    assert cost > 0
    assert reason == "edge_clears_round_trip_cost"


def test_fee_edge_preserves_exploration_when_edge_missing(monkeypatch):
    _paper(monkeypatch)
    econ._CACHE.clear()
    monkeypatch.setattr(econ, "_ledger_records", lambda *_: [])
    allowed, reason, edge, cost = econ.fee_edge_allows_entry({"strategy": "explore"})
    assert allowed is True
    assert reason == "edge_unavailable_insufficient_evidence_exploration"
    assert edge is None
    assert cost > 0


def test_negative_mature_economics_requires_recovery_edge_buffer(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_MIN_EDGE_TO_COST_MULTIPLIER", "1.25")
    monkeypatch.setenv("PAPER_NEGATIVE_ECON_EDGE_TO_COST_MULTIPLIER", "1.50")
    monkeypatch.setenv("PAPER_KNOWN_NEGATIVE_EDGE_MIN_SAMPLES", "30")
    monkeypatch.setattr(
        econ,
        "strategy_economics",
        lambda signal: SimpleNamespace(
            sample_count=46,
            expectancy=-0.27,
            profit_factor=0.28,
        ),
    )
    signal = {
        "forecast_return_pct": 0.30,
        "expected_slippage_pct": 0.05,
        "fee_pct": 0.05,
        "spread_pct": 0.01,
    }

    allowed, reason, edge, cost = econ.fee_edge_allows_entry(signal)

    assert round(cost, 2) == 0.21
    assert edge == 0.30
    assert allowed is False
    assert "recovery_margin=1.50" in reason
    assert "samples=46" in reason


def test_strong_edge_can_clear_negative_economics_recovery_buffer(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_MIN_EDGE_TO_COST_MULTIPLIER", "1.25")
    monkeypatch.setenv("PAPER_NEGATIVE_ECON_EDGE_TO_COST_MULTIPLIER", "1.50")
    monkeypatch.setenv("PAPER_KNOWN_NEGATIVE_EDGE_MIN_SAMPLES", "30")
    monkeypatch.setattr(
        econ,
        "strategy_economics",
        lambda signal: SimpleNamespace(
            sample_count=46,
            expectancy=-0.27,
            profit_factor=0.28,
        ),
    )
    signal = {
        "forecast_return_pct": 0.40,
        "expected_slippage_pct": 0.05,
        "fee_pct": 0.05,
        "spread_pct": 0.01,
    }

    allowed, reason, edge, cost = econ.fee_edge_allows_entry(signal)

    assert round(cost, 2) == 0.21
    assert edge == 0.40
    assert allowed is True
    assert reason == "edge_clears_negative_economics_buffer:margin=1.50"


def test_negative_expectancy_reduces_size_but_keeps_exploration(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_STRATEGY_ECON_MIN_SAMPLES", "8")
    monkeypatch.setenv("PAPER_STRATEGY_EXPLORATION_FLOOR", "0.35")
    multiplier = econ._multiplier(
        sample_count=20,
        expectancy=-0.25,
        profit_factor=0.50,
        model_validated=False,
    )
    assert 0.35 <= multiplier < 1.0


def test_positive_size_boost_requires_model_validation(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_STRATEGY_MAX_SIZE_MULTIPLIER", "1.25")
    assert econ._multiplier(
        sample_count=40,
        expectancy=0.15,
        profit_factor=1.40,
        model_validated=False,
        paper_tier="PAPER_QUALIFIED",
    ) == 1.0
    assert econ._multiplier(
        sample_count=40,
        expectancy=0.15,
        profit_factor=1.40,
        model_validated=True,
        paper_tier="CAPITAL_QUALIFIED",
    ) == 1.25


def test_paper_tiers_bound_sizing_fail_closed(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_STRATEGY_EXPLORATION_FLOOR", "0.35")
    monkeypatch.setenv("PAPER_RESEARCH_MAX_SIZE_MULTIPLIER", "0.35")
    monkeypatch.setenv("PAPER_EXPLORATORY_MAX_SIZE_MULTIPLIER", "0.75")
    monkeypatch.setenv("PAPER_STRATEGY_MAX_SIZE_MULTIPLIER", "1.25")

    common = dict(
        sample_count=40,
        expectancy=0.15,
        profit_factor=1.40,
        model_validated=False,
    )

    assert econ._multiplier(**common, paper_tier="RESEARCH") == 0.35
    assert econ._multiplier(**common, paper_tier="PAPER_EXPLORATORY") == 0.75
    assert econ._multiplier(**common, paper_tier="PAPER_QUALIFIED") == 1.0
    assert econ._multiplier(**common, paper_tier="UNKNOWN") == 0.35


def test_strategy_identity_prefers_explicit_strategy():
    signal = SimpleNamespace(strategy="momentum_v2", reason="generic")
    assert econ.strategy_identity(signal) == "momentum_v2"


def test_oracle_council_dynamic_rationales_share_stable_strategy_identity():
    first = {
        "strategy": "20d momentum +33.1%; RSI 78.5; trend strong. Oracle Council V3 consensus BUY"
    }
    second = {
        "strategy": "20d momentum +27.4%; RSI 71.2; trend mixed. Oracle Council V3 consensus BUY"
    }
    assert econ.strategy_identity(first) == "oracle_council_v3"
    assert econ.strategy_identity(second) == "oracle_council_v3"


def test_always_on_pulse_dynamic_rationales_share_interval_strategy_identity():
    first = {
        "reason": "Always-on 5m market pulse. 20d momentum +2.1%; RSI 58.4. Short-horizon reversion BUY: z -2.11."
    }
    second = {
        "reason": "Always-on 5m market pulse. 20d momentum -1.8%; RSI 41.2. Short-horizon reversion BUY: z -1.72."
    }
    other_interval = {
        "reason": "Always-on 15m market pulse. 20d momentum -1.8%; RSI 41.2. Short-horizon reversion BUY: z -1.72."
    }

    assert econ.strategy_identity(first) == "always_on_5m_market_pulse"
    assert econ.strategy_identity(second) == "always_on_5m_market_pulse"
    assert econ.strategy_identity(other_interval) == "always_on_15m_market_pulse"
    assert econ.strategy_identity(first) != "oracle_council_v3"


def test_explicit_non_pulse_strategy_is_not_collapsed():
    signal = {"strategy": "mean_reversion_v2", "reason": "Always-on 5m market pulse. dynamic context"}
    assert econ.strategy_identity(signal) == "mean_reversion_v2"


def test_ledger_records_match_dynamic_entry_rationale_by_stable_key(monkeypatch):
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    closed_at = datetime.now(timezone.utc)
    fake_database = types.SimpleNamespace(
        row=lambda sql, params: {"started_at": start},
        rows=lambda sql, params=None: [
            {
                "strategy": "20d momentum +18.3%; RSI 63.0; Oracle Council V3 consensus BUY",
                "symbol": "DOT-USD",
                "net_pnl": -0.12,
                "gross_pnl": -0.08,
                "fees": 0.04,
                "return_pct": -0.3,
                "entry_time": closed_at - timedelta(minutes=6),
                "exit_time": closed_at,
                "model": None,
                "model_version": None,
            },
            {
                "strategy": "other_strategy",
                "symbol": "BTC-USD",
                "net_pnl": 1.0,
                "gross_pnl": 1.1,
                "fees": 0.1,
                "return_pct": 1.0,
                "entry_time": closed_at - timedelta(minutes=30),
                "exit_time": closed_at,
                "model": None,
                "model_version": None,
            },
        ],
    )
    from contextlib import contextmanager
    @contextmanager
    def connect():
        yield types.SimpleNamespace(execute=lambda sql, params=(): types.SimpleNamespace(fetchall=lambda: fake_database.rows(sql, params)))
    fake_database.connect = connect
    monkeypatch.setitem(sys.modules, "database", fake_database)
    monkeypatch.setattr(econ, "_verified_economics_records", lambda records, allocations: records)

    records = econ._ledger_records("oracle_council_v3")

    assert len(records) == 1
    assert records[0]["symbol"] == "DOT-USD"
    assert records[0]["net_pnl"] == -0.12


def test_strategy_economics_accumulates_normalized_post_fix_closes(monkeypatch):
    _paper(monkeypatch)
    econ._CACHE.clear()
    records = [
        {
            "strategy": "dynamic",
            "symbol": "DOT-USD",
            "net_pnl": -0.10,
            "gross_pnl": -0.06,
            "fees": 0.04,
            "entry_time": datetime.now(timezone.utc) - timedelta(minutes=6),
            "exit_time": datetime.now(timezone.utc),
        },
        {
            "strategy": "dynamic",
            "symbol": "NEAR-USD",
            "net_pnl": 0.20,
            "gross_pnl": 0.24,
            "fees": 0.04,
            "entry_time": datetime.now(timezone.utc) - timedelta(minutes=7),
            "exit_time": datetime.now(timezone.utc),
        },
    ]
    monkeypatch.setattr(econ, "_ledger_records", lambda strategy, symbol="": [row for row in records if (not symbol or row.get("symbol") == symbol)] if strategy == "oracle_council_v3" else [])
    monkeypatch.setattr(econ, "model_validation_ok", lambda signal: False)
    monkeypatch.setattr(econ, "paper_model_tier", lambda signal: "PAPER_EXPLORATORY")

    result = econ.strategy_economics(
        {"strategy": "20d momentum +22.0%; RSI 68.0; Oracle Council V3 consensus BUY"}
    )

    assert result.strategy == "oracle_council_v3"
    assert result.sample_count == 2
    assert round(result.net_pnl, 6) == 0.10
    assert round(result.fees, 6) == 0.08
    assert result.average_holding_minutes > 0
    assert result.model_tier == "PAPER_EXPLORATORY"
    assert result.model_validated is False


def test_missing_edge_blocks_when_mature_strategy_economics_are_known_negative(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_KNOWN_NEGATIVE_EDGE_MIN_SAMPLES", "30")
    known_negative = econ.StrategyEconomics(
        strategy="oracle_council_v3",
        sample_count=1000,
        net_pnl=-15.0166,
        gross_pnl=-11.4955,
        fees=3.5211,
        win_rate=0.198,
        average_win=0.01,
        average_loss=-0.01,
        profit_factor=0.2316,
        expectancy=-0.015017,
        average_holding_minutes=20.0,
        size_multiplier=0.4530,
        model_validated=False,
    )
    monkeypatch.setattr(econ, "strategy_economics", lambda signal: known_negative)
    allowed, reason, edge, cost = econ.fee_edge_allows_entry(
        {"strategy": "Oracle Council V3 consensus BUY"}
    )
    assert allowed is False
    assert edge is None
    assert cost > 0
    assert reason.startswith("edge_unavailable_known_negative_economics:samples=1000")


def test_missing_edge_still_explores_when_evidence_is_insufficient(monkeypatch):
    _paper(monkeypatch)
    monkeypatch.setenv("PAPER_KNOWN_NEGATIVE_EDGE_MIN_SAMPLES", "30")
    immature = econ.StrategyEconomics(
        strategy="new_challenger",
        sample_count=12,
        net_pnl=-0.12,
        gross_pnl=-0.08,
        fees=0.04,
        win_rate=0.25,
        average_win=0.02,
        average_loss=-0.02,
        profit_factor=0.50,
        expectancy=-0.01,
        average_holding_minutes=5.0,
        size_multiplier=0.5,
        model_validated=False,
    )
    monkeypatch.setattr(econ, "strategy_economics", lambda signal: immature)
    allowed, reason, edge, cost = econ.fee_edge_allows_entry({"strategy": "new_challenger"})
    assert allowed is True
    assert edge is None
    assert cost > 0
    assert reason == "edge_unavailable_insufficient_evidence_exploration"
