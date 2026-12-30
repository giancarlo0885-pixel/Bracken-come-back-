"""Preregistered offline sector rotation research; execution authority NONE."""
from __future__ import annotations
import argparse
import json
import math
from pathlib import Path
from typing import Any
import numpy as np
import pandas as pd
from offline_long_horizon_research import rebalance, file_digest

PROTOCOL = "sector_cash_first_rotation_v2_integrity"
CALENDAR_SHA256 = "29e073016773d0c3dd2387fee630891daae0a234280b791c509623f2cb8a75f9"
CALENDAR_FILE = Path(__file__).with_name("research_data") / "xnys_sessions_2008_2026.txt"
EXACT_SEGMENTS = {"development":("2010-01-04","2017-12-29",2013),
                  "historical_validation":("2018-01-02","2025-12-31",2011),
                  "diagnostic_2026":("2026-01-02","2026-12-29",249)}
SECTORS = ("XLB","XLE","XLF","XLI","XLK","XLP","XLU","XLV","XLY")
ELIGIBLE = tuple(x for x in SECTORS if x != "XLE")
SYMBOLS = (*SECTORS,"SPY")
SEGMENTS = {"development":("2010-01-01","2017-12-31"),
            "historical_validation":("2018-01-01","2025-12-31"),
            "diagnostic_2026":("2026-01-01","2026-12-29")}
BENCHMARKS = ("cash_zero","cash_fixed_4pct","spy_buy_hold","spy_75","sectors_equal_75")
BASE, STRESS = .0025, .005
DAYS = 252

def expected_sessions():
    # Independently compared against exchange_calendars 4.13.4 XNYS.
    if file_digest(CALENDAR_FILE)!=CALENDAR_SHA256:
        raise ValueError("pinned XNYS session calendar digest mismatch")
    dates=pd.DatetimeIndex(pd.to_datetime(CALENDAR_FILE.read_text().splitlines(),format="%Y-%m-%d"))
    if len(dates)!=4778 or not dates.is_unique or not dates.is_monotonic_increasing:
        raise ValueError("invalid pinned calendar")
    return dates

def validate_calendar(frames):
    idx=frames["SPY"].index
    expected=expected_sessions()
    if set(frames)!=set(SYMBOLS) or any(not frames[s].index.equals(expected) for s in SYMBOLS):
        raise ValueError("missing or unexpected exact XNYS calendar session")
    for key,bounds in SEGMENTS.items():
        actual=idx[(idx>=pd.Timestamp(bounds[0])) & (idx<=pd.Timestamp(bounds[1]))]
        start,end,count=EXACT_SEGMENTS[key]
        if len(actual)!=count or actual[0]!=pd.Timestamp(start) or actual[-1]!=pd.Timestamp(end):
            raise ValueError("invalid frozen segment calendar")

def load_input(data: Path, manifest: Path):
    m = json.loads(manifest.read_text())
    if m.get("normalized_sha256") != file_digest(data) or set(m.get("symbols",[])) != set(SYMBOLS):
        raise ValueError("data identity/hash mismatch")
    if not m.get("source") or not m.get("sources"):
        raise ValueError("missing provider provenance")
    retrieved = pd.Timestamp(m["retrieved_at"])
    if retrieved.tzinfo is None or retrieved > pd.Timestamp.now(tz="UTC"):
        raise ValueError("invalid retrieval time")
    raw=pd.read_csv(data)
    if not {"date","symbol","open","high","low","close","volume"}.issubset(raw.columns):
        raise ValueError("required adjusted OHLCV columns missing")
    if not raw["date"].astype(str).str.fullmatch(r"\d{4}-\d{2}-\d{2}").all():
        raise ValueError("invalid NYSE session dates")
    raw["date"]=pd.to_datetime(raw["date"],format="%Y-%m-%d")
    if raw.duplicated(["date","symbol"]).any() or set(raw.symbol)!=set(SYMBOLS):
        raise ValueError("duplicate or wrong instrument")
    if (raw.date.dt.weekday>=5).any() or (raw.date>pd.Timestamp("2026-12-29")).any():
        raise ValueError("weekend or outside frozen cutoff")
    # Conservative: only use session dates strictly before local retrieval date.
    if raw.date.max()>=retrieved.tz_convert("America/New_York").tz_localize(None).normalize():
        raise ValueError("unfinished session")
    result={}
    for s in SYMBOLS:
        f=raw.loc[raw.symbol==s].set_index("date").sort_index()[["open","high","low","close","volume"]].apply(pd.to_numeric,errors="raise")
        if not np.isfinite(f.to_numpy()).all() or (f[["open","high","low","close"]]<=0).any().any() or (f.volume<0).any():
            raise ValueError(f"{s}: invalid OHLCV")
        if (f.high<f[["open","close","low"]].max(axis=1)).any() or (f.low>f[["open","close","high"]].min(axis=1)).any():
            raise ValueError(f"{s}: inconsistent OHLC")
        result[s]=f
    validate_calendar(result)
    return result,{**m,"manifest_sha256":file_digest(manifest),
                   "calendar_sha256":CALENDAR_SHA256,"calendar_source":"exchange_calendars 4.13.4 XNYS, independently cross-checked"}

