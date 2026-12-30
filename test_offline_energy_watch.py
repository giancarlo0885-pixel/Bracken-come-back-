import hashlib
import offline_energy_watch as e
def record(path,day,pct):
    phrase="matching the five-year average" if pct==0 else f"{abs(pct)}% {'above' if pct>0 else 'below'} the five-year average"
    data=f"For the week ending December 18, 2026, U.S. data. Commercial crude oil inventories (excluding the Strategic Petroleum Reserve) increased 0.8 million barrels to 423.3 million barrels, {phrase}.".encode()
    (path/f"{day}.txt").write_bytes(data)
    return {"release_date":day,"observation_date":"2026-12-18","percent_vs_five_year_avg":pct,"commercial_crude_million_bbl":423.3,
            "source_url":f"https://www.eia.gov/petroleum/supply/weekly/archive/2026/{day.replace('-','_')}/download/summary.txt",
            "source_sha256":hashlib.sha256(data).hexdigest(),"original_verified":True}
def test_original_and_same_day_exclusion(tmp_path):
    old=record(tmp_path,"2026-12-23",0);new=record(tmp_path,"2026-12-30",-2)
    result=e.diagnose([old,new],tmp_path,"2026-12-30")
    assert result["release_date"]=="2026-12-23" and not result["scarcity_confirmed"]
    assert result["xle_status"]=="WATCH_ONLY" and result["execution_authority"]=="NONE"
    assert e.diagnose([old,new],tmp_path,"2026-12-31")["scarcity_confirmed"]
def test_invalid_latest_never_reuses_old(tmp_path):
    old=record(tmp_path,"2026-12-23",-2);new=record(tmp_path,"2026-12-30",-1)
    new["percent_vs_five_year_avg"]=-3
    result=e.diagnose([old,new],tmp_path,"2026-12-31")
    assert not result["scarcity_confirmed"] and result["reason"]=="SOURCE_CONTENT_MISMATCH"
    assert not e.diagnose([old],tmp_path,"2027-01-03")["scarcity_confirmed"]


def test_duplicate_crude_comparator_or_week_rejected(tmp_path):
    row=record(tmp_path,"2026-12-23",-2)
    path=tmp_path/"2026-12-23.txt"; raw=path.read_bytes()
    for suffix in [b" Commercial crude oil inventories (excluding the Strategic Petroleum Reserve) increased to 423.3 million barrels, 3% above the five-year average.", b" For the week ending December 25, 2026, another observation."]:
        tampered=raw+suffix;path.write_bytes(tampered);row["source_sha256"]=hashlib.sha256(tampered).hexdigest()
        result=e.diagnose([row],tmp_path,"2026-12-24")
        assert not result["scarcity_confirmed"] and result["reason"]=="AMBIGUOUS_OR_UNPARSEABLE_COMPARATOR"

def test_bool_and_cross_sentence_comparator_fail_closed(tmp_path):
    row=record(tmp_path,"2026-12-23",-1)
    path=tmp_path/"2026-12-23.txt"
    row["percent_vs_five_year_avg"]=True
    assert not e.diagnose([row],tmp_path,"2026-12-24")["scarcity_confirmed"]
    row["percent_vs_five_year_avg"]=-1
    raw=path.read_bytes().replace(b"increased 0.8 million barrels to",b"not reported. Gasoline stocks increased to")
    path.write_bytes(raw); row["source_sha256"]=hashlib.sha256(raw).hexdigest()
    assert not e.diagnose([row],tmp_path,"2026-12-24")["scarcity_confirmed"]
