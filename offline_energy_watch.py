"""Read-only diagnostic of original EIA weekly archive text; never grants execution."""
from datetime import date,datetime
from pathlib import Path
import argparse
import hashlib
import json
import math
import re

def diagnose(rows, raw_dir, decision_date):
    result={"decision_date":decision_date,"scarcity_confirmed":False,"xle_status":"WATCH_ONLY","execution_authority":"NONE"}
    try:
        decision=date.fromisoformat(decision_date)
        past=[(date.fromisoformat(x["release_date"]),x) for x in rows if date.fromisoformat(x["release_date"])<decision]
        if not past:return {**result,"reason":"NO_PRIOR_RELEASE"}
        latest=max(d for d,_ in past)
        matches=[x for d,x in past if d==latest]
        if len(matches)!=1:return {**result,"reason":"CONFLICTING_RELEASE"}
        row=matches[0]; observed=date.fromisoformat(row["observation_date"])
        if not 0<(decision-latest).days<=10 or not 0<=(latest-observed).days or not 0<(decision-observed).days<=21:
            return {**result,"reason":"STALE_OR_INVALID_RELEASE"}
        expected=f"https://www.eia.gov/petroleum/supply/weekly/archive/{latest.year}/{latest:%Y_%m_%d}/download/summary.txt"
        raw=(Path(raw_dir)/f"{latest}.txt").read_bytes()
        if row.get("original_verified") is not True or row["source_url"]!=expected or hashlib.sha256(raw).hexdigest()!=row["source_sha256"]:
            return {**result,"reason":"UNVERIFIED_ORIGINAL"}
        text=" ".join(raw.decode("utf-8").split())
        obs_matches=list(re.finditer(r"week ending ([A-Za-z]+ \d+, \d{4})",text,re.I))
        crude_matches=list(re.finditer(r"Commercial crude oil inventories \(excluding the Strategic Petroleum Reserve\)(?:(?!\.\s).)*? to ([\d.]+) million barrels, (matching the five-year average|([\d.]+)% (above|below) the five-year average)\.",text,re.I))
        # A second mention could be an alternative/contradictory value even
        # when only one is parseable. Never select the first convenience match.
        mentions=re.findall(r"Commercial crude oil inventories \(excluding the Strategic Petroleum Reserve\)",text,re.I)
        if len(obs_matches)!=1 or len(crude_matches)!=1 or len(mentions)!=1:
            return {**result,"reason":"AMBIGUOUS_OR_UNPARSEABLE_COMPARATOR"}
        obs,crude=obs_matches[0],crude_matches[0]
        obs_date=datetime.strptime(obs.group(1),"%B %d, %Y").date()
        pct=0.0 if crude.group(2).lower().startswith("matching") else float(crude.group(3))*(1 if crude.group(4).lower()=="above" else -1)
        volume=float(crude.group(1))
        claimed_pct=row["percent_vs_five_year_avg"];claimed_volume=row["commercial_crude_million_bbl"]
        if (obs_date!=observed or not math.isfinite(pct) or not math.isfinite(volume) or volume<=0
                or type(claimed_pct) not in (int,float) or type(claimed_volume) not in (int,float)
                or pct!=claimed_pct or volume!=claimed_volume):
            return {**result,"reason":"SOURCE_CONTENT_MISMATCH"}
        return {**result,"scarcity_confirmed":pct<0,"reason":"BELOW_SEASONAL_AVERAGE" if pct<0 else "NOT_BELOW_SEASONAL_AVERAGE",
                "release_date":str(latest),"observation_date":str(observed),"percent_vs_five_year_avg":pct,
                "commercial_crude_million_bbl":float(crude.group(1)),"source_url":expected,"source_sha256":row["source_sha256"]}
    except (ValueError,TypeError,KeyError,OSError,UnicodeError):
        return {**result,"reason":"MISSING_OR_INVALID_EVIDENCE"}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest",type=Path,required=True);p.add_argument("--raw-dir",type=Path,required=True)
    p.add_argument("--decision-date",required=True)
    a=p.parse_args()
    try: rows=json.loads(a.manifest.read_text())
    except (OSError,ValueError): rows=[]
    print(json.dumps(diagnose(rows,a.raw_dir,a.decision_date),indent=2))
if __name__=="__main__":main()
