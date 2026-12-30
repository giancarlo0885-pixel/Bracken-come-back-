from copy import deepcopy

import pytest
import paper_strategy_economics as econ
from test_paper_regime_economics_shadow import _linked_close


def test_exit_only_profit_becomes_verified_round_trip_loss():
    row, allocation = _linked_close(quantity=2, buy_quantity=2, buy_fee=3.5, exit_fee=1)
    assert row["net_pnl"] == 3
    [verified] = econ._verified_economics_records([row], [allocation])
    assert verified["cost_provenance"] == "exact_lot"
    assert verified["net_pnl"] == -.5
    assert verified["fees"] == 4.5
    assert verified["return_pct"] == pytest.approx(-.5/203.5*100)
    assert econ._verified_economics_records([row], []) == []
    wrong = deepcopy(allocation)
    wrong["entry_fill"]["fee_amount"] = 0
    assert econ._verified_economics_records([row], [wrong]) == []
    assert row["net_pnl"] == 3


def test_economics_cache_never_reuses_other_model_governance(monkeypatch):
    econ._CACHE.clear()
    monkeypatch.setattr(econ, "_ledger_records", lambda *args: [{"net_pnl": 1, "gross_pnl": 1.1, "fees": .1}]*40)
    monkeypatch.setattr(econ, "model_validation_ok", lambda signal: signal["version"] == "valid")
    monkeypatch.setattr(econ, "paper_model_tier", lambda signal: "CAPITAL_QUALIFIED" if signal["version"]=="valid" else "RESEARCH")
    valid=econ.strategy_economics({"strategy":"cache_test","symbol":"TEST-USD","version":"valid"})
    invalid=econ.strategy_economics({"strategy":"cache_test","symbol":"TEST-USD","version":"invalid"})
    assert valid.size_multiplier > 1
    assert invalid.size_multiplier < 1
    assert not invalid.model_validated
    assert invalid.sample_count == valid.sample_count
    econ._CACHE.clear()


@pytest.mark.parametrize("field", ["estimated_cost_pct", "expected_slippage_pct", "fee_pct", "spread_pct"])
@pytest.mark.parametrize("invalid", [float("nan"), -1, True, False, "malformed", float("inf")])
def test_invalid_cost_component_cannot_be_free(field, invalid):
    import math
    assert math.isinf(econ.estimated_round_trip_cost_pct({field:invalid}))



def test_missing_edge_cannot_explore_when_prior_history_is_unverified(monkeypatch):
    econ._CACHE.clear()
    monkeypatch.setattr(econ, "_ledger_records", lambda *_: econ._EconomicsHistory(unverified=True))
    result = econ.fee_edge_allows_entry({"strategy":"unknown-history","symbol":"TEST-USD"})
    assert result[0] is False
    assert result[1] == "edge_unavailable_unverified_accounting_history"
    econ._CACHE.clear()
