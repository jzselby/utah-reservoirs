#!/usr/bin/env python3
"""Build the map's satellite base and measure open water from Sentinel-2 L2A.

    python lake_satellite.py 2026-11-12

Writes public/great-salt-lake/data/lake.jpg (true colour, in the page's map projection) and
satellite.json beside it (scene date, water area inside the 4,200 ft shoreline).
Run by hand when a newer cloud-free pass is wanted; not scheduled.
Needs: pip install rasterio numpy pillow scipy
Imagery: Copernicus Sentinel-2 via the Element 84 Earth Search STAC on AWS.
"""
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
date = sys.argv[1]
out_prefix = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "data", "lake")

body = {"collections": ["sentinel-2-l2a"], "bbox": [LON0, LAT1, LON1, LAT0],
        "datetime": f"{date}T00:00:00Z/{date}T23:59:59Z", "limit": 50}
req = urllib.request.Request("https://earth-search.aws.element84.com/v1/search", json.dumps(body).encode(), {"Content-Type": "application/json"})
items = json.load(urllib.request.urlopen(req, timeout=60))["features"]
# least no-data first so the fullest tile wins where tiles overlap
items.sort(key=lambda f: f["properties"].get("s2:nodata_pixel_percentage", 0), reverse=True)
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
Image.fromarray(np.transpose(rgb, (1, 2, 0))).save(out_prefix + ".jpg", quality=82, optimize=True, progressive=True)
print("wrote", out_prefix + ".jpg", os.path.getsize(out_prefix + ".jpg"), file=sys.stderr)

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
json.dump(res, open(os.path.join(os.path.dirname(out_prefix), "satellite.json"), "w"), indent=1)
print(res, file=sys.stderr)
