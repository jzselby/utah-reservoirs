#!/usr/bin/env python3
"""Download simplified map shapes from Utah's UGRC ArcGIS services -> public/great-salt-lake/data/geometry.json

Run by hand; the shapes do not change."""
import json, os, sys, urllib.parse, urllib.request
B = "https://services1.arcgis.com/99lidPhWCzftIe9K/arcgis/rest/services/{}/FeatureServer/0/query"

def q(service, where, fields="*", offset=0.0015, extra=None):
    feats, start = [], 0
    while True:
        p = {"where": where, "outFields": fields, "outSR": 4326, "f": "json", "maxAllowableOffset": offset,
             "geometryPrecision": 4, "resultOffset": start, "resultRecordCount": 1000, "orderByFields": "1"}
        p.pop("orderByFields")
        if extra: p.update(extra)
        url = B.format(service) + "?" + urllib.parse.urlencode(p)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gsl-dashboard/1.0"}), timeout=120) as r:
            d = json.load(r)
        if "error" in d: raise SystemExit(d["error"])
        feats += d["features"]
        if not d.get("exceededTransferLimit"): break
        start += len(d["features"])
    return feats

def ring_area(r):
    return abs(sum(r[i][0]*r[i+1][1]-r[i+1][0]*r[i][1] for i in range(len(r)-1)))/2

out = {}
# full-pool shoreline at 4,200 ft
f = q("GSLShoreline", "ELEVATION=4200", "ELEVATION,Shape__Area")
rings = [r for x in f for r in x["geometry"]["rings"]]
rings = [r for r in rings if ring_area(r) > 2e-5]
out["shore4200"] = rings
print("4200 rings", len(rings), sum(len(r) for r in rings), file=sys.stderr)
# water surface from 2016 lidar
f = q("GSLWaterLevel2016", "1=1", "elev_ft,lake_arm,source", offset=0.001)
out["water2016"] = []
for x in f:
    rs = [r for r in x["geometry"]["rings"] if ring_area(r) > 1e-5]
    out["water2016"].append({"arm": x["attributes"]["lake_arm"], "ft": x["attributes"]["elev_ft"], "source": x["attributes"]["source"], "rings": rs})
    print(x["attributes"], len(rs), sum(len(r) for r in rs), file=sys.stderr)
# rivers
names = ["Bear River", "Weber River", "Jordan River", "Ogden River", "Malad River", "Logan River", "Little Bear River"]
out["rivers"] = {}
for n in names:
    f = q("UtahMajor_Streams", "GNIS_Name='%s'" % n, "GNIS_Name", offset=0.002)
    paths = [p for x in f for p in x["geometry"]["paths"]]
    out["rivers"][n] = paths
    print(n, len(paths), sum(len(p) for p in paths), file=sys.stderr)
# The Weber splits into two forks west of Hooper before reaching Ogden Bay; the major-streams
# layer stops at the split, so take the forks from the full NHD layer and draw them as the Weber.
# (Another "South Fork Weber River" exists in the Uintas, hence the longitude test.)
forks = q("UtahStreamsNHD", "GNIS_Name IN ('North Fork Weber River','South Fork Weber River')", "GNIS_Name", offset=0.002)
out["rivers"]["Weber River"] += [p for x in forks for p in x["geometry"]["paths"] if max(c[0] for c in p) < -112.1]
here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public", "great-salt-lake")
path = os.path.join(here, "data", "geometry.json")
json.dump(out, open(path, "w"), separators=(",", ":"))
print("wrote", path, os.path.getsize(path), file=sys.stderr)
