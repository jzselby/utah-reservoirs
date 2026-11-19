#!/usr/bin/env python3
"""Collect Utah reservoir storage into public/data (history files + site.json).

    python collect.py              daily update (trailing window, spike guard on)
    python collect.py --backfill   rebuild full history from scratch
    python collect.py --dry-run    print the summary, write nothing

Pure data handling lives in the functions above the "Network" section so the
tests need no network. Files are written only when their bytes change, and no
run timestamp is stored, so a re-run on unchanged upstream data is a no-op.
"""
from __future__ import annotations

import argparse
import calendar
import http.client
import json
import math
import statistics
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "reservoirs.json"
DATA_DIR = ROOT / "public" / "data"

USER_AGENT = "utah-reservoirs-collector"
NRCS_URL = "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data"
USBR_URL = "https://www.usbr.gov/uc/water/hydrodata/reservoir_data/{site}/json/17.json"
NRCS_DOCS_URL = "https://wcc.sc.egov.usda.gov/awdbRestApi/swagger-ui/index.html"

DAILY_WINDOW_DAYS = 60
MONTHLY_WINDOW_MONTHS = 12
MAX_CAPACITY_RATIO = 1.2     # anything above this is a sensor/data error
SPIKE_RATIO = 0.10           # day-to-day change (share of capacity) needing confirmation
DAILY_STALE_DAYS = 5
MONTHLY_STALE_DAYS = 75
SERIES_YEARS = 5
TYPICAL_YEARS = (1991, 2020)
TYPICAL_MIN_YEARS = 10
TYPICAL_SMOOTH_DAYS = 7  # each side of the date
NEARBY_DAYS = 3
EPOCH = date(1900, 1, 1)


@dataclass(frozen=True)
class Reservoir:
    id: str
    name: str
    location: str
    nrcs: str
    usbr: str | None
    capacity_af: int
    cadence: str  # "daily" | "monthly"

    @property
    def daily(self) -> bool:
        return self.cadence == "daily"


@dataclass
class FeedData:
    """Raw (uncleaned) feed results. Empty dicts mean the feed failed or had nothing."""
    nrcs_daily: dict[str, dict[date, object]] = field(default_factory=dict)
    # triplet -> (values keyed by first-of-month, {month: nrcs median})
    nrcs_monthly: dict[str, tuple[dict[date, object], dict[int, int]]] = field(default_factory=dict)
    usbr: dict[str, dict[date, object]] = field(default_factory=dict)  # site id -> daily values


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config(path: Path = CONFIG_PATH) -> list[Reservoir]:
    return [Reservoir(**row) for row in json.loads(path.read_text(encoding="utf-8"))]


# --------------------------------------------------------------------------
# Date helpers. Monthly series are keyed by the first day of the month.
# --------------------------------------------------------------------------

def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def add_months(d: date, n: int) -> date:
    index = d.year * 12 + d.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def years_before(d: date, n: int) -> date:
    try:
        return d.replace(year=d.year - n)
    except ValueError:  # Feb 29
        return d.replace(year=d.year - n, day=28)


def days(start: date, end: date):
    for i in range((end - start).days + 1):
        yield start + timedelta(days=i)


def months(start: date, end: date):
    cur = start
    while cur <= end:
        yield cur
        cur = add_months(cur, 1)


# --------------------------------------------------------------------------
# Parsing feed payloads
# --------------------------------------------------------------------------

def parse_nrcs_daily(payload: list) -> dict[str, dict[date, object]]:
    out: dict[str, dict[date, object]] = {}
    for station in payload:
        values = {}
        for block in station.get("data", []):
            for row in block.get("values", []):
                values[date.fromisoformat(row["date"][:10])] = row.get("value")
        if values:
            out[station["stationTriplet"]] = values
    return out


def parse_nrcs_monthly(payload: list) -> dict[str, tuple[dict[date, object], dict[int, int]]]:
    out = {}
    for station in payload:
        values: dict[date, object] = {}
        medians: dict[int, int] = {}
        for block in station.get("data", []):
            # Rows are chronological, so later years overwrite: "latest medians".
            for row in block.get("values", []):
                values[date(row["year"], row["month"], 1)] = row.get("value")
                if isinstance(row.get("median"), (int, float)):
                    medians[row["month"]] = round(row["median"])
        if values:
            out[station["stationTriplet"]] = (values, medians)
    return out


