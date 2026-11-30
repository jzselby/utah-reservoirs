#!/usr/bin/env python3
"""Build the map's satellite base and measure open water from Sentinel-2 L2A.

    python lake_satellite.py latest        # newest pass in the past 75 days with every tile nearly cloud-free
    python lake_satellite.py 2026-11-12    # a specific date

Writes public/great-salt-lake/data/lake.jpg (true colour, in the page's map projection),
water.json (the open-water outline the diagram map draws) and
satellite.json beside it (scene date, water area inside the 4,200 ft shoreline).
.github/workflows/lake_satellite.yml runs "latest" every three months, started by the Worker's cron.
Nothing is written if no clear pass is found, if part of the lake is missing from the image, or if
the measured water area jumps more than 20% from the last run (a sign of ice, haze or shadow).
Needs: pip install rasterio numpy pillow scipy shapely
Imagery: Copernicus Sentinel-2 via the Element 84 Earth Search STAC on AWS.
"""
import datetime as dt
import json, os, sys, urllib.request
import numpy as np
os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
if os.path.exists("/root/.ccr/ca-bundle.crt"): os.environ.setdefault("CURL_CA_BUNDLE", "/root/.ccr/ca-bundle.crt")
import rasterio
from rasterio.warp import reproject, Resampling
from rasterio.transform import from_bounds
from rasterio.features import rasterize
from PIL import Image

LON0, LON1, LAT0, LAT1 = -113.14, -111.78, 41.88, 40.60   # must match P in public/great-salt-lake/index.html
W, H = 1600, 2000
HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public", "great-salt-lake")
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
FORCE = "--force" in sys.argv
date = ARGS[0]
out_prefix = ARGS[1] if len(ARGS) > 1 else os.path.join(HERE, "data", "lake")
TILES = {"12TUK", "12TUL", "12TUM", "12TVK", "12TVL", "12TVM"}   # the six Sentinel-2 tiles the map covers
MAX_CLOUD = 5.0

def search(start, end):
    body = {"collections": ["sentinel-2-l2a"], "bbox": [LON0, LAT1, LON1, LAT0],
            "datetime": f"{start}T00:00:00Z/{end}T23:59:59Z", "limit": 500}
    req = urllib.request.Request("https://earth-search.aws.element84.com/v1/search", json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=90))["features"]

def tile(f): return f["properties"].get("grid:code", "")[-5:]
def nodata(f): return f["properties"].get("s2:nodata_pixel_percentage", 0)

if date == "latest":
    today = dt.date.today()
    by_day = {}
    for f in search((today - dt.timedelta(days=75)).isoformat(), today.isoformat()):
        by_day.setdefault(f["properties"]["datetime"][:10], []).append(f)
    clear = [d for d, fs in by_day.items()
             if {tile(f) for f in fs} >= TILES and all(f["properties"].get("eo:cloud_cover", 100) < MAX_CLOUD for f in fs)]
    if not clear:
        print("No pass in the past 75 days has all six tiles under", MAX_CLOUD, "% cloud; nothing changed.", file=sys.stderr)
        sys.exit(0)
    date = max(clear)
    print("latest clear pass:", date, file=sys.stderr)
    _prev = os.path.join(os.path.dirname(out_prefix), "satellite.json")
    if os.path.exists(_prev) and json.load(open(_prev)).get("date") == date and not FORCE:
        print("Already on the newest clear pass; nothing changed.", file=sys.stderr)
        sys.exit(0)
    items = by_day[date]
else:
    items = search(date, date)
# one scene per tile: where two satellites passed the same day, keep the one with the fuller swath
best = {}
for f in items:
    if tile(f) not in best or nodata(f) < nodata(best[tile(f)]): best[tile(f)] = f
# least no-data last so the fullest tile wins where tiles overlap
items = sorted(best.values(), key=nodata, reverse=True)
print(len(items), "scenes", [f["id"] for f in items], file=sys.stderr)

dst_t = from_bounds(LON0, LAT1, LON1, LAT0, W, H)
def mosaic(asset, bands, dtype):
    out = np.zeros((bands, H, W), dtype)
    for f in items:
        href = f["assets"][asset]["href"]
        with rasterio.open(href) as src:
            tmp = np.zeros((bands, H, W), dtype)
            for b in range(bands):
                reproject(rasterio.band(src, b + 1), tmp[b], dst_transform=dst_t, dst_crs="EPSG:4326",
                          resampling=Resampling.average if dtype != np.uint8 else Resampling.bilinear, src_nodata=0, dst_nodata=0)
            ok = tmp.max(axis=0) > 0
            out[:, ok] = tmp[:, ok]
        print(" ", asset, f["id"], file=sys.stderr)
    return out

rgb = mosaic("visual", 3, np.uint8)