def features(f):
    c=f.close
    return pd.DataFrame({"m126":c/c.shift(126)-1,"m252":c/c.shift(252)-1,
                         "vol":c.pct_change(fill_method=None).rolling(63,min_periods=63).std(ddof=1)*math.sqrt(DAYS)}).shift(1)

def signal_weights(frames):
    fs={s:features(frames[s]) for s in ELIGIBLE}
    idx=frames["SPY"].index
    weights=pd.DataFrame(0.0,index=idx,columns=SYMBOLS)
    complete=pd.Series(True,index=idx)
    for s in ELIGIBLE:
        complete &= np.isfinite(fs[s]).all(axis=1) & (fs[s].vol>0)
    for date in idx[complete]:
        ranked=[]
        for s in ELIGIBLE:
            q=fs[s].loc[date]
            if q.m126>1.04**(.5)-1 and q.m252>.04:
                ranked.append((-(q.m126+q.m252)/2,s))
        for _,s in sorted(ranked)[:3]:
            weights.loc[date,s]=min(.25,.10/fs[s].loc[date,"vol"])
    return weights,complete

def simulate(frames, strategy, bounds, cost, prepared=None):
    idx=frames["SPY"].loc[bounds[0]:bounds[1]].index
    if len(idx)<2: raise ValueError("insufficient segment")
    opens=np.column_stack([frames[s].loc[idx,"open"].to_numpy() for s in SYMBOLS])
    weights,complete = prepared if prepared is not None else signal_weights(frames)
    cov=float(complete.loc[idx[:-1]].mean()) if strategy=="rotation" else 1.0
    units=np.zeros(len(SYMBOLS)); cash=1.; equity=[1.]; returns=[]; exposures=[]
    turnover=fees=traded_notional=interest_total=market_pnl=0.; entries=0
    max_position=0.; min_cash_fraction=1.
    def observe(value, cash_value):
        nonlocal max_position,min_cash_fraction
        wealth=float(value.sum()+cash_value)
        if wealth<=0 or not math.isfinite(wealth): raise ValueError("invalid NAV")
        max_position=max(max_position,float(value.max()/wealth))
        min_cash_fraction=min(min_cash_fraction,float(cash_value/wealth))
    for i in range(len(idx)-1):
        holding=units*opens[i]; nav=float(holding.sum()+cash)
        if not math.isclose(nav,equity[-1],rel_tol=1e-10,abs_tol=1e-10): raise ValueError("mark mismatch")
        observe(holding,cash)
        target=None
        monthly=i==0 or idx[i].month!=idx[i-1].month
        if strategy=="spy_buy_hold" and i==0:
            target=np.array([float(s=="SPY") for s in SYMBOLS])
        elif strategy=="spy_75" and monthly:
            target=np.array([.75*float(s=="SPY") for s in SYMBOLS])
        elif strategy=="sectors_equal_75" and monthly:
            target=np.array([.75/len(ELIGIBLE) if s in ELIGIBLE else 0 for s in SYMBOLS])
        elif strategy=="rotation" and monthly:
            target=weights.loc[idx[i]].to_numpy()
        if target is not None:
            value,cash,traded,fee=rebalance(holding,target,nav,cost)
            entries += int(((units<=1e-14)&(value>1e-14)).sum())
            units=value/opens[i]; turnover+=traded/nav; fees+=fee; traded_notional+=traded
        invested=float((units*opens[i]).sum()); exposures.append(invested/(invested+cash))
        observe(units*opens[i],cash)
        if strategy=="cash_fixed_4pct":
            prior_cash=cash
            cash*=1.04**(1/DAYS)
            interest_total+=cash-prior_cash
        market_pnl+=float((units*opens[i+1]).sum())-invested
        observe(units*opens[i+1],cash)
        after=float((units*opens[i+1]).sum()+cash)
        if i==len(idx)-2:
            dollars=float((units*opens[i+1]).sum()); f=dollars*cost
            turnover+=dollars/after;fees+=f;traded_notional+=dollars;after-=f
        returns.append(after/nav-1);equity.append(after)
    arr=np.asarray(equity);r=np.asarray(returns);sd=float(r.std(ddof=1))
    if not math.isclose(fees,cost*traded_notional,rel_tol=1e-10,abs_tol=1e-10) or not math.isclose(arr[-1]-1,market_pnl+interest_total-fees,rel_tol=1e-10,abs_tol=1e-10):
        raise ValueError("fee or cash/market P&L reconciliation failed")
    return {"strategy":strategy,"start":str(idx[0].date()),"terminal":str(idx[-1].date()),"days":len(r),
            "coverage":cov,"entries":entries,"net_return":float(arr[-1]-1),
            "cagr":float(arr[-1]**(DAYS/len(r))-1),"sharpe":float(r.mean()/sd*math.sqrt(DAYS)) if sd>1e-12 else 0.0,
            "max_drawdown":float(np.max(1-arr/np.maximum.accumulate(arr))),
            "turnover":turnover,"fees":fees,"mean_exposure":float(np.mean(exposures)),
            "traded_notional_per_starting_nav":traded_notional,"market_pnl_per_starting_nav":market_pnl,
            "cash_interest_per_starting_nav":interest_total,"max_open_position_weight":max_position,
            "min_open_cash_fraction":min_cash_fraction,"cap_scope":"rebalance_target_only",
            "sharpe_defined":sd>1e-12}
