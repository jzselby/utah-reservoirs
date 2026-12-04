# Utah reservoir levels

A public web page showing how full Utah's major reservoirs are, with comparisons to last week, last year and the 1991-2020 typical level for the date. The page is a single static file (`public/index.html`) that reads `public/data/site.json`.

## How data flows

1. A GitHub Actions workflow runs `collect.py` on a schedule (several times a day).
2. The collector writes JSON under `public/data/` and commits any change, so every update is recorded in the repository history.
3. Cloudflare builds on each push (`npx wrangler deploy`) and serves the `public/` directory as static assets.

## Run locally

```
python collect.py --dry-run       # fetch and validate without writing files
python -m http.server -d public   # then open http://localhost:8000
```

## Data feeds

- USDA NRCS Air and Water Database REST API: https://wcc.sc.egov.usda.gov/awdbRestApi/swagger-ui/index.html
- Bureau of Reclamation reservoir data: https://www.usbr.gov/uc/water/hydrodata/reservoir_data/site_map.html

Published files: `data/site.json` (what the page loads) and `data/history/{id}.json` (full history per reservoir).

## Local weather page (newspaper edition)

`public/weather/index.html` reads `public/data/weather.json`, written by `python weather.py` (`--dry-run` prints a summary, `--now <ISO time>` replays a moment). The page is a once-a-day edition prepared in the evening, not a live feed. The edition date E is the America/Denver date of (now + 8 hours): a run from 4 p.m. on day D to 4 p.m. on D+1 makes the edition for D+1 (the scheduled run is about 6:11 p.m. Mountain).

- Forecasts, the Utah map, ski snow, air quality, sun and moon are for E.
- The almanac and the "Utah <weekday>" table are for E-1, the day of preparation, with figures up to press time (`through` marks a partial day). Sources, in order: the NWS climate report (CLI) for Salt Lake City, Cedar City, Moab and Vernal; NWS station observations (normals, records and year totals from ACIS); ACIS for the last complete day. The NWS RTP product is tried first for airports but api.weather.gov currently lists none.
- Rivers are read at press time; reservoirs are copied from `public/data/site.json` into the `reservoirs` section.
- Without `AIRNOW_API_KEY` the previous air-quality forecast (under 24 hours old) is carried forward.
- Cities and stations are in `weather_config.json`; tests are in `tests/test_weather.py` (`python -m pytest -q`).

## Great Salt Lake page

`public/great-salt-lake/index.html` is served at `jzselby.com/great-salt-lake/` (and at `greatsaltlake.jzselby.com` if that hostname is added to the Worker). It reads four files in `public/great-salt-lake/data/`:

- `gauges.json`: USGS lake levels and river flows, written by `python lake.py`. `.github/workflows/lake.yml` runs it once a day, started by the Worker's daily cron.
- `facts.json`: the policy figures, labels and sources. Edited by hand; every number in the lower half of the page comes from here.
- `lake.jpg`, `water.json` and `satellite.json`: the satellite image, the traced water outline the map draws, and the open-water estimate. Written by `python lake_satellite.py latest`, which picks the newest pass with every tile nearly cloud-free (needs `pip install rasterio numpy pillow scipy shapely`). `.github/workflows/lake_satellite.yml` runs it on the 1st of February, May, August and November, started by the Worker's cron. It writes nothing, and the job fails, if the lake is partly missing from the image or the water area moves more than 20% from the last run; check the image and rerun with a date and `--force` if the change is real.
- `geometry.json`: the 4,200-foot shoreline and river lines from UGRC, written by `python lake_geometry.py`. Run by hand; the shapes do not change.

## Add a reservoir

Edit `reservoirs.json`, then run `python collect.py --backfill` to pull its history. Commit the changes in `reservoirs.json` and `public/data/`.

## Deploy

`wrangler.jsonc` configures a static-assets-only Worker. Its `name` must match the Worker's name in the Cloudflare dashboard.

## The scheduler

GitHub's own scheduler starts runs hours late for this account, or not at all, so every timed job is started by this Worker's Cloudflare cron instead (`src/worker.js`, `triggers` in `wrangler.jsonc`). That covers this repository's jobs and the other sites':

| Job | Repository | When (Utah time) |
| --- | --- | --- |
| Reservoirs | here, `update.yml` | every three hours at 11 past |
| Weather edition, lake gauges | here, `weather.yml`, `lake.yml` | once a day, 6:11 p.m. standard time (7:11 p.m. in summer) |
| Lake outline from satellite | here, `lake_satellite.yml` | the 1st of February, May, August and November |
| Legislature tracker | `jzselby/utah-leg`, `sync.yml` | every hour at 21 past, 6 a.m. to 11 p.m. |
| Civic Scout briefing | `jzselby/civic-scout`, `daily.yml` | 7:21 a.m.; tried again at 8:21 and 9:21, which do nothing once the day's briefing exists |
| Ski conditions | `jzselby/utahski`, `refresh-data.yml` | every hour at 21 past, 5 a.m. to 9 p.m. |

To add a job in another repository, add a line to `BY_UTAH_HOUR` in `src/worker.js`; its workflow needs `workflow_dispatch` with a boolean input named `scheduled`.

The Worker needs a secret named `GITHUB_TOKEN` (Cloudflare dashboard → the Worker → Settings → Variables and Secrets): a GitHub fine-grained token with **Actions: read and write** on each repository in the table. If that token expires or loses a repository, the jobs stop without any error on GitHub; the failed starts show in the Worker's logs (Cloudflare dashboard → the Worker → Logs), and each start that works is logged as `started <repository> <workflow>`.

    node --test tests/test_worker.mjs     # which jobs each cron line starts, in winter and summer
