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

# ---- last miles to the lake, which the named layers leave out. Each is traced through the full
# NHD network from a USGS gauge to the edge of the lake footprint, by shortest connected path.
import heapq, math
from shapely.geometry import Polygon, Point
from shapely.ops import unary_union
FOOT = unary_union([Polygon(r).buffer(0) for r in out["shore4200"] if len(r) > 3])
KM = lambda a, b: math.hypot((a[0] - b[0]) * 84.4, (a[1] - b[1]) * 111)

def trace(box, start, via=None, label=""):
    """Shortest connected path from the node nearest `start` (lon, lat) to the lake footprint.
    `via` is a gauge the route must pass within 300 m of, so it follows the right channel."""
    feats = q("UtahStreamsNHD", "1=1", "GNIS_Name", offset=0.0006, extra={"geometry": box, "geometryType": "esriGeometryEnvelope", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects", "geometryPrecision": 5})
    key = lambda c: (round(c[0], 4), round(c[1], 4))
    adj = {}
    for f in feats:
        for p in f["geometry"]["paths"]:
            a, b = key(p[0]), key(p[-1])
            L = sum(KM(p[i], p[i + 1]) for i in range(len(p) - 1))
            adj.setdefault(a, []).append((b, L, p)); adj.setdefault(b, []).append((a, L, p[::-1]))
    near = lambda pt: min(adj, key=lambda n: KM(n, pt))
    def paths_from(src):
        nonlocal adj
        dist, prev, heap = {src: 0}, {}, [(0, src)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, 1e9): continue
            for v, L, p in adj[u]:
                if d + L < dist.get(v, 1e9): dist[v] = d + L; prev[v] = (u, p); heapq.heappush(heap, (d + L, v))
        return dist, prev
    def walk(prev, src, dst):
        segs = []
        while dst != src: u, p = prev[dst]; segs.append(p); dst = u
        return segs[::-1]
    src = near(start)
    dist, prev = paths_from(src)
    best = None
    # with a check gauge: try every network node within 300 m of it as a waypoint, keep the shortest whole route
    for mid in ([n for n in adj if KM(n, via) < 0.3 and n in dist] if via else [src]):
        d2, p2 = paths_from(mid) if via else (dist, prev)
        inside = [(d, n) for n, d in d2.items() if FOOT.contains(Point(n))]
        if inside:
            d, end = min(inside)
            total = (dist[mid] if via else 0) + d
            if best is None or total < best[0]: best = (total, (walk(prev, src, mid) if via else []) + walk(p2, mid, end), end)
    if best is None:
        print(label, "no connected path reaches the lake footprint; left as is", file=sys.stderr)
        return []
    total, segs, end = best
    # the waypoint can sit on a side loop; keep only the shortest way through the segments just found
    full = adj
    adj = {}
    for p in segs:
        a, b = key(p[0]), key(p[-1]); L = sum(KM(p[i], p[i + 1]) for i in range(len(p) - 1))
        adj.setdefault(a, []).append((b, L, p)); adj.setdefault(b, []).append((a, L, p[::-1]))
    dist, prev = paths_from(src)
    total, segs = dist[end], walk(prev, src, end)
    miss = min(KM(c, via) for p in segs for c in p) if via else 0
    assert miss < 0.5, f"{label}: route misses its check gauge by {miss:.2f} km"   # 0.5 km is under 3 px on the map
    print(label, "traced", len(segs), f"segments, {total:.1f} km, ends", end, f"; passes {miss*1000:.0f} m from its check gauge" if via else "", file=sys.stderr)
    return [[[round(c[0], 4), round(c[1], 4)] for c in p] for p in segs]

# Most Jordan water leaves the river at 2100 South in the Surplus Canal and reaches the south shore
# through Goggin Drain. Start at the Surplus Canal gauge and pass the Goggin Drain gauge.
out["rivers"]["Jordan River"] += trace("-112.30,40.70,-111.90,40.90", (-111.927361, 40.727556), (-112.1007767, 40.81661107), "Surplus Canal")
# The Weber's South Fork: the named line stops short of its gauge near Hooper.
south_end = min((c for p in out["rivers"]["Weber River"] for c in p if c[1] < 41.2 and c[0] < -112.1), key=lambda c: c[0])
out["rivers"]["Weber River"] += trace("-112.30,41.08,-112.10,41.26", tuple(south_end), None, "South Fork Weber")

here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public", "great-salt-lake")
path = os.path.join(here, "data", "geometry.json")
json.dump(out, open(path, "w"), separators=(",", ":"))
print("wrote", path, os.path.getsize(path), file=sys.stderr)
