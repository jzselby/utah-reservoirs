#!/usr/bin/env python3
"""Pull Great Salt Lake gauge data from USGS and write public/great-salt-lake/data/gauges.json.

    python lake.py

Run daily by .github/workflows/lake.yml.

Source: USGS National Water Information System daily values
(https://waterservices.usgs.gov). Recent values are provisional.
"""
import datetime as dt
import json
import os
import statistics
import sys
import urllib.request

DV = "https://waterservices.usgs.gov/nwis/dv/?format=json&sites={site}&parameterCd={param}&statCd=00003&startDT={start}&endDT={end}"
CFS_DAY_TO_AF = 1.983471  # one cubic foot per second for one day, in acre-feet

# Lake-level gauges (parameter 62614 = lake elevation above NGVD 1929, feet)
LEVELS = {
    "south": {"site": "10010000", "name": "South arm at Saltair Boat Harbor", "start": "1847-01-01"},
    "north": {"site": "10010100", "name": "North arm near Saline", "start": "1966-01-01"},
}

# Flow gauges (parameter 00060 = discharge, cubic feet per second)
FLOWS = {
    "bear": {"site": "10126000", "name": "Bear River near Corinne", "start": "1949-10-01"},
    "weber": {"site": "10141000", "name": "Weber River near Plain City", "start": "1949-10-01"},
    "jordan": {"site": "10171000", "name": "Jordan River at 1700 South", "start": "1949-10-01"},
    "surplus": {"site": "10170500", "name": "Surplus Canal at Salt Lake City", "start": "1949-10-01"},
    "goggin": {"site": "10172630", "name": "Goggin Drain near Magna", "start": "1963-10-01"},
    "lee": {"site": "10172640", "name": "Lee Creek near Magna", "start": "1971-10-01"},
    "farmington": {"site": "410401112134801", "name": "Farmington Bay outflow at causeway bridge", "start": "2003-10-01"},
}


def fetch(site, param, start, end):
    url = DV.format(site=site, param=param, start=start, end=end)
    req = urllib.request.Request(url, headers={"User-Agent": "gsl-dashboard/1.0", "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.load(r)
    out = []
    for ts in d["value"]["timeSeries"]:
        nodata = ts["variable"].get("noDataValue", -999999)
        for block in ts["values"]:
            for v in block["value"]:
                try:
                    x = float(v["value"])
                except (TypeError, ValueError):
                    continue
                if x == nodata or x < -9000:
                    continue
                out.append((v["dateTime"][:10], x))
    out.sort()
    # several series can overlap; keep the last value seen per day
    return list({d_: x for d_, x in out}.items())


def water_year(date):
    y, m = int(date[:4]), int(date[5:7])
    return y + 1 if m >= 10 else y


def monthly_mean(series):
    buckets = {}
    for d_, x in series:
        buckets.setdefault(d_[:7], []).append(x)
    return [[k, round(sum(v) / len(v), 2)] for k, v in sorted(buckets.items())]


def level_block(cfg, today):
    s = fetch(cfg["site"], "62614", cfg["start"], today)
    last_date, last = s[-1]
    by_date = dict(s)

    def ago(days):
        target = dt.date.fromisoformat(last_date) - dt.timedelta(days=days)
        for back in range(0, 15):
            k = (target - dt.timedelta(days=back)).isoformat()
            if k in by_date:
                return by_date[k]
        return None

    lo = min(s, key=lambda t: t[1])
    hi = max(s, key=lambda t: (t[1], t[0]))  # on a tie, the most recent date
    cutoff = (dt.date.fromisoformat(last_date) - dt.timedelta(days=3 * 365)).isoformat()
    return {
        "site": cfg["site"], "name": cfg["name"],
        "latest": {"date": last_date, "ft": last},
        "weekAgo": ago(7), "monthAgo": ago(30), "yearAgo": ago(365),
        "recordLow": {"date": lo[0], "ft": lo[1]},
        "recordHigh": {"date": hi[0], "ft": hi[1]},
        "firstDate": s[0][0], "count": len(s),
        "monthly": monthly_mean(s),
        "daily": [[d_, x] for d_, x in s if d_ >= cutoff],
    }


def flow_block(cfg, today):
    s = fetch(cfg["site"], "00060", cfg["start"], today)
    last_date, last = s[-1]
    # water-year volumes, only for years with a near-complete record
    wy = {}
    for d_, x in s:
        wy.setdefault(water_year(d_), []).append(x)
    annual = []
    for y, vals in sorted(wy.items()):
        if len(vals) >= 350:
            annual.append([y, round(sum(vals) * CFS_DAY_TO_AF * 365.25 / len(vals))])
    cur_wy = water_year(last_date)
    # day-of-year median over the record, for "normal for this date"
    doy = {}
    for d_, x in s:
        doy.setdefault(d_[5:], []).append(x)
    med = {k: statistics.median(v) for k, v in doy.items() if len(v) >= 10}
    cutoff = (dt.date.fromisoformat(last_date) - dt.timedelta(days=365)).isoformat()
    daily = [[d_, x, round(med.get(d_[5:], 0), 1)] for d_, x in s if d_ > cutoff]
    last30 = [x for d_, x in s[-30:]]
    med30 = [med[d_[5:]] for d_, x in s[-30:] if d_[5:] in med]
    complete = [v for y, v in annual]
    recent = [v for y, v in annual if y >= cur_wy - 10]
    return {
        "site": cfg["site"], "name": cfg["name"],
        "latest": {"date": last_date, "cfs": last},
        "normalToday": round(med.get(last_date[5:], 0), 1),
        "mean30": round(sum(last30) / len(last30), 1),
        "normal30": round(sum(med30) / len(med30), 1) if med30 else None,
        "annual": annual,
        "annualMedian": round(statistics.median(complete)) if complete else None,
        "annualMean": round(sum(complete) / len(complete)) if complete else None,
        "recent10Mean": round(sum(recent) / len(recent)) if recent else None,
        "firstYear": annual[0][0] if annual else None,
        "daily": daily,
    }


def main():
    today = dt.date.today().isoformat()
    out = {"generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "levels": {}, "flows": {}}
    for k, cfg in LEVELS.items():
        print("level", k, file=sys.stderr)
        out["levels"][k] = level_block(cfg, today)
    for k, cfg in FLOWS.items():
        print("flow", k, file=sys.stderr)
        out["flows"][k] = flow_block(cfg, today)
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "public", "great-salt-lake", "data", "gauges.json")
    with open(path, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print("wrote", path, os.path.getsize(path), "bytes", file=sys.stderr)


if __name__ == "__main__":
    main()
