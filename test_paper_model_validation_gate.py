from __future__ import annotations

import paper_model_validation_gate as gate


def test_missing_model_never_passes_regime_gate():
    ok, reason = gate.regime_validation_ok({})
    assert ok is False
    assert reason == "model_identity_missing"


def test_json_helper_accepts_dict_and_json_string():
    assert gate._json({"bull": {"sample_count": 20}})["bull"]["sample_count"] == 20
    assert gate._json('{"bear":{"sample_count":25}}')["bear"]["sample_count"] == 25
    assert gate._json("not-json") == {}

def test_malformed_regime_metrics_can_never_expand_size(monkeypatch):
    import database
    monkeypatch.setattr(gate,"heldout_scope_matches",lambda metrics,**kwargs:True)
    monkeypatch.setattr(database,"rows",lambda *args:[dict(status="PASS",metrics={},regime_metrics={
        "bad_count":dict(sample_count="invalid",brier_skill_score=.1,expected_calibration_error=.01),
        "inf":dict(sample_count=100,brier_skill_score=float("inf"),expected_calibration_error=.01),
        "negative_ece":dict(sample_count=100,brier_skill_score=.1,expected_calibration_error=-.5),
        "bool":dict(sample_count=100,brier_skill_score=True,expected_calibration_error=.01)})])
    ok,_=gate.regime_validation_ok(dict(model="m",model_version="v",symbol="BTC-USD"))
    assert not ok