def parse_usbr(payload: dict) -> dict[date, object]:
    return {date.fromisoformat(row[0][:10]): row[1] for row in payload.get("data", [])}


# --------------------------------------------------------------------------
# Validation and merging
# --------------------------------------------------------------------------

def clean_values(raw: dict, capacity: int) -> dict:
    """Drop null/non-numeric/negative/implausibly large values; round to int AF."""
    out = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not math.isfinite(value) or value < 0 or value > MAX_CAPACITY_RATIO * capacity:
            continue
        out[key] = round(value)
    return out


def merge_history(history: dict, incoming: dict, capacity: int, spike_guard: bool):
    """Overlay incoming readings on history.

    Returns (merged, held) where held lists (key, value, reason) for readings the
    spike guard refused. A big jump is only believed once the next incoming
    reading lands within the same threshold of it, so an unconfirmed jump on the
    newest day waits for the next run. Held readings leave history untouched.
    """
    clean = clean_values(incoming, capacity)
    keys = sorted(clean)
    threshold = SPIKE_RATIO * capacity
    earlier = [k for k in history if keys and k < keys[0]]
    prev_key = max(earlier) if earlier else None
    prev = history[prev_key] if prev_key is not None else None

    accepted, held = {}, []
    for i, key in enumerate(keys):
        value = clean[key]
        if spike_guard and prev is not None and abs(value - prev) > threshold:
            following = clean[keys[i + 1]] if i + 1 < len(keys) else None
            if following is None or abs(following - value) > threshold:
                held.append((key, value, f"change of {value - prev:+,} AF from {prev_key.isoformat()} "
                                         f"exceeds {SPIKE_RATIO:.0%} of capacity and is not yet confirmed by a later reading"))
                continue
        accepted[key] = value
        prev, prev_key = value, key
    return {**history, **accepted}, held


def pick_daily_incoming(nrcs: dict, usbr: dict, union_all: bool) -> dict:
    """NRCS is primary; USBR fills in when NRCS is missing or behind (or always, for backfill)."""
    if usbr and (union_all or not nrcs or max(usbr) > max(nrcs)):
        return {**usbr, **nrcs}
    return nrcs


def merge_feeds(reservoirs, histories, medians, feeds: FeedData, today: date,
                window_start: date | None, backfill: bool):
    """Apply all feeds. Returns (histories, medians, flags, n_reservoirs_with_data).

    `histories` is {id: {date: int}}; it is not mutated. In backfill mode the
    existing history is ignored, except for a reservoir that came back empty.
    """
    histories = dict(histories)
    medians = dict(medians)
    flags, with_data = [], 0
    for r in reservoirs:
        base = {} if backfill else histories.get(r.id, {})
        if r.daily:
            nrcs = clean_values(feeds.nrcs_daily.get(r.nrcs, {}), r.capacity_af)
            usbr = clean_values({d: v for d, v in feeds.usbr.get(r.usbr, {}).items()
                                 if window_start is None or d >= window_start}, r.capacity_af)
            incoming = pick_daily_incoming(nrcs, usbr, union_all=backfill)
        else:
            values, new_medians = feeds.nrcs_monthly.get(r.nrcs, ({}, {}))
            # A month's value is its end-of-month reading, so unfinished months don't count.
            incoming = {k: v for k, v in values.items() if month_end(k) <= today}
            if new_medians:
                medians[r.id] = {**({} if backfill else medians.get(r.id, {})), **new_medians}
        if not clean_values(incoming, r.capacity_af):
            continue
        with_data += 1
        merged, held = merge_history(base, incoming, r.capacity_af, spike_guard=r.daily and not backfill)
        histories[r.id] = merged
        flags += [{"id": r.id, "date": d.isoformat(), "value": v, "reason": why} for d, v, why in held]
    return histories, medians, flags, with_data


# --------------------------------------------------------------------------
# History file serialization
# --------------------------------------------------------------------------

