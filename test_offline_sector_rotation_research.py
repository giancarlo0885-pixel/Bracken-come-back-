import json
from datetime import datetime,timezone
import numpy as np
import pandas as pd
import pytest
import offline_sector_rotation_research as r

def sample():
    idx=pd.bdate_range("2008-01-02","2026-12-29")
    result={}
    for i,s in enumerate(r.SYMBOLS):
        p=100*np.exp(np.arange(len(idx))*(.0004+i*.00004)+.02*np.sin(np.arange(len(idx))/11))
        result[s]=pd.DataFrame(dict(open=p,close=p,high=p*1.01,low=p*.99,volume=1000.),index=idx)
    return result

def test_weights_cash_limit_exclusion_and_causality():
    f=sample();w,ok=r.signal_weights(f)
    assert w.sum(axis=1).max()<=.75+1e-12
    assert (w.XLE==0).all() and (w.SPY==0).all()
    assert (w.gt(0).sum(axis=1)<=3).all()
    assert w.max().max()<=.25
    date=pd.Timestamp("2020-01-03")
    for x in f.values():x.loc[date:,["open","close","high","low"]]*=2
    w2,ok2=r.signal_weights(f)
    pd.testing.assert_frame_equal(w.loc[:date],w2.loc[:date])

def test_bearish_cash_only_and_fundamentals_fail_closed():
    f=sample()
    for s,x in f.items():x["close"]=100*np.exp(-np.arange(len(x))*.0005+.001*np.sin(np.arange(len(x))))
    w,ok=r.signal_weights(f)
    assert not w.gt(0).any().any()
    report=r.run(f,{})
    assert report["execution_authority"]=="NONE"
    assert not report["fundamentals_verified"]
    assert report["xle_status"]=="WATCH_ONLY"
    assert not report["research_price_gates_passed"]

def test_roundtrip_fee_and_cash_hurdle():
    f=sample()
    for x in f.values():x["open"]=100.
    p=r.signal_weights(f)
    b=r.simulate(f,"spy_buy_hold",r.SEGMENTS["development"],r.BASE,p)
    assert b["net_return"]==pytest.approx((1-r.BASE)/(1+r.BASE)-1)
    c=r.simulate(f,"cash_fixed_4pct",r.SEGMENTS["development"],r.BASE,p)
    assert c["cagr"]==pytest.approx(.04)

def test_cost_stress_gate_refuses_negative():
    base={"coverage":1,"entries":20,"cagr":.2,"sharpe":1,"max_drawdown":.1}
    bench={"cash_fixed_4pct":{"cagr":.04},"spy_buy_hold":{"sharpe":.5},"spy_75":{"sharpe":.5}}
    assert not r.gate(base,{"net_return":-.001},bench,"development")["passed"]

def test_loader_rejects_hash_and_gap(tmp_path):
    f=sample()
    path=tmp_path/"d.csv";manifest=tmp_path/"m.json"
    def write():
        pd.concat([x.assign(symbol=s,date=x.index.strftime("%Y-%m-%d")) for s,x in f.items()]).to_csv(path,index=False)
        manifest.write_text(json.dumps({"normalized_sha256":r.file_digest(path),"symbols":list(r.SYMBOLS),
           "source":"synthetic","sources":["test"],"retrieved_at":datetime.now(timezone.utc).isoformat()}))
    write(); path.write_text(path.read_text()+"\n")
    with pytest.raises(ValueError,match="hash"):r.load_input(path,manifest)
    f["XLK"]=f["XLK"].iloc[1:];write()
    with pytest.raises(ValueError,match="calendar"):r.load_input(path,manifest)
