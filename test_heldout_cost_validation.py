from datetime import datetime, timezone
import pandas as pd
import pytest
from walk_forward_validation import heldout_cost_evidence, closed_validation_history, valid_heldout_evidence, _baseline_probabilities
from capital_model_governance import assess_model_evidence

def canonical_record(df, i, horizon):
    baseline=_baseline_probabilities(df.Close.iloc[:i+1])
    return {"decision_position":i,"outcome_position":i+horizon,
            "decision_timestamp":str(df.index[i]),"outcome_timestamp":str(df.index[i+horizon]),
            "probability_up":.95,"predicted_move_pct":3.,
            "realized_move_pct":float((df.Close.iloc[i+horizon]/df.Close.iloc[i]-1)*100),
            **{f"baseline_{k}":v for k,v in baseline.items()}}

def fixture():
    n=520
    prices=[100+i*.015 for i in range(n)]
    df=pd.DataFrame({"Open": prices,"Close": prices},index=pd.date_range("2025-01-01",periods=n,freq="5min",tz="UTC"))
    records=[canonical_record(df,i,1) for i in range(20,n-1)]
    return df,records

def evidence(df,records):
    return heldout_cost_evidence(df,records,minimum_history_bars=40,horizon_bars=1,stride=1,asset_class="crypto",source_interval="5m")

def test_directionally_correct_but_cost_negative_cannot_pass():
    df,records=fixture()
    result=evidence(df,records)
    assert result["coverage"] == 1
    assert result["net_return_sum_pct"]["candidate"] < 0
    assert not result["passed"]

def test_sparse_coverage_keeps_benchmark_economics_and_fails():
    df,records=fixture()
    all_result=evidence(df,records)
    sparse_result=evidence(df,records[::23])
    assert sparse_result["coverage"] < .1
    assert sparse_result["net_return_sum_pct"]["buy_hold"] == all_result["net_return_sum_pct"]["buy_hold"]
    assert not sparse_result["passed"]

def test_gap_or_duplicate_cannot_pass():
    df,records=fixture()
    assert not evidence(df.drop(df.index[330]),records)["chronological"]
    with pytest.raises(ValueError):
        closed_validation_history(pd.concat([df,df.iloc[[-1]]]),"5m")

def test_unclosed_candle_removed():
    now=pd.Timestamp.now(tz="UTC")
    df=pd.DataFrame({"Close":[100,200]},index=[now-pd.Timedelta(minutes=10),now-pd.Timedelta(minutes=1)])
    assert len(closed_validation_history(df,"5m")) == 1

def test_legacy_positive_and_false_string_rejected():
    assert not valid_heldout_evidence({"heldout_cost_evidence":{"protocol":"heldout_cost_v3","passed":"false"}})
    now=datetime.now(timezone.utc)
    rows=[dict(model="m",model_version="v",symbol=s,run_id=s,created_at=now,status="PASS",
               metrics=dict(brier_skill_score=.2,expected_calibration_error=.01,directional_accuracy=.6,beats_all_baselines=True),
               leakage_checks=dict(strict_ordering=True,future_mutation_probe=dict(ok=True))) for s in ("A","B","C")]
    assert not assess_model_evidence("m","v",rows,current_status="shadow",now=now).eligible_for_approval


@pytest.mark.parametrize("min_history,stride,horizon", [(90,5,3),(240,24,3),(60,2,5),(60,1,5)])
def test_holdout_aligns_to_forecast_decision_lattice(min_history,stride,horizon):
    n=5000
    prices=[100+i*.001 for i in range(n)]
    df=pd.DataFrame({"Open":prices,"Close":prices},
                    index=pd.date_range("2025-01-01",periods=n,freq="5min",tz="UTC"))
    positions=range(min_history-1,n-horizon,stride)
    records=[canonical_record(df,i,horizon) for i in positions]
    result=heldout_cost_evidence(df,records,minimum_history_bars=min_history,
                                 horizon_bars=horizon,stride=stride,
                                 asset_class="crypto",source_interval="5m")
    assert result["opportunities"] > 0
    assert result["coverage"] == 1.0
    assert (df.index.get_loc(pd.Timestamp(result["holdout_start"]))-(min_history-1)) % stride == 0
    assert result["holdout_step"] % stride == 0
    assert result["holdout_step"] >= horizon+1
    assert not result["passed"]  # correct scheduling alone never grants economic approval.


def test_heldout_pass_flag_cannot_replace_numeric_calibration():
    e={"protocol":"heldout_cost_v3","invalid_evidence":0,"passed":True,"chronological":True,"coverage":1,"eligible":100,
       "trades":30,"history_digest":"a"*64,"opportunities":100,"cost_provenance":"stress_assumption_not_fills","cost_assumption_pct":2.,
       "net_return_sum_pct":{"candidate":10,"cash":0,"buy_hold":1,"coin_flip":1,"base_rate":1,"previous_direction":1,"momentum_5":1},
       "decision_anchor":239,"decision_stride":24,"holdout_step":24,"horizon_bars":3,
       "calibration":{"sample_count":100,"brier_score":.18,"brier_skill_score":.1,"expected_calibration_error":.05,"directional_accuracy":.6},
       "benchmark_calibration":{k:{"sample_count":100,"brier_score":.25} for k in ("coin_flip","base_rate","previous_direction","momentum_5")}}
    assert valid_heldout_evidence({"heldout_cost_evidence":e})
    e["calibration"]["brier_score"]=.3
    assert not valid_heldout_evidence({"heldout_cost_evidence":e})
    e["calibration"]["brier_score"]=.18
    e["holdout_step"]=5
    assert not valid_heldout_evidence({"heldout_cost_evidence":e})
    e["holdout_step"]=24
    del e["calibration"]
    assert not valid_heldout_evidence({"heldout_cost_evidence":e})


@pytest.mark.parametrize("corruption",["outcome","timestamp","actual_return","baseline","duplicate","bool_prediction"])
def test_holdout_calibration_requires_actual_unique_aligned_outcomes(corruption):
    df,records=fixture()
    row=next(r for r in records if r["decision_position"]==260)
    # step=2; the first selected position is 260 with stride=1.
    if corruption=="outcome": row["outcome_position"]+=1
    if corruption=="timestamp": row["outcome_timestamp"]=str(df.index[261]+pd.Timedelta(minutes=5))
    if corruption=="actual_return": row["realized_move_pct"]*=-1
    if corruption=="baseline": row["baseline_momentum_5"]=.99
    if corruption=="duplicate": records.append(dict(row))
    if corruption=="bool_prediction": row["predicted_move_pct"]=True
    result=evidence(df,records)
    assert result["invalid_evidence"]==1
    assert result["coverage"]<1
    assert not result["passed"]