def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def serialize_history(r: Reservoir, values: dict[date, int], medians: dict[int, int] | None = None) -> str:
    """One line of values per calendar year, so a daily update touches one line of the diff."""
    first, last = min(values), max(values)
    keys = days(first, last) if r.daily else months(first, last)
    by_year: dict[int, list[str]] = {}
    for key in keys:
        by_year.setdefault(key.year, []).append("null" if key not in values else str(values[key]))
    lines = ",\n".join(",".join(cells) for cells in by_year.values())
    parts = [
        f'"id": {_json(r.id)}',
        f'"name": {_json(r.name)}',
        '"unit": "acre-feet"',
        f'"cadence": "{r.cadence}"',
        f'"start": "{first.isoformat() if r.daily else first.strftime("%Y-%m")}"',
    ]
    if not r.daily:
        by_month = {str(m): medians[m] for m in sorted(medians or {})}
        parts.append(f'"nrcs_median_by_month": {_json(by_month)}')
    parts.append(f'"values": [\n{lines}\n]')
    return "{\n" + ",\n".join(parts) + "\n}\n"


def parse_history(text: str) -> tuple[dict[date, int], dict[int, int]]:
    doc = json.loads(text)
    daily = doc["cadence"] == "daily"
    start = date.fromisoformat(doc["start"] if daily else doc["start"] + "-01")
    values = {}
    for i, v in enumerate(doc["values"]):
        if v is not None:
            values[start + timedelta(days=i) if daily else add_months(start, i)] = v
    medians = {int(m): v for m, v in doc.get("nrcs_median_by_month", {}).items()}
    return values, medians


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------

def pct(value: float, capacity: float) -> float:
    return round(value / capacity * 100, 1)


def round_half_up(x: float) -> int:
    return math.floor(x + 0.5)


def typical_key(d: date) -> tuple[int, int]:
    return (2, 28) if (d.month, d.day) == (2, 29) else (d.month, d.day)


def daily_typical_table(values: dict[date, int]) -> dict[tuple[int, int], int]:
    """Median per month-day over 1991-2020, only where >= 10 years have data.

    Feb 29 readings are ignored (leap days would double-count a year in Feb 28's
    pool); lookups for Feb 29 use Feb 28 via typical_key.
    """
    pools: dict[tuple[int, int], list[int]] = {}
    for d, v in values.items():
        if TYPICAL_YEARS[0] <= d.year <= TYPICAL_YEARS[1] and (d.month, d.day) != (2, 29):
            pools.setdefault((d.month, d.day), []).append(v)
    raw = {k: statistics.median(p) for k, p in pools.items() if len(p) >= TYPICAL_MIN_YEARS}
    return smooth_typical(raw)


def smooth_typical(raw: dict[tuple[int, int], float]) -> dict[tuple[int, int], int]:
    """Centered 15-day average of the per-day medians, wrapping at New Year.

    A median over ~30 years jumps from one calendar day to the next as different
    years take the middle rank; noisy gauges (Utah Lake, Willard Bay) made the
    line jagged without this.
    """
    year = [typical_key(d) for d in days(date(2001, 1, 1), date(2001, 12, 31))]
    out = {}
    for i, key in enumerate(year):
        if key not in raw:
            continue
        window = [raw[k] for k in (year[(i + o) % len(year)] for o in range(-TYPICAL_SMOOTH_DAYS, TYPICAL_SMOOTH_DAYS + 1))
                  if k in raw]
        out[key] = round_half_up(sum(window) / len(window))
    return out


def nearest_reading(values: dict[date, int], target: date, tolerance: int = NEARBY_DAYS) -> date | None:
    """Date of the reading closest to target within tolerance (earlier wins ties)."""
    for offset in range(tolerance + 1):
        for d in (target - timedelta(days=offset), target + timedelta(days=offset)):
            if d in values:
                return d
    return None


def _reading(shown_date: date, value: int, capacity: int) -> dict:
    return {"date": shown_date.isoformat(), "storage_af": value, "pct": pct(value, capacity)}


def _source(r: Reservoir) -> dict:
    name = "Bureau of Reclamation via USDA NRCS" if r.daily else "USDA NRCS (monthly)"
    return {"name": name, "url": NRCS_DOCS_URL}


def _entry(r: Reservoir, latest: date, latest_value: int, week_ago, year_ago, typical,
           stale: bool, series: dict, typical_series) -> dict:
    return {
        "id": r.id, "name": r.name, "location": r.location,
        "capacity_af": r.capacity_af, "cadence": r.cadence,
        "latest": _reading(latest, latest_value, r.capacity_af),
        "week_ago": week_ago, "year_ago": year_ago, "typical": typical,
        "stale": stale, "series": series, "typical_series": typical_series,
        "source": _source(r),
    }


