from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

import offline_long_horizon_research as research


def market_frame():
    dates = pd.date_range(research.START_DATA, research.HOLDOUT[1], freq="D", tz="UTC")
    values = 100*np.exp(np.arange(len(dates)) * .0004 + .05*np.sin(np.arange(len(dates))/17))
    return pd.DataFrame({"open": values, "high": values*1.005, "low": values*.995,
                         "close": values, "volume": 10000}, index=dates)


@pytest.fixture
def frames():
    return {s: market_frame() for s in research.SYMBOLS}


def inputs(tmp_path, frames):
    data = tmp_path / "daily.csv"
    pd.concat([f.assign(symbol=s, date=f.index.strftime("%Y-%m-%d")) for s,f in frames.items()]).to_csv(data,index=False)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"normalized_sha256": research.file_digest(data),
                      "symbols": list(research.SYMBOLS), "source":"synthetic unit exercise",
                      "sources": [{"type":"synthetic"}], "retrieved_at":datetime.now(timezone.utc).isoformat()}))
    return data, manifest


@pytest.mark.parametrize("candidate", [*research.CANDIDATES, "plain_trend"])
def test_next_open_uses_only_prior_candles(frames, candidate):
    first = frames["BTC-USD"]
    date = pd.Timestamp("2024-06-03",tz="UTC")
    old = research.feature_weights(first,candidate)
    mutated = first.copy()
    mutated.loc[date:,["open","high","low","close"]] *= 3
    new = research.feature_weights(mutated,candidate)
    pd.testing.assert_series_equal(old.loc[:date],new.loc[:date])


def test_rebalance_self_financing_with_fee_and_no_leverage():
    holdings=np.array([0.,0.])
    target,cash,turnover,fees=research.rebalance(holdings,np.array([.5,.5]),1.,.01)
    assert target.sum() == pytest.approx(1/1.01)
    assert cash==pytest.approx(0.)
    assert target.sum()+fees==pytest.approx(1.)
    assert fees==pytest.approx(.01*turnover)


def test_constant_prices_round_trip_losses_and_cash_math(frames):
    for frame in frames.values():
        frame[["open","close"]]=100.
    hold=research.simulate(frames,"buy_hold",research.DEV,.01)
    assert hold["terminal_nav"] == pytest.approx(.99/1.01)
    assert hold["entry_transitions"] == 2
    assert hold["max_daily_drawdown"] > 0
    cash=research.simulate(frames,"cash_fixed_4pct",research.DEV,.01)
    assert cash["annualized_return"] == pytest.approx(.04)
    assert cash["fees_per_starting_nav"] == 0.0


def test_bad_hash_and_gap_refused(tmp_path,frames):
    data, manifest=inputs(tmp_path,frames)
    data.write_text(data.read_text()+"\n")
    with pytest.raises(ValueError,match="hash"):
        research.load_input(data,manifest)
    frames["BTC-USD"] = frames["BTC-USD"].iloc[1:]
    data, manifest=inputs(tmp_path,frames)
    with pytest.raises(ValueError,match="exact daily"):
        research.load_input(data,manifest)


def test_bad_price_fails_closed(tmp_path,frames):
    frames["ETH-USD"].iloc[50,0]=-1
    data, manifest=inputs(tmp_path,frames)
    with pytest.raises(ValueError,match="invalid OHLCV"):
        research.load_input(data,manifest)


def test_cli_and_holdout_not_used_for_selection(tmp_path, frames):
    data, manifest=inputs(tmp_path,frames)
    output=tmp_path/"report.json"
    subprocess.run([sys.executable,str(Path(research.__file__)), "--data",str(data),
                    "--manifest",str(manifest),"--output",str(output)],check=True)
    report=json.loads(output.read_text())
    assert report["execution_authority"]=="NONE"
    assert report["mode"]=="SHADOW_ONLY_OFFLINE"
    assert report["heldout_selected_only"]["base"]["strategy"]==report["selected_candidate"]
    assert set(report["development"])==set(research.CANDIDATES)
    # Compare two runs from the identical parsed input (CSV float round-trip
    # is not the variable under test).
    frames,_ = research.load_input(data,manifest)
    cutoff=pd.Timestamp(research.HOLDOUT[0],tz="UTC")
    for frame in frames.values():
        frame.loc[cutoff:,["open","high","low","close"]] *= 2
    second=research.run_study(frames,{})
    assert second["selected_candidate"]==report["selected_candidate"]
    assert second["development"]==report["development"]


def test_gate_does_not_accept_negative_cost_economics():
    base={"coverage":1.,"entry_transitions":50,"annualized_return":.20,
          "sharpe_zero_rate":1.,"max_daily_drawdown":.1}
    stress={"net_total_return":-.02}
    bench={"cash_fixed_4pct":{"annualized_return":.04},"buy_hold":{"sharpe_zero_rate":.5},
           "plain_trend":{"sharpe_zero_rate":.7}}
    assert research.assess(base,stress,bench)["passed"] is False