def gate(base,stress,bench,segment):
    checks={"coverage":base["coverage"]>=.8,
            "entries":base["entries"]>=(2 if segment=="diagnostic_2026" else 6),
            "cash_hurdle":base["cagr"]>bench["cash_fixed_4pct"]["cagr"],
            "sharpe":base["sharpe"]>=.75,
            "drawdown":base["max_drawdown"]<=.25,
            "benchmark_sharpe":base["sharpe"]>max(bench["spy_buy_hold"]["sharpe"],bench["spy_75"]["sharpe"]),
            "stress_positive":stress["net_return"]>0}
    return {"checks":checks,"passed":all(checks.values())}
def run(frames,provenance):
    validate_calendar(frames)
    prepared=signal_weights(frames)
    out={}
    for label,bounds in SEGMENTS.items():
        x={s:{"base":simulate(frames,s,bounds,BASE,prepared),"stress":simulate(frames,s,bounds,STRESS,prepared)} for s in ("rotation",*BENCHMARKS)}
        x["gate"]=gate(x["rotation"]["base"],x["rotation"]["stress"],{s:x[s]["base"] for s in BENCHMARKS},label)
        out[label]=x
    return {"protocol":PROTOCOL,"mode":"SHADOW_ONLY_OFFLINE","execution_authority":"NONE",
            "price_only_research":True,"cash_policy":"idle cash earns zero; fixed 4% benchmark is an opportunity-cost sensitivity, not an investable historical return","fundamentals_verified":False,"xle_status":"WATCH_ONLY",
            "research_price_gates_passed":all(x["gate"]["passed"] for x in out.values()),
            "recommendation":"RESEARCH_ONLY_NOT_FUNDAMENTALLY_QUALIFIED",
            "provenance":provenance,"segments":out}
def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("data","manifest","output"): parser.add_argument("--"+name,type=Path,required=True)
    a=parser.parse_args(argv)
    if a.output.resolve() in {a.data.resolve(),a.manifest.resolve()}: parser.error("output overlaps input")
    try:
        frames,m=load_input(a.data,a.manifest)
        a.output.write_text(json.dumps(run(frames,m),sort_keys=True,indent=2,allow_nan=False)+"\n")
    except (OSError,TypeError,KeyError,ValueError,ArithmeticError) as e: parser.exit(2,f"research refused: {e}\n")
    return 0
if __name__=="__main__": raise SystemExit(main())