def summarize_daily(r: Reservoir, values: dict[date, int], today: date) -> dict:
    latest = max(values)
    cap = r.capacity_af

    def ago(days_back: int):
        d = nearest_reading(values, latest - timedelta(days=days_back))
        return _reading(d, values[d], cap) if d else None

    table = daily_typical_table(values)
    t = table.get(typical_key(latest))
    typical = None if t is None else {"storage_af": t, "pct": pct(t, cap),
                                      "basis": "1991–2020 median for this date"}
    start = years_before(latest, SERIES_YEARS)
    span = list(days(start, latest))
    return _entry(
        r, latest, values[latest], ago(7), ago(365), typical,
        stale=(today - latest).days > DAILY_STALE_DAYS,
        series={"start": start.isoformat(), "step": "day", "values": [values.get(d) for d in span]},
        typical_series=None if t is None else
        {"start": start.isoformat(), "step": "day", "values": [table.get(typical_key(d)) for d in span]},
    )


def summarize_monthly(r: Reservoir, values: dict[date, int], medians: dict[int, int], today: date) -> dict:
    latest = max(values)
    cap = r.capacity_af
    last_day = month_end(latest)
    year_key = add_months(latest, -12)
    year_ago = _reading(month_end(year_key), values[year_key], cap) if year_key in values else None
    t = medians.get(latest.month)
    typical = None if t is None else {"storage_af": t, "pct": pct(t, cap),
                                      "basis": "NRCS 1991–2020 median for this month"}
    start = add_months(latest, -(SERIES_YEARS * 12 - 1))
    span = list(months(start, latest))
    shown_start = start.strftime("%Y-%m")
    return _entry(
        r, last_day, values[latest], None, year_ago, typical,
        stale=(today - last_day).days > MONTHLY_STALE_DAYS,
        series={"start": shown_start, "step": "month", "values": [values.get(m) for m in span]},
        typical_series=None if t is None or any(m.month not in medians for m in span) else
        {"start": shown_start, "step": "month", "values": [medians[m.month] for m in span]},
    )


def build_totals(entries: list[dict]) -> dict:
    storage = sum(e["latest"]["storage_af"] for e in entries)
    capacity = sum(e["capacity_af"] for e in entries)
    year_ago = [e["year_ago"] for e in entries]
    year_ago_pct = None if not entries or None in year_ago else \
        pct(sum(y["storage_af"] for y in year_ago), capacity)
    return {"storage_af": storage, "capacity_af": capacity,
            "pct": pct(storage, capacity) if capacity else 0.0, "year_ago_pct": year_ago_pct}


def build_summary(reservoirs, histories, medians, flags, today: date) -> dict:
    entries = []
    for r in sorted(reservoirs, key=lambda r: (-r.capacity_af, r.id)):
        values = histories.get(r.id)
        if not values:
            continue
        entries.append(summarize_daily(r, values, today) if r.daily
                       else summarize_monthly(r, values, medians.get(r.id, {}), today))
    return {
        "generated": max(e["latest"]["date"] for e in entries),
        "totals": {"all": build_totals(entries),
                   "ex_powell": build_totals([e for e in entries if e["id"] != "lake-powell"])},
        "reservoirs": entries,
        "flags": sorted(flags, key=lambda f: (f["id"], f["date"])),
    }


def serialize_summary(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False, separators=(",", ":")) + "\n"


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------

class FetchError(Exception):
    pass


def fetch_json(url: str, retries: int = 3, timeout: int = 60, sleep=time.sleep):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            last = exc
            if attempt < retries - 1:
                sleep(2 * 2 ** attempt)
    raise FetchError(f"{url}: {last!r}")


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _nrcs_url(triplets: list[str], duration: str, begin: date, end: date) -> str:
    url = (f"{NRCS_URL}?stationTriplets={','.join(triplets)}&elements=RESC&duration={duration}"
           f"&beginDate={begin.isoformat()}&endDate={end.isoformat()}")
    return url + "&centralTendencyType=MEDIAN" if duration == "MONTHLY" else url