# ---- open water: near-infrared is almost fully absorbed by water, bright on salt and soil
nir = mosaic("nir", 1, np.float32)[0]
from scipy import ndimage
water = (nir > 0) & (nir < 900)
lab, k = ndimage.label(water)
sizes = ndimage.sum(water, lab, range(1, k + 1))
main = lab == (int(np.argmax(sizes)) + 1)          # the connected main lake, both arms
lat = LAT0 - (np.arange(H) + .5) * (LAT0 - LAT1) / H
km2 = ((LON1 - LON0) / W * 111.32 * np.cos(np.radians(lat))) * ((LAT0 - LAT1) / H * 110.95)
sqmi = lambda m: float((m * km2[:, None]).sum() / 2.58999)
geo = json.load(open(os.path.join(HERE, "data", "geometry.json")))
par = np.zeros((H, W), int)
for r in geo["shore4200"]:
    par += rasterize([({"type": "Polygon", "coordinates": [r]}, 1)], out_shape=(H, W), transform=dst_t, fill=0, dtype="uint8")
shore = par % 2 == 1
row_causeway = int((LAT0 - 41.2205) / (LAT0 - LAT1) * H)
north = main.copy(); north[row_causeway:] = False
south = main.copy(); south[:row_causeway] = False
def main_at(t):
    w = (nir > 0) & (nir < t); l, kk = ndimage.label(w); sz = ndimage.sum(w, l, range(1, kk + 1)); return sqmi(l == int(np.argmax(sz)) + 1)
res = {"date": date, "scenes": [f["id"] for f in items],
       "mainLakeSqMi": round(sqmi(main)), "northSqMi": round(sqmi(north)), "southSqMi": round(sqmi(south)),
       "rangeSqMi": [round(main_at(600)), round(main_at(1200))],
       "footprint4200SqMi": round(sqmi(shore)), "method": "Sentinel-2 near-infrared band (B08) below 0.09 reflectance, largest connected water body"}
print(res, file=sys.stderr)

# ---- refuse to publish a bad pass
sat_path = os.path.join(os.path.dirname(out_prefix), "satellite.json")
covered = float(((nir > 0) & shore).sum()) / float(shore.sum())
if covered < 0.995:
    sys.exit(f"Only {covered:.1%} of the lake is inside the image for {date}; nothing written.")
if os.path.exists(sat_path) and not FORCE:
    prev = json.load(open(sat_path))
    change = abs(res["mainLakeSqMi"] - prev["mainLakeSqMi"]) / prev["mainLakeSqMi"]
    if change > 0.20:
        sys.exit(f"Water area {res['mainLakeSqMi']} sq mi is {change:.0%} off the last run ({prev['mainLakeSqMi']}, {prev.get('date')}); "
                 "nothing written. Check the image, then rerun with --force if it is right.")

# ---- trace open water into outlines for the diagram map
from rasterio.features import shapes
from shapely.geometry import shape, box, Polygon
from shapely.ops import unary_union
clean = ndimage.binary_closing(ndimage.binary_opening(water, iterations=1), iterations=2)
clab, ck = ndimage.label(clean)
csizes = ndimage.sum(clean, clab, range(1, ck + 1))
corder = np.argsort(csizes)[::-1]
def outline(mask):
    parts = [shape(g) for g, v in shapes(mask.astype("uint8"), mask=mask, transform=dst_t) if v == 1]
    return unary_union(parts).buffer(0.0012).buffer(-0.0012).simplify(0.0012)
def rings(g):
    polys = [g] if g.geom_type == "Polygon" else [p for p in getattr(g, "geoms", []) if p.geom_type == "Polygon"]
    out = []
    for p in polys:
        if p.area < 3e-5: continue
        out.append([[round(x, 4), round(y, 4)] for x, y in p.exterior.coords])
        out += [[[round(x, 4), round(y, 4)] for x, y in h.coords] for h in p.interiors if Polygon(h).area > 2e-5]
    return out
lake = outline(clab == corder[0] + 1)
foot = unary_union([Polygon(r).buffer(0) for r in geo["shore4200"] if len(r) > 3]).buffer(0.01)
other = []
for i in corder[1:40]:
    if csizes[i] > 900:                       # ponds and bays larger than about 1.7 sq mi
        g = outline(clab == i + 1)
        if g.intersects(foot): other += rings(g)
# North arm: north of the railroad causeway and west of Promontory. Water north of the causeway
# line but east of Promontory is Bear River Bay, which drains to the south arm; draw it as a bay.
PROMONTORY = -112.46
other += rings(lake.intersection(box(PROMONTORY, 41.2205, -111, 43)))
wat = {"date": date, "north": rings(lake.intersection(box(-114, 41.2205, PROMONTORY, 43))),
       "south": rings(lake.intersection(box(-114, 40, -111, 41.2205))), "other": other}
if not wat["north"] or not wat["south"]:
    sys.exit("Could not trace both arms of the lake; nothing written.")
Image.fromarray(np.transpose(rgb, (1, 2, 0))).save(out_prefix + ".jpg", quality=82, optimize=True, progressive=True)
json.dump(res, open(sat_path, "w"), indent=1)
json.dump(wat, open(os.path.join(os.path.dirname(out_prefix), "water.json"), "w"), separators=(",", ":"))
print("water.json", {k: len(v) for k, v in wat.items() if k != "date"}, file=sys.stderr)
