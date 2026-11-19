# Utah reservoir levels

A public web page showing how full Utah's ten largest reservoirs are, with comparisons to last week, last year and the 1991-2020 typical level for the date. The page is a single static file (`public/index.html`) that reads `public/data/site.json`.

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

## Add a reservoir

Edit `reservoirs.json`, then run `python collect.py --backfill` to pull its history. Commit the changes in `reservoirs.json` and `public/data/`.

## Deploy

`wrangler.jsonc` configures a static-assets-only Worker. Its `name` must match the Worker's name in the Cloudflare dashboard.