def fetch_feeds(reservoirs: list[Reservoir], today: date, backfill: bool) -> FeedData:
    """Fetch every feed independently; a failure only empties that feed's share."""
    feeds = FeedData()
    daily = [r for r in reservoirs if r.daily]
    monthly = [r for r in reservoirs if not r.daily]

    begin = EPOCH if backfill else today - timedelta(days=DAILY_WINDOW_DAYS)
    try:
        feeds.nrcs_daily = parse_nrcs_daily(fetch_json(_nrcs_url([r.nrcs for r in daily], "DAILY", begin, today)))
    except (FetchError, KeyError, ValueError) as exc:
        _warn(f"NRCS daily failed: {exc}")

    begin = EPOCH if backfill else add_months(today.replace(day=1), -MONTHLY_WINDOW_MONTHS)
    try:
        feeds.nrcs_monthly = parse_nrcs_monthly(fetch_json(_nrcs_url([r.nrcs for r in monthly], "MONTHLY", begin, today)))
    except (FetchError, KeyError, ValueError) as exc:
        _warn(f"NRCS monthly failed: {exc}")

    for r in daily:
        if not r.usbr:
            continue
        try:
            feeds.usbr[r.usbr] = parse_usbr(fetch_json(USBR_URL.format(site=r.usbr)))
        except (FetchError, KeyError, ValueError, IndexError) as exc:
            _warn(f"USBR {r.id} failed: {exc}")
    return feeds


# --------------------------------------------------------------------------
# Files and CLI
# --------------------------------------------------------------------------

def write_if_changed(path: Path, text: str) -> bool:
    data = text.encode("utf-8")
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def load_existing(reservoirs: list[Reservoir], data_dir: Path):
    histories, medians = {}, {}
    for r in reservoirs:
        path = data_dir / "history" / f"{r.id}.json"
        if path.exists():
            histories[r.id], medians[r.id] = parse_history(path.read_text(encoding="utf-8"))
    return histories, medians


def print_summary(summary: dict) -> None:
    print(f"generated {summary['generated']}")
    for name, t in summary["totals"].items():
        print(f"  total {name:<9} {t['storage_af']:>10,} / {t['capacity_af']:>10,} AF  {t['pct']}%  (year ago: {t['year_ago_pct']}%)")
    for e in summary["reservoirs"]:
        l = e["latest"]
        typical = e["typical"]["pct"] if e["typical"] else None
        print(f"  {e['id']:<14} {l['date']}  {l['storage_af']:>10,} AF  {l['pct']:>5}%  typical {typical}%"
              f"{'  STALE' if e['stale'] else ''}")
    for f in summary["flags"]:
        print(f"  HELD {f['id']} {f['date']} {f['value']:,}: {f['reason']}")


def run(args: argparse.Namespace, today: date) -> int:
    reservoirs = load_config()
    existing, existing_medians = load_existing(reservoirs, DATA_DIR)
    feeds = fetch_feeds(reservoirs, today, args.backfill)
    window_start = None if args.backfill else today - timedelta(days=DAILY_WINDOW_DAYS)
    histories, medians, flags, with_data = merge_feeds(
        reservoirs, existing, existing_medians, feeds, today, window_start, args.backfill)
    if not with_data:
        print("error: no data could be fetched; nothing written", file=sys.stderr)
        return 1
    if not args.backfill:
        missing = [r.id for r in reservoirs if r.id not in histories]
        if missing:
            _warn(f"no stored history for {', '.join(missing)}; run --backfill")

    summary = build_summary(reservoirs, histories, medians, flags, today)
    print_summary(summary)
    if args.dry_run:
        return 0

    changed = []
    for r in reservoirs:
        if r.id in histories:
            text = serialize_history(r, histories[r.id], medians.get(r.id))
            if write_if_changed(DATA_DIR / "history" / f"{r.id}.json", text):
                changed.append(f"history/{r.id}.json")
    if write_if_changed(DATA_DIR / "site.json", serialize_summary(summary)):
        changed.append("site.json")
    print("changed: " + (", ".join(changed) if changed else "nothing"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backfill", action="store_true", help="rebuild full history from scratch")
    parser.add_argument("--dry-run", action="store_true", help="print the summary and write nothing")
    parser.add_argument("--today", type=date.fromisoformat, help="override today's date (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    return run(args, args.today or datetime.now(timezone.utc).date())


if __name__ == "__main__":
    sys.exit(main())
