#!/usr/bin/env python3
"""Collect the data for the "Local Weather" newspaper page into public/data/weather.json.

    python weather.py                    fetch everything and write the file
    python weather.py --dry-run          print a readable summary, write nothing
    python weather.py --now 2026-11-19T19:05:00Z   pretend it is this moment

The page is a once-a-day edition prepared in the evening. The edition date E is the
America/Denver date of (now + 8 hours), so a run from 4 p.m. on day D to 4 p.m. on D+1
makes the edition for D+1 (the scheduled run is about 6:11 p.m.). Forecasts are for E;
the almanac and the Utah table are for E-1, the day the page is prepared, with same-day
figures up to press time.

Sources: National Weather Service (forecasts, ski resort snowfall, the SLC climate report
and station observations), MET Norway (world forecasts, CC BY 4.0), NOAA ACIS (normals,
records and the fallback for observations), USGS (rivers), the reservoir tracker's
public/data/site.json and AirNow (air quality; needs the AIRNOW_API_KEY environment variable,
otherwise the previous forecast is carried forward).

Every section is built on its own. When a section (or one city in it) fails, the previous
value from weather.json is kept if it is from the same edition and under 24 hours old, and a
short message goes into "errors". Pure data handling lives above the "Network" section so
the tests need no network. Cities, stations and sites are listed in weather_config.json;
NWS grid cells are cached in weather_grid.json.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from collect import write_if_changed

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "weather_config.json"
GRID_PATH = ROOT / "weather_grid.json"
OUT_PATH = ROOT / "public" / "data" / "weather.json"
SITE_PATH = ROOT / "public" / "data" / "site.json"

USER_AGENT = "utah-reservoirs-weather (+https://github.com/jzselby/utah-reservoirs)"
NWS_POINTS_URL = "https://api.weather.gov/points/{lat},{lon}"
NWS_FORECAST_URL = "https://api.weather.gov/gridpoints/{office}/{x},{y}/forecast"
NWS_GRID_DATA_URL = "https://api.weather.gov/gridpoints/{office}/{x},{y}"
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat}&lon={lon}"
ACIS_URL = "https://data.rcc-acis.org/{endpoint}"
USGS_OGC_URL = ("https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items?f=json"
                "&monitoring_location_id={sites}&parameter_code=00060,00065&time={start}/..&limit=10000")
USGS_LEGACY_URL = ("https://waterservices.usgs.gov/nwis/iv/?format=json&sites={sites}"
                   "&parameterCd=00060,00065&period=P2D")
NWS_PRODUCT_LIST_URL = "https://api.weather.gov/products/types/{type}/locations/{loc}"
NWS_PRODUCT_URL = "https://api.weather.gov/products/{id}"
NWS_OBS_URL = "https://api.weather.gov/stations/{station}/observations?start={start}&end={end}&limit=500"
# AirNow retired /aq/forecast/zipCode/ on Sept. 30, 2026 (it answers 410); this is its replacement.
AIRNOW_URL = ("https://www.airnowapi.org/aq/forecast/current/?format=application/json"
              "&zipCode={zip}&API_KEY={key}")

DENVER = ZoneInfo("America/Denver")
CARRY_MAX_AGE = timedelta(hours=24)
SUMMARY_MAX = 250
OUTLOOK_DAYS = 7
TIME_BUDGET_SECONDS = 480      # stop making requests after this; the job limit is 10 minutes
NWS_WORKERS = 6
SKI_DAYS = 3
EDITION_LEAD = timedelta(hours=8)   # the edition is the Denver date of (now + 8 hours)
SKI_TIMEOUT = 60               # the raw grid data is about half a megabyte
MM_PER_INCH = 25.4
FEET_PER_METRE = 3.28084
TREND_STEP_FT = 0.02
TREND_WINDOW = timedelta(hours=24)
TREND_TOLERANCE = timedelta(hours=2)
USGS_HISTORY = timedelta(hours=30)

TEMP_RANGE = (-40, 125)        # °F; anything outside is a bad reading
MAX_PRECIP_IN = 10.0

SECTIONS = ("slc", "almanac", "air_quality", "rivers", "reservoirs", "utah_map", "utah_yesterday",
            "utah_extended", "ski", "nation", "world")
RESERVOIR_IDS = ("deer-creek", "flaming-gorge", "jordanelle", "lake-powell", "pineview", "rockport", "strawberry")

AP_DAYS = ("Mon.", "Tues.", "Wed.", "Thurs.", "Fri.", "Sat.", "Sun.")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def round_half_up(x: float) -> int:
    return math.floor(x + 0.5)


def c_to_f(c: float) -> int:
    return round_half_up(c * 9 / 5 + 32)


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime | None:
    """ISO 8601 to an aware datetime (naive input is taken as UTC); None if unreadable."""
    try:
        dt = datetime.fromisoformat(text.strip())
    except (ValueError, AttributeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ap_label(d: date) -> str:
    return AP_DAYS[d.weekday()]


def edition_date(now: datetime) -> date:
    """The newspaper date: the America/Denver calendar date of (now + 8 hours)."""
    return (now + EDITION_LEAD).astimezone(DENVER).date()


def ap_clock(hour: int, minute: int) -> str:
    """AP style clock time: '5 p.m.', '4:30 p.m.', 'noon', 'midnight'."""
    if hour == 12 and minute == 0:
        return "noon"
    if hour % 24 == 0 and minute == 0:
        return "midnight"
    h12 = hour % 12 or 12
    return f"{h12}{f':{minute:02d}' if minute else ''} {'a.m.' if hour % 24 < 12 else 'p.m.'}"


def day_columns(today: date, count: int, with_today: bool) -> list[dict]:
    first = 0 if with_today else 1
    return [{"date": (today + timedelta(days=i)).isoformat(),
             "label": "Today" if i == 0 else ap_label(today + timedelta(days=i))}
            for i in range(first, first + count)]


def title_case_station(name: str) -> str:
    """'OGDEN NE BENCH' -> 'Ogden NE Bench'; compass letters and abbreviations stay upper case."""
    keep = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "NNE", "NNW", "SSE", "SSW", "ENE", "ESE",
            "WNW", "WSW", "AP", "ARPT", "RS", "BYU", "USU", "UT", "NP", "HQS", "II", "III"}

    def word(token: str) -> str:
        if token.upper() in keep:
            return token.upper()
        if not token.isupper():
            return token
        return re.sub(r"(^|\.)([A-Z]+)", lambda m: m.group(1) + m.group(2)[0] + m.group(2)[1:].lower(), token)

    return " ".join(word(t) for t in name.split())


# --------------------------------------------------------------------------
# Weather vocabulary
#   icon: sunny | partly-sunny | cloudy | rain | thunderstorms | snow
#   w:    s sunny, pc partly cloudy, c cloudy, sh showers, t thunderstorms,
#         r rain, sf snow flurries, sn snow, i ice
# --------------------------------------------------------------------------

ICON_BY_CODE = {"s": "sunny", "pc": "partly-sunny", "c": "cloudy", "sh": "rain", "t": "thunderstorms",
                "r": "rain", "sf": "snow", "sn": "snow", "i": "rain"}
TEXT_BY_CODE = {"s": "Sunny", "pc": "Partly Cloudy", "c": "Cloudy", "sh": "Showers", "t": "Thunderstorms",
                "r": "Rain", "sf": "Snow Flurries", "sn": "Snow", "i": "Wintry Mix"}

_SKY_RE = re.compile(r"mostly sunny|mostly clear|partly sunny|partly cloudy|mostly cloudy|sunny|clear|fair|"
                     r"cloudy|overcast|increasing clouds|decreasing clouds")
_SKY_CODE = {"mostly sunny": "s", "mostly clear": "s", "sunny": "s", "clear": "s", "fair": "s",
             "partly sunny": "pc", "partly cloudy": "pc", "mostly cloudy": "pc",
             "increasing clouds": "pc", "decreasing clouds": "pc",
             "cloudy": "c", "overcast": "c"}


def code_from_nws(short_forecast: str | None) -> str | None:
    """NWS shortForecast text -> weather code. Thunder beats ice beats snow beats rain beats sky."""
    t = (short_forecast or "").lower()
    if not t:
        return None
    if "thunder" in t:
        return "t"
    if re.search(r"freezing rain|freezing drizzle|sleet|ice pellets|wintry mix|ice storm", t):
        return "i"
    if "flurr" in t:
        return "sf"
    if "snow" in t or "blizzard" in t:
        return "sn"
    if "shower" in t:
        return "sh"
    if "rain" in t or "drizzle" in t:
        return "r"
    sky = _SKY_RE.search(t)  # leftmost phrase wins: "Mostly Cloudy then Sunny" is mostly cloudy
    if sky:
        return _SKY_CODE[sky.group(0)]
    if "fog" in t:
        return "c"
    if re.search(r"haze|smoke|dust", t):
        return "s"
    return None


def code_from_met(symbol: str | None) -> str | None:
    """MET Norway symbol_code ('lightrainshowers_day') -> weather code."""
    s = (symbol or "").split("_")[0].lower()
    if not s:
        return None
    if "thunder" in s:
        return "t"
    if "sleet" in s:
        return "i"
    if "snow" in s:
        return "sf" if s == "lightsnowshowers" else "sn"
    if "showers" in s:
        return "sh"
    if "rain" in s:
        return "r"
    if s == "partlycloudy":
        return "pc"
    if s == "cloudy" or s == "fog":
        return "c"
    if s in ("clearsky", "fair"):
        return "s"
    return None


def icon_for(code: str | None) -> str | None:
    return ICON_BY_CODE.get(code) if code else None


# --------------------------------------------------------------------------
# NWS forecasts
# --------------------------------------------------------------------------

def parse_nws_forecast(payload: dict) -> tuple[list[dict], str | None]:
    """Returns (periods, updateTime as UTC ISO). Each period has start, date (local), day, temp, short, detailed."""
    props = payload["properties"]
    periods = []
    for p in props.get("periods", []):
        start = parse_iso(p.get("startTime", ""))
        if start is None:
            continue
        temp = p.get("temperature")
        if not is_number(temp):
            temp = None
        elif p.get("temperatureUnit") == "C":
            temp = c_to_f(temp)
        else:
            temp = round_half_up(temp)
        periods.append({"start": start, "date": start.date(), "day": bool(p.get("isDaytime")), "temp": temp,
                        "short": p.get("shortForecast") or "", "detailed": p.get("detailedForecast") or ""})
    updated = parse_iso(props.get("updateTime") or "")
    return periods, iso_utc(updated) if updated else None


def day_period(periods: list[dict], d: date) -> dict | None:
    return next((p for p in periods if p["day"] and p["date"] == d), None)


def night_period(periods: list[dict], d: date) -> dict | None:
    """The night that belongs to local date d (see nws_day)."""
    return next((p for p in periods if not p["day"] and (p["start"] - timedelta(hours=12)).date() == d), None)


def nws_day(periods: list[dict], d: date) -> dict:
    """High, low and wording for local date d.

    The daytime period starting on d is d's high. The night period right after
    it is d's low, so tonight's low belongs to today: a night period starting at
    hour h belongs to the date of (start - 12h), which puts the after-midnight
    "Overnight" period on the previous day.
    """
    day, night = day_period(periods, d), night_period(periods, d)
    main = day or night
    return {"hi": day["temp"] if day else None, "lo": night["temp"] if night else None,
            "short": main["short"] if main else None}


def cell_from_nws(periods: list[dict], d: date) -> dict:
    v = nws_day(periods, d)
    code = code_from_nws(v["short"])
    return {"hi": v["hi"], "lo": v["lo"], "w": code, "icon": icon_for(code), "text": v["short"]}


_TEMP_CLAUSE = re.compile(r",?\s*(?:with\s+)?(?:a\s+)?(?:high|low)\s+(?:near|around)\s+-?\d+(?:\s*degrees)?", re.I)
_DROP_SENTENCE = re.compile(r"\bwinds?\b|\bgusts?\b|\btemperatures?\b|\bchance of precipitation\b|"
                            r"\b(?:high|low)\s+(?:near|around)\b|\bmph\b|\bdegrees\b|"
                            r"\b(?:rainfall|precipitation|snow(?:fall)?)\s+(?:amounts?|accumulations?)\b", re.I)


def trim_detail(text: str) -> str:
    """Keep the sky and precipitation sentences of an NWS detailed forecast."""
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        sentence = _TEMP_CLAUSE.sub("", sentence).strip()
        if not re.search(r"[A-Za-z0-9]", sentence) or _DROP_SENTENCE.search(sentence):
            continue
        kept.append(sentence if sentence[-1] in ".!?" else sentence + ".")
    return " ".join(kept)


def cut_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    end = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if end > 0:
        return head[:end + 1]
    return head[:head.rfind(" ")].rstrip(" ,;:") + "…" if " " in head else head


def build_summary(periods: list[dict], edition: date) -> str | None:
    """The edition day's forecast, then "Tonight: ..." (its night) and the next day, ~250 characters at most.

    Evening runs see D's remaining "Tonight" first; it belongs to no part of the edition and is skipped.
    """
    day, night, nxt = day_period(periods, edition), night_period(periods, edition), day_period(periods, edition + timedelta(days=1))
    parts = [trim_detail(day["detailed"]) if day else ""]
    if night:
        parts.append("Tonight: " + trim_detail(night["detailed"]))
    if nxt:
        parts.append(nxt["date"].strftime("%A") + ": " + trim_detail(nxt["detailed"]))
    parts = [p for p in parts if p and not p.endswith(": ")]
    if not parts:
        return None
    out = parts[0]
    for part in parts[1:]:
        if len(out) + 1 + len(part) > SUMMARY_MAX:
            break
        out += " " + part
    return cut_text(out, SUMMARY_MAX) or None


def build_outlook(periods: list[dict], today: date, met_days: dict[date, dict]) -> list[dict]:
    """Seven days starting the day after the edition date (`today`); days NWS does not cover come from MET Norway."""
    out = []
    for i in range(1, OUTLOOK_DAYS + 1):
        d = today + timedelta(days=i)
        v = nws_day(periods, d)
        if v["hi"] is not None or v["lo"] is not None:
            code = code_from_nws(v["short"])
            # NWS's last day usually has a daytime period but no night; borrow that one number.
            m = met_days.get(d) or {}
            if v["hi"] is None:
                v["hi"] = m.get("hi")
            if v["lo"] is None:
                v["lo"] = m.get("lo")
            out.append({"date": d.isoformat(), "day": d.strftime("%A"), "hi": v["hi"], "lo": v["lo"],
                        "text": v["short"], "icon": icon_for(code), "source": "nws"})
            continue
        m = met_days.get(d)
        if not m or (m["hi"] is None and m["lo"] is None):  # neither source has it: keep the row, empty
            out.append({"date": d.isoformat(), "day": d.strftime("%A"), "hi": None, "lo": None,
                        "text": None, "icon": None, "source": None})
            continue
        out.append({"date": d.isoformat(), "day": d.strftime("%A"), "hi": m["hi"], "lo": m["lo"],
                    "text": TEXT_BY_CODE.get(m["w"]), "icon": icon_for(m["w"]), "source": "met"})
    return out


def outlook_needs_met(periods: list[dict], today: date) -> bool:
    for i in range(1, OUTLOOK_DAYS + 1):
        v = nws_day(periods, today + timedelta(days=i))
        if v["hi"] is None or v["lo"] is None:
            return True
    return False


# --------------------------------------------------------------------------
# MET Norway
# --------------------------------------------------------------------------

def parse_met(payload: dict) -> list[dict]:
    """Timeseries entries: time (UTC), temp_c, and the next 1/6/12-hour symbol codes."""
    out = []
    for row in payload["properties"]["timeseries"]:
        time_ = parse_iso(row.get("time", ""))
        if time_ is None:
            continue
        data = row.get("data", {})
        temp = data.get("instant", {}).get("details", {}).get("air_temperature")
        entry = {"time": time_, "temp_c": temp if is_number(temp) else None}
        for h in (1, 6, 12):
            entry[f"s{h}"] = data.get(f"next_{h}_hours", {}).get("summary", {}).get("symbol_code")
        out.append(entry)
    return out


def met_day(entries: list[dict], d: date, tz: ZoneInfo) -> dict:
    """High/low (°F) from the instants in local day d and a weather code for the daytime."""
    day = [e for e in entries if e["time"].astimezone(tz).date() == d]
    temps = [e["temp_c"] for e in day if e["temp_c"] is not None]
    noon = datetime.combine(d, dtime(12), tzinfo=tz)
    candidates = [e for e in day if e["s12"] or e["s6"]] or [e for e in day if e["s1"]]
    code = None
    if candidates:
        best = min(candidates, key=lambda e: abs(e["time"] - noon))
        code = code_from_met(best["s12"] or best["s6"] or best["s1"])
    return {"hi": c_to_f(max(temps)) if temps else None, "lo": c_to_f(min(temps)) if temps else None, "w": code}


# --------------------------------------------------------------------------
# ACIS
# --------------------------------------------------------------------------

def parse_acis_value(raw) -> tuple[float | str | None, str]:
    """ACIS strings -> (value, flag). 'M' -> None, 'T' -> 'T', '0.64A' -> (0.64, 'A')."""
    if raw is None:
        return None, ""
    s = str(raw).strip()
    if s in ("", "M", "m", "-999"):
        return None, ""
    if s == "T":
        return "T", ""
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)([A-Za-z]*)", s)
    if not m:
        return None, ""
    return float(m.group(1)), m.group(2)


def acis_temp(raw) -> int | None:
    v, _ = parse_acis_value(raw)
    return round_half_up(v) if is_number(v) and TEMP_RANGE[0] <= v <= TEMP_RANGE[1] else None


def acis_precip(raw, allow_trace: bool = True):
    """Inches as a float, 'T' for trace, or None."""
    v, _ = parse_acis_value(raw)
    if v == "T":
        return "T" if allow_trace else None
    if is_number(v) and 0 <= v <= MAX_PRECIP_IN:
        return round(v, 2)
    return None


def acis_amount(raw) -> float | None:
    """Month/year totals: a number of inches ('T' counts as 0)."""
    v, _ = parse_acis_value(raw)
    if v == "T":
        return 0.0
    return round(v, 2) if is_number(v) and v >= 0 else None


ALMANAC_ELEMS = [
    {"name": "maxt"}, {"name": "mint"}, {"name": "pcpn"},
    {"name": "maxt", "normal": "1"}, {"name": "mint", "normal": "1"},
    {"name": "pcpn", "duration": "mtd", "reduce": "sum", "maxmissing": 3},
    {"name": "pcpn", "duration": "mtd", "reduce": "sum", "normal": "1"},
    {"name": "pcpn", "duration": "ytd", "reduce": "sum", "maxmissing": 10},
    {"name": "pcpn", "duration": "ytd", "reduce": "sum", "normal": "1"},
]
RECORD_ELEMS = [
    {"name": "maxt", "interval": [0, 0, 1], "duration": "dly", "smry": {"reduce": "max", "add": "date"},
     "smry_only": 1, "groupby": "year"},
    {"name": "mint", "interval": [0, 0, 1], "duration": "dly", "smry": {"reduce": "min", "add": "date"},
     "smry_only": 1, "groupby": "year"},
]


def parse_record(smry_row: list, d: date) -> dict | None:
    """One groupby-year summary (366 entries, Jan 1 first, in leap-year order) -> {value, year} for d."""
    index = date(2000, d.month, d.day).timetuple().tm_yday - 1
    try:
        raw_value, raw_date = smry_row[index][0], smry_row[index][1]
    except (IndexError, TypeError):
        return None
    value, _ = parse_acis_value(raw_value)
    year = re.match(r"(\d{4})", str(raw_date))
    if not is_number(value) or not year:
        return None
    return {"value": round_half_up(value), "year": int(year.group(1))}


def build_almanac(station: str, d: date, row: list, smry: list, observed: dict | None = None) -> dict:
    """row: [date, maxt, mint, pcpn, normal maxt, normal mint, mtd, mtd normal, ytd, ytd normal];
    smry: [record-high row, record-low row].

    `observed` ({'hi', 'lo', 'pcp'} from station observations) replaces the ACIS high, low and day's
    precipitation when ACIS has no report for d yet (it is today's, still partial, day). ACIS's month and
    year totals then run through the day before, so the day's amount is added; if the day's precipitation
    is unknown the totals are unknown too."""
    cells = list(row[1:]) + [None] * 9
    high, low, day = acis_temp(cells[0]), acis_temp(cells[1]), acis_precip(cells[2])
    month, year = acis_amount(cells[5]), acis_amount(cells[7])
    if observed is not None:
        high, low, day = observed.get("hi"), observed.get("lo"), observed.get("pcp")
        if is_number(day) or day == "T":
            # ACIS's totals include d's own amount only if ACIS already has d's report
            add = 0.0 if acis_precip(cells[2]) is not None else day if is_number(day) else 0.0
            month = None if month is None else round(month + add, 2)
            year = None if year is None else round(year + add, 2)
        else:
            month = year = None
    if high is None and low is None and day is None:
        raise ValueError(f"no observations for {d.isoformat()} yet")
    return {
        "station": station, "date": d.isoformat(),
        "high": high, "low": low,
        "normal_high": acis_temp(cells[3]), "normal_low": acis_temp(cells[4]),
        "record_high": parse_record(smry[0], d) if len(smry) > 0 else None,
        "record_low": parse_record(smry[1], d) if len(smry) > 1 else None,
        "precip": {"day": day, "month": month, "month_normal": acis_amount(cells[6]),
                   "year": year, "year_normal": acis_amount(cells[8])},
    }


def station_ids(meta: dict) -> set[str]:
    return {s.split()[0].upper() for s in meta.get("sids", []) if s.split()}


def read_station_day(data: list) -> dict:
    """[maxt, mint, pcpn] strings -> checked numbers. A low above the high discards both temperatures."""
    cells = list(data) + [None] * 3
    hi, lo, pcp = acis_temp(cells[0]), acis_temp(cells[1]), acis_precip(cells[2])
    if hi is not None and lo is not None and lo > hi:
        hi = lo = None
    return {"hi": hi, "lo": lo, "pcp": pcp, "pcp_flag": parse_acis_value(cells[2])[1]}


def extremes_of(rows: list[dict]) -> dict:
    """Highest high, lowest low and wettest from [{'station', 'hi', 'lo', 'pcp', 'pcp_flag'?}]; the first station
    in name order wins a tie. A trace is not a wettest amount."""
    best: dict[str, tuple | None] = {"high": None, "low": None, "wettest": None}
    for r in sorted(rows, key=lambda r: r["station"]):
        if r.get("hi") is not None and (best["high"] is None or r["hi"] > best["high"][0]):
            best["high"] = (r["hi"], r["station"])
        if r.get("lo") is not None and (best["low"] is None or r["lo"] < best["low"][0]):
            best["low"] = (r["lo"], r["station"])
        # 'A' marks a multi-day accumulation, which is not one day's rain
        if is_number(r.get("pcp")) and r.get("pcp_flag") != "A" and (best["wettest"] is None or r["pcp"] > best["wettest"][0]):
            best["wettest"] = (r["pcp"], r["station"])
    out = {k: ({"value": b[0], "station": b[1]} if b else None) for k, b in best.items()}
    reporting = [r for r in rows if r.get("hi") is not None]
    no_amount = [r for r in reporting if r.get("pcp") is None]
    if reporting and len(no_amount) > len(reporting) / 4:
        # On a wet day most airports cannot give a same-day amount; naming a "wettest" from the
        # few that can would crown whichever station happened to report.
        out["wettest"] = None
        return out
    if out["wettest"] and out["wettest"]["value"] <= 0:
        # Same-day observations often cannot give an amount where it rained (pcp None). Calling the
        # state dry on the strength of the stations that could report would be wrong, so say nothing.
        unknown = any(r.get("pcp") is None and r.get("hi") is not None for r in rows)
        if unknown:
            out["wettest"] = None
        else:   # a dry day has no wettest station
            out["wettest"]["station"] = None
    return out


def statewide_extremes(stations: list[dict]) -> dict:
    """extremes_of for ACIS MultiStnData rows ({'meta', 'data'}); broken values dropped."""
    rows = []
    for row in stations:
        meta = row["meta"]
        if "elev" not in meta:  # threaded "area" records have no station behind them
            continue
        rows.append({"station": title_case_station(meta.get("name", "").strip()), **read_station_day(row.get("data", []))})
    return extremes_of(rows)


def build_utah_yesterday(d: date, stations: list[dict], cities: list[dict]) -> tuple[dict, list[str]]:
    by_id: dict[str, dict] = {}
    for row in stations:
        for sid in station_ids(row["meta"]):
            by_id.setdefault(sid, row)
    out, problems = [], []
    for c in cities:
        row = by_id.get(c["sid"].upper())
        if row is None:
            problems.append(f"{c['name']}: station {c['sid']} not in the ACIS reply")
            out.append({"name": c["name"], "hi": None, "lo": None, "pcp": None})
            continue
        v = read_station_day(row.get("data", []))
        if v["hi"] is None and v["lo"] is None and v["pcp"] is None:
            problems.append(f"{c['name']}: no report for {d.isoformat()}")
        out.append({"name": c["name"], "hi": v["hi"], "lo": v["lo"], "pcp": v["pcp"]})
    return {"date": d.isoformat(), **statewide_extremes(stations), "cities": out}, problems


# --------------------------------------------------------------------------
# NWS text products and station observations (same-day figures)
# --------------------------------------------------------------------------

MONTH_NAMES = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER",
               "OCTOBER", "NOVEMBER", "DECEMBER"]
_CLI_HEAD = re.compile(r"THE\s+(.+?)\s+CLIMATE SUMMARY FOR\s+([A-Z]+)\s+(\d{1,2})\s+(\d{4})", re.I)
_CLI_ASOF = re.compile(r"VALID\s+(?:TODAY\s+)?AS OF\s+(\d{1,2}):?(\d{2})\s*([AP])\.?M", re.I)
_CLI_ROW = re.compile(r"^\s*(MAXIMUM|MINIMUM|TODAY|YESTERDAY|MONTH TO DATE|SINCE JAN 1)\b(.*)$", re.I)
_CLI_SECTIONS = ("TEMPERATURE", "PRECIPITATION", "SNOWFALL", "DEGREE DAYS", "WIND", "SKY COVER",
                 "WEATHER CONDITIONS", "RELATIVE HUMIDITY")


def cli_value(token: str | None):
    """'47' -> 47.0, 'T' -> 'T', 'MM'/'M'/missing -> None. Negative numbers carry a minus sign."""
    if token is None:
        return None
    t = token.strip().upper()
    if t == "T":
        return "T"
    try:
        v = float(t)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def cli_temp(token: str | None) -> int | None:
    v = cli_value(token)
    return round_half_up(v) if is_number(v) and TEMP_RANGE[0] <= v <= TEMP_RANGE[1] else None


def cli_amount(token: str | None):
    v = cli_value(token)
    if v == "T":
        return "T"
    return round(v, 2) if is_number(v) and 0 <= v <= 100 else None


def cli_record(value_token: str | None, year_token: str | None) -> dict | None:
    value = cli_temp(value_token)
    year = cli_value(year_token)
    if value is None or not is_number(year) or not 1800 <= year <= 2100:
        return None  # 'MM' (and a record period of 9999) mean this station has no record on file
    return {"value": value, "year": int(year)}


def parse_cli(text: str) -> dict:
    """NWS Climatological Report (Daily), product CLI, for one station (fixed-format text).

    Returns the summary's own date (the header's "CLIMATE SUMMARY FOR NOVEMBER 18 2026", which is the
    day the figures belong to), `through` ('5 p.m.') when it is the afternoon issuance ("VALID TODAY AS OF
    0500 PM LOCAL TIME") and None for the after-midnight complete day, the day's high/low with normals
    and records, and precipitation for the day, month and year with normals. Raises ValueError when it
    is not a readable CLI."""
    m = _CLI_HEAD.search(text or "")
    if not m or m.group(2).upper() not in MONTH_NAMES:
        raise ValueError("not a climate report")
    day = date(int(m.group(4)), MONTH_NAMES.index(m.group(2).upper()) + 1, int(m.group(3)))
    asof = _CLI_ASOF.search(text)
    through, through_at = None, None
    if asof:
        hour = int(asof.group(1)) % 12 + (12 if asof.group(3).upper() == "P" else 0)
        through, through_at = ap_clock(hour, int(asof.group(2))), (hour, int(asof.group(2)))
    out = {"place": m.group(1).title(), "date": day, "through": through, "through_at": through_at,
           "high": None, "low": None, "normal_high": None, "normal_low": None,
           "record_high": None, "record_low": None,
           "precip": {"day": None, "month": None, "month_normal": None, "year": None, "year_normal": None}}
    section = ""
    for line in text.splitlines():
        head = line.strip().upper()
        for name in _CLI_SECTIONS:
            if head.startswith(name):
                section = name
                break
        row = _CLI_ROW.match(line)
        if not row:
            continue
        label, tokens = row.group(1).upper(), row.group(2).split()
        if section == "TEMPERATURE" and label in ("MAXIMUM", "MINIMUM") and tokens:
            i = 1
            if len(tokens) >= 3 and re.fullmatch(r"\d{3,4}", tokens[1]) and tokens[2].upper() in ("AM", "PM"):
                i = 3  # the time of the extreme
            rest = tokens[i:] + [None] * 3
            key = "high" if label == "MAXIMUM" else "low"
            out[key] = cli_temp(tokens[0])
            out["record_" + key] = cli_record(rest[0], rest[1])
            out["normal_" + key] = cli_temp(rest[2])
        elif section == "PRECIPITATION" and tokens:
            p = out["precip"]
            if label in ("TODAY", "YESTERDAY"):
                p["day"] = cli_amount(tokens[0])
                p["day_normal"] = cli_amount(tokens[3] if len(tokens) >= 6 else tokens[1] if len(tokens) > 1 else None)
            elif label == "MONTH TO DATE":
                p["month"], p["month_normal"] = cli_amount(tokens[0]), cli_amount(tokens[1] if len(tokens) > 1 else None)
            elif label == "SINCE JAN 1":
                p["year"], p["year_normal"] = cli_amount(tokens[0]), cli_amount(tokens[1] if len(tokens) > 1 else None)
    out["precip"].pop("day_normal", None)
    if out["high"] is None and out["low"] is None and out["precip"]["day"] is None:
        raise ValueError("climate report has no observations")
    return out


def almanac_from_cli(station: str, cli: dict) -> dict:
    out = {"station": station, "date": cli["date"].isoformat(), "high": cli["high"], "low": cli["low"],
           "normal_high": cli["normal_high"], "normal_low": cli["normal_low"],
           "record_high": cli["record_high"], "record_low": cli["record_low"], "precip": dict(cli["precip"])}
    if cli["through"]:
        out["through"] = cli["through"]
    return out


_RTP_ISSUED = re.compile(r"\d{3,4}\s+[AP]M\s+[A-Z]{3}\s+[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})")
_RTP_ROW = re.compile(r"^([A-Z0-9]{3,5})\s*:(.*?):\s*(\S+)\s*/\s*(\S+)\s*/\s*(\S+)\s*$")
_RTP_MONTHS = [m[:3] for m in MONTH_NAMES]


def parse_rtp(text: str) -> dict:
    """NWS Salt Lake City 'Regional Temperature and Precipitation Report' (RTPSLC): COOP, CoCoRaHS, ASOS and
    AWOS tables. Only the ASOS/AWOS tables (high / low / precipitation per airport, one full day) are read.

    Returns {'issued': date, 'date': the day the airports' figures belong to, 'stations': {id: {...}}}. The ASOS
    tables run "06Z YESTERDAY to 06Z", so the morning issuance reports the day before its own date.
    Raises ValueError when the text is not an RTP with airport tables."""
    m = _RTP_ISSUED.search(text or "")
    if not m or m.group(1).title()[:3].upper() not in _RTP_MONTHS:
        raise ValueError("not an RTP product")
    issued = date(int(m.group(3)), _RTP_MONTHS.index(m.group(1).upper()) + 1, int(m.group(2)))
    stations, in_table = {}, False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(".BR") and "TAIRVX" in s:
            in_table = True
        elif s.startswith(".END"):
            in_table = False
        elif in_table:
            row = _RTP_ROW.match(s)
            if row:
                hi, lo, pcp = cli_temp(row.group(3)), cli_temp(row.group(4)), cli_amount(row.group(5))
                if hi is not None and lo is not None and lo > hi:
                    hi = lo = None
                stations[row.group(1).upper()] = {"name": title_case_station(row.group(2).strip()),
                                                  "hi": hi, "lo": lo, "pcp": pcp}
    if not stations:
        raise ValueError("RTP has no airport tables")
    return {"issued": issued, "date": issued - timedelta(days=1 if "YESTERDAY" in text.upper() else 0),
            "stations": stations}


_WET_RE = re.compile(r"rain|drizzle|snow|sleet|hail|shower|thunder|flurr|freezing|ice pellets|wintry", re.I)
OBS_PRECIP_COVERAGE = 0.8      # hourly precipitation reports needed before their sum is trusted


def parse_observations(payload: dict) -> list[dict]:
    """api.weather.gov station observations -> [{'time' UTC, 'temp_c', 'precip_in', 'wet'}] newest first.

    Readings flagged X or B (failed quality control) are dropped. precipitationLastHour is converted to inches."""
    out = []
    for f in payload.get("features", []):
        p = f.get("properties") or {}
        t = parse_iso(p.get("timestamp") or "")
        if t is None:
            continue
        temp = p.get("temperature") or {}
        c = temp.get("value")
        if not is_number(c) or temp.get("qualityControl") in ("X", "B"):
            c = None
        rain = p.get("precipitationLastHour") or {}
        amount, unit = rain.get("value"), str(rain.get("unitCode") or "")
        inches = None
        if is_number(amount) and amount >= 0 and rain.get("qualityControl") not in ("X", "B"):
            inches = amount / MM_PER_INCH if unit.endswith(":mm") else amount * 39.3701 if unit.endswith(":m") else None
        out.append({"time": t, "temp_c": c, "precip_in": inches, "has_text": bool(p.get("textDescription")),
                    "wet": bool(_WET_RE.search(p.get("textDescription") or ""))})
    return out


def observed_day(obs: list[dict]) -> dict:
    """High, low, precipitation and the time of the last report from one local day of observations.

    Temperatures are whole degrees Celsius between the hourly reports, so a high or low can be off by a
    degree. Precipitation is the sum of the hourly amounts, trusted only when most hours reported one:
    'T' for a trace, 0.0 for a dry day (when the station reports its weather or amounts at all), else None."""
    temps = [c_to_f(e["temp_c"]) for e in obs if e["temp_c"] is not None]
    temps = [t for t in temps if TEMP_RANGE[0] <= t <= TEMP_RANGE[1]]
    out = {"hi": max(temps) if temps else None, "lo": min(temps) if temps else None, "pcp": None,
           "last": max((e["time"] for e in obs), default=None)}
    if not obs:
        return out
    amounts = [e["precip_in"] for e in obs if e["precip_in"] is not None]
    hours = int((out["last"] - min(e["time"] for e in obs)).total_seconds() // 3600) + 1
    wet = any(e["wet"] for e in obs) or any(a > 0 for a in amounts)
    total = sum(amounts)
    if amounts and len(amounts) / hours >= OBS_PRECIP_COVERAGE:
        out["pcp"] = round(total, 2) if total >= 0.005 else ("T" if wet else 0.0)
    elif not wet and (amounts or sum(e["has_text"] for e in obs) >= len(obs) / 2):
        out["pcp"] = 0.0
    return out


def local_day_bounds(d: date) -> tuple[datetime, datetime]:
    """UTC instants of local midnight at the start and end of day d."""
    return (datetime.combine(d, dtime(0), DENVER).astimezone(timezone.utc),
            datetime.combine(d + timedelta(days=1), dtime(0), DENVER).astimezone(timezone.utc))


def through_label(last: datetime | None, d: date, now: datetime) -> str | None:
    """'5:54 p.m.', the time of the last report, while day d is still going at `now`; None once the day is over."""
    if last is None or now >= local_day_bounds(d)[1]:
        return None
    local = last.astimezone(DENVER)
    return ap_clock(local.hour, local.minute)


# --------------------------------------------------------------------------
# USGS rivers
# --------------------------------------------------------------------------

def parse_usgs_ogc(payload: dict) -> dict[str, dict[str, list[tuple[datetime, float]]]]:
    """OGC API features -> {site: {parameter code: [(UTC time, value)] oldest first}}."""
    out: dict[str, dict[str, list]] = {}
    for f in payload.get("features", []):
        p = f.get("properties", {})
        t = parse_iso(p.get("time", ""))
        try:
            v = float(p.get("value"))
        except (TypeError, ValueError):
            continue
        site = str(p.get("monitoring_location_id", "")).removeprefix("USGS-")
        if t is None or not site or not math.isfinite(v):
            continue
        out.setdefault(site, {}).setdefault(str(p.get("parameter_code")), []).append((t, v))
    return {s: {k: sorted(v) for k, v in params.items()} for s, params in out.items()}


def parse_usgs_legacy(payload: dict) -> dict[str, dict[str, list[tuple[datetime, float]]]]:
    out: dict[str, dict[str, list]] = {}
    for ts in payload["value"]["timeSeries"]:
        site = ts["sourceInfo"]["siteCode"][0]["value"]
        param = ts["variable"]["variableCode"][0]["value"]
        no_data = ts["variable"].get("noDataValue")
        for block in ts.get("values", []):
            for row in block.get("value", []):
                try:
                    v = float(row["value"])
                except (TypeError, ValueError, KeyError):
                    continue
                t = parse_iso(row.get("dateTime", ""))
                if t is None or not math.isfinite(v) or v == no_data:
                    continue
                out.setdefault(site, {}).setdefault(param, []).append((t, v))
    return {s: {k: sorted(v) for k, v in params.items()} for s, params in out.items()}


def river_trend(gage: list[tuple[datetime, float]]) -> str | None:
    """'up'/'down' if the gage height moved more than 0.02 ft against the reading ~24 hours earlier."""
    if not gage:
        return None
    t_now, v_now = gage[-1]
    target = t_now - TREND_WINDOW
    t_old, v_old = min(gage[:-1] or gage, key=lambda r: abs(r[0] - target))
    if t_old == t_now or abs(t_old - target) > TREND_TOLERANCE:
        return None
    delta = v_now - v_old
    return "up" if delta > TREND_STEP_FT else "down" if delta < -TREND_STEP_FT else "steady"


def build_river(name: str, site: str, series: dict[str, list]) -> dict:
    flow = series.get("00060") or []
    value = None
    if flow:
        raw = flow[-1][1]
        value = round_half_up(raw) if abs(raw) >= 100 else round(raw, 1)
    return {"name": name, "site": site, "flow_cfs": value,
            "trend": river_trend(series.get("00065") or []),
            "time": iso_utc(flow[-1][0]) if flow else None}


# --------------------------------------------------------------------------
# Reservoirs (a snapshot of the tracker's data, taken when the edition is prepared)
# --------------------------------------------------------------------------

def build_reservoirs(site: dict) -> dict:
    """The seven reservoirs of the box from the tracker's site.json: name without "Reservoir", percent
    full, alphabetical, and the range of dates the readings are from."""
    items, dates = [], []
    for r in site.get("reservoirs") or []:
        if not isinstance(r, dict) or r.get("id") not in RESERVOIR_IDS:
            continue
        latest = r.get("latest") if isinstance(r.get("latest"), dict) else {}
        pct = latest.get("pct")
        items.append({"name": re.sub(r"\s+Reservoir\b", "", str(r.get("name") or r["id"])).strip(),
                      "pct": round(pct, 1) if is_number(pct) else None})
        if isinstance(latest.get("date"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", latest["date"]):
            dates.append(latest["date"])
    if not items:
        raise ValueError("no reservoirs in the tracker data")
    items.sort(key=lambda x: x["name"].lower())
    return {"date_from": min(dates) if dates else None, "date_to": max(dates) if dates else None, "items": items}


# --------------------------------------------------------------------------
# AirNow
# --------------------------------------------------------------------------

AQI_CATEGORIES = ["Good", "Moderate", "Unhealthy for Sensitive Groups", "Unhealthy", "Very Unhealthy", "Hazardous"]
AQI_CEILINGS = [50, 100, 150, 200, 300]


def airnow_field(row: dict, *names):
    """First present field among `names`, ignoring case and punctuation.

    AirNow's 2026 replacement service renamed its fields (camelCase, flat
    category) and its documentation sits behind a login, so both the old and
    the new spellings are accepted.
    """
    flat = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in row.items()}
    for name in names:
        value = flat.get(re.sub(r"[^a-z0-9]", "", name.lower()))
        if value is not None and value != "":
            return value
    return None


def airnow_category(row: dict) -> tuple[int, str | None]:
    """(number 1-6 or 0, name) from a nested or flat category, else from the AQI itself."""
    cat = airnow_field(row, "Category")
    nested = cat if isinstance(cat, dict) else {}
    number = airnow_field(nested, "Number") if nested else None
    name = airnow_field(nested, "Name") if nested else None
    if number is None:
        number = airnow_field(row, "categoryNumber", "aqiCategoryNumber", "aqiCategory")
    if name is None:
        name = airnow_field(row, "categoryName", "aqiCategoryName") or (cat if isinstance(cat, str) else None)
    if not is_number(number):
        number = None
    lowered = [c.lower() for c in AQI_CATEGORIES]
    if number is None and isinstance(name, str) and name.strip().lower() in lowered:
        number = lowered.index(name.strip().lower()) + 1
    aqi = airnow_field(row, "AQI", "forecastAQI")
    if number is None and is_number(aqi) and aqi >= 0:
        number = next((i + 1 for i, top in enumerate(AQI_CEILINGS) if aqi <= top), 6)
    if name is None and number is not None and 1 <= number <= 6:
        name = AQI_CATEGORIES[int(number) - 1]
    return (int(number) if number is not None else 0), (name.strip() if isinstance(name, str) else None)


def parse_airnow_area(rows, today: date) -> dict | None:
    """Pick the forecast for `today` (the edition date), else the nearest later date, else the latest earlier
    one, and report the worst pollutant."""
    def day(r):
        return str(airnow_field(r, "DateForecast", "dateValid", "validDate", "forecastDate") or "").strip()[:10]

    rows = [r for r in rows if isinstance(r, dict) and day(r)]
    if not rows:
        return None
    dates = {day(r) for r in rows}
    upcoming = sorted(d for d in dates if d >= today.isoformat())
    chosen = today.isoformat() if today.isoformat() in dates else (upcoming[0] if upcoming else max(dates))
    todays = [r for r in rows if day(r) == chosen]

    def severity(r):
        aqi = airnow_field(r, "AQI", "forecastAQI")
        return (airnow_category(r)[0], aqi if is_number(aqi) else -1)

    worst = max(todays, key=severity)
    aqi = airnow_field(worst, "AQI", "forecastAQI")
    return {"date": chosen, "category": airnow_category(worst)[1],
            "pollutant": airnow_field(worst, "ParameterName", "parameter", "pollutant"),
            "aqi": aqi if is_number(aqi) and aqi >= 0 else None}


def build_air_quality(areas: list[dict], today: date) -> dict | None:
    """areas: [{'name', 'rows'}]; the section date is the earliest forecast date used."""
    out, dates = [], []
    for a in areas:
        p = parse_airnow_area(a["rows"], today)
        if p is None:
            continue
        dates.append(p["date"])
        out.append({"name": a["name"], "category": p["category"], "aqi": p["aqi"], "pollutant": p["pollutant"]})
    return {"date": min(dates), "areas": out} if out else None


# --------------------------------------------------------------------------
# NWS snowfall for ski resorts
# --------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def parse_valid_time(text: str) -> tuple[datetime, timedelta] | None:
    """'2026-11-19T12:00:00+00:00/PT6H' -> (aware start, duration); None if unreadable or empty."""
    start_text, _, duration_text = str(text).partition("/")
    start, m = parse_iso(start_text), _DURATION_RE.match(duration_text.strip())
    if start is None or m is None:
        return None
    days, hours, minutes = (int(g or 0) for g in m.groups())
    duration = timedelta(days=days, hours=hours, minutes=minutes)
    return (start, duration) if duration > timedelta(0) else None


def parse_snowfall(payload: dict) -> tuple[list[tuple[datetime, datetime, float | None]], float | None]:
    """(blocks, cell elevation in metres) from a gridpoint reply; a block is (start, end, mm or None)."""
    props = payload["properties"]
    series = props["snowfallAmount"]
    if series.get("uom") not in (None, "wmoUnit:mm"):
        raise ValueError(f"unexpected snowfall unit {series.get('uom')!r}")
    blocks = []
    for v in series["values"]:
        span = parse_valid_time(v.get("validTime"))
        if span is None:
            continue
        mm = v.get("value")
        blocks.append((span[0], span[0] + span[1], mm if is_number(mm) and mm >= 0 else None))
    if not blocks:
        raise ValueError("no snowfall values")
    elev = (props.get("elevation") or {}).get("value")
    return blocks, elev if is_number(elev) else None


def snow_inches(blocks: list[tuple[datetime, datetime, float | None]], d: date) -> float | None:
    """Unrounded inches that fall on local day `d`. Each block counts by the hours it overlaps
    the day (a block from 11 p.m. to 5 a.m. is split 1 hour / 5 hours). None when no block with a value covers the day."""
    lo = datetime.combine(d, dtime(0), DENVER).astimezone(timezone.utc)
    hi = datetime.combine(d + timedelta(days=1), dtime(0), DENVER).astimezone(timezone.utc)
    total, covered = 0.0, False
    for start, end, mm in blocks:
        seconds = (min(end, hi) - max(start, lo)).total_seconds()
        if mm is None or seconds <= 0:
            continue
        covered = True
        total += mm * seconds / (end - start).total_seconds()
    return total / MM_PER_INCH if covered else None


def round_tenth(x: float) -> float:
    return round_half_up(round(x, 6) * 10) / 10


def ski_days(blocks, dates: list[date]) -> tuple[list[float | None], float | None]:
    """(inches per day rounded to a tenth, total of the unrounded days rounded to a tenth); None where unknown."""
    raw = [snow_inches(blocks, d) for d in dates]
    known = [x for x in raw if x is not None]
    return [None if x is None else round_tenth(x) for x in raw], (round_tenth(sum(known)) if known else None)


def elevation_ft(metres: float | None) -> int | None:
    """Grid cell elevation in feet, to the nearest 100."""
    return None if metres is None else round_half_up(metres * FEET_PER_METRE / 100) * 100


# --------------------------------------------------------------------------
# Carrying over previous values
# --------------------------------------------------------------------------

def carry_age_ok(prev: dict, section: str, now: datetime) -> bool:
    stamp = parse_iso((prev.get("updated") or {}).get(section) or "")
    return stamp is not None and timedelta(0) <= now - stamp < CARRY_MAX_AGE


def carried(prev: dict, section: str, now: datetime):
    """(value, updated) from the previous file if it is less than 24 hours old, else (None, None)."""
    if prev.get(section) is not None and carry_age_ok(prev, section, now):
        return prev[section], prev["updated"][section]
    return None, None


def same_edition(prev: dict, edition: date) -> bool:
    return (prev.get("edition") or {}).get("date") == edition.isoformat()


def prev_city_cells(prev: dict, section: str, now: datetime, same: dict, key: str = "cities") -> dict[str, dict]:
    """Previous rows (`key`, cities by default) of a section, usable only if fresh and for the same days
    (`same` is checked against prev)."""
    old = prev.get(section)
    if not isinstance(old, dict) or not carry_age_ok(prev, section, now):
        return {}
    if any(old.get(k) != v for k, v in same.items()):
        return {}
    return {c["name"]: c for c in old.get(key, []) if isinstance(c, dict) and "name" in c}


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------

class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Client:
    """Thin HTTP layer: User-Agent on everything, retries with backoff, a total time budget, a request count."""

    def __init__(self, urlopen=urllib.request.urlopen, sleep=time.sleep, budget: float = TIME_BUDGET_SECONDS):
        self._urlopen = urlopen
        self._sleep = sleep
        self._deadline = time.monotonic() + budget
        self._lock = threading.Lock()
        self.requests = 0

    def get_json(self, url: str, body: dict | None = None, timeout: int = 30, retries: int = 3):
        """GET (or POST of `body` as JSON). Retries 5xx/429/network errors `retries` times, 2s, 4s, 8s apart."""
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        last: FetchError | None = None
        for attempt in range(retries + 1):
            if time.monotonic() > self._deadline:
                raise FetchError("time budget exhausted")
            with self._lock:
                self.requests += 1
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with self._urlopen(req, timeout=timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as exc:
                last = FetchError(f"HTTP {exc.code}", exc.code)
                if exc.code not in (408, 425, 429) and exc.code < 500:
                    raise last from None
            except (OSError, ValueError, http.client.HTTPException) as exc:
                last = FetchError(str(exc) or type(exc).__name__)
            if attempt < retries:
                self._sleep(2 * 2 ** attempt)
        raise last


def _round4(x: float) -> str:
    return f"{x:.4f}"


def grid_key(lat: float, lon: float) -> str:
    return f"{_round4(lat)},{_round4(lon)}"


def lookup_grid(client: Client, lat: float, lon: float) -> dict:
    payload = client.get_json(NWS_POINTS_URL.format(lat=_round4(lat), lon=_round4(lon)))
    p = payload["properties"]
    rel = (p.get("relativeLocation") or {}).get("properties", {})
    return {"office": p["gridId"], "gridX": p["gridX"], "gridY": p["gridY"],
            "near": ", ".join(x for x in (rel.get("city"), rel.get("state")) if x)}


def fetch_nws(client: Client, grid: dict, grid_lock: threading.Lock, place: dict):
    """(periods, updated) for a place; looks up and caches the grid cell when it is not cached yet."""
    key = grid_key(place["lat"], place["lon"])
    refreshed = False
    while True:
        with grid_lock:
            cell = grid.get(key)
        if cell is None:
            cell = lookup_grid(client, place["lat"], place["lon"])
            cell["name"] = place["name"]
            with grid_lock:
                grid[key] = cell
            refreshed = True
        try:
            url = NWS_FORECAST_URL.format(office=cell["office"], x=cell["gridX"], y=cell["gridY"])
            return parse_nws_forecast(client.get_json(url))
        except FetchError as exc:
            if exc.status == 404 and not refreshed:  # the cached cell went away; look it up once more
                with grid_lock:
                    grid.pop(key, None)
                continue
            raise
        except (KeyError, ValueError, TypeError) as exc:
            raise FetchError(f"unexpected NWS reply ({exc!r})") from None


def fetch_ski(client: Client, grid: dict, grid_lock: threading.Lock, place: dict):
    """(snowfall blocks, cell elevation in metres) for a resort; the grid cell comes from the same cache as the forecasts."""
    key = grid_key(place["lat"], place["lon"])
    refreshed = False
    while True:
        with grid_lock:
            cell = grid.get(key)
        if cell is None:
            cell = lookup_grid(client, place["lat"], place["lon"])
            cell["name"] = place["name"]
            with grid_lock:
                grid[key] = cell
            refreshed = True
        try:
            url = NWS_GRID_DATA_URL.format(office=cell["office"], x=cell["gridX"], y=cell["gridY"])
            return parse_snowfall(client.get_json(url, timeout=SKI_TIMEOUT))
        except FetchError as exc:
            if exc.status == 404 and not refreshed:  # the cached cell went away; look it up once more
                with grid_lock:
                    grid.pop(key, None)
                continue
            raise
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise FetchError(f"unexpected NWS reply ({exc!r})") from None


def fetch_met(client: Client, place: dict) -> list[dict]:
    url = MET_URL.format(lat=_round4(place["lat"]), lon=_round4(place["lon"]))
    try:
        return parse_met(client.get_json(url))
    except (KeyError, ValueError, TypeError) as exc:
        raise FetchError(f"unexpected MET reply ({exc!r})") from None


def fetch_usgs(client: Client, sites: list[str], now: datetime) -> tuple[dict, str]:
    """New OGC API first (one request, keyless), the legacy service as fallback. Returns (series, which)."""
    start = iso_utc(now - USGS_HISTORY)
    try:
        url = USGS_OGC_URL.format(sites=",".join("USGS-" + s for s in sites), start=start)
        series = parse_usgs_ogc(client.get_json(url, timeout=60))
        if series:
            return series, "ogc"
        reason = "no data"
    except (FetchError, KeyError, ValueError, TypeError) as exc:
        reason = str(exc)
    try:
        series = parse_usgs_legacy(client.get_json(USGS_LEGACY_URL.format(sites=",".join(sites)), timeout=60))
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        raise FetchError(f"unexpected USGS reply ({exc!r}); new API said: {reason}") from None
    return series, "legacy"


def fetch_cli(client: Client, loc: str, d: date, now: datetime | None = None) -> dict | None:
    """The newest climate report (CLI) for station `loc` whose summary is for day d, or None.

    The list is newest first and holds two issuances a day: the afternoon one (valid as of 4 or 5 p.m.) and a
    complete one after midnight. Only those issued between noon on d and 2 p.m. the next day can be d's;
    the header date is checked, so a product for another day is never used. Products issued after `now`
    are ignored, so a replay with --now sees what was published at that moment."""
    listing = client.get_json(NWS_PRODUCT_LIST_URL.format(type="CLI", loc=loc)).get("@graph") or []
    lo, hi = datetime.combine(d, dtime(12), DENVER), datetime.combine(d + timedelta(days=1), dtime(14), DENVER)
    found = []
    for item in listing:
        issued = parse_iso(item.get("issuanceTime") or "")
        if issued is not None and lo <= issued < hi and item.get("id") and (now is None or issued <= now):
            found.append((issued, item["id"]))
    for _, pid in sorted(found, reverse=True)[:3]:
        try:
            cli = parse_cli(client.get_json(NWS_PRODUCT_URL.format(id=pid)).get("productText") or "")
        except ValueError:
            continue
        if cli["date"] == d:
            return cli
    return None


def fetch_rtp(client: Client, d: date) -> dict | None:
    """The Salt Lake City RTP product whose airport tables are for day d, or None.

    api.weather.gov currently lists no RTP products at all (the last one on forecast.weather.gov is from
    June 16, 2026), so this normally costs one request and returns None."""
    listing = client.get_json(NWS_PRODUCT_LIST_URL.format(type="RTP", loc="SLC")).get("@graph") or []
    for item in listing[:3]:
        try:
            rtp = parse_rtp(client.get_json(NWS_PRODUCT_URL.format(id=item["id"])).get("productText") or "")
        except (ValueError, KeyError):
            continue
        if rtp["date"] == d:
            return rtp
    return None


def fetch_observed_day(client: Client, station: str, d: date, now: datetime) -> dict:
    """observed_day() for a station and local day d, up to `now` (or the end of the day)."""
    start, end = local_day_bounds(d)
    end = min(end, now)
    if end <= start:
        raise FetchError(f"{d.isoformat()} has not started")
    url = NWS_OBS_URL.format(station=station, start=iso_utc(start), end=iso_utc(end))
    try:
        obs = parse_observations(client.get_json(url, timeout=40))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise FetchError(f"unexpected observations reply ({exc!r})") from None
    result = observed_day(obs)
    if result["hi"] is None and result["lo"] is None:
        raise FetchError(f"no temperature reports from {station} on {d.isoformat()}")
    return result


# --------------------------------------------------------------------------
# Collecting the sections
# --------------------------------------------------------------------------

def short_error(exc: Exception) -> str:
    text = str(exc) if isinstance(exc, FetchError) else f"{type(exc).__name__}: {exc}"
    return text.replace("\n", " ")[:160]


class Collector:
    """Builds every section; `client` is the only thing that touches the network.

    `edition` (E) is the newspaper date; forecasts are for E and `day` (E-1) is the day the page is prepared."""

    def __init__(self, cfg: dict, prev: dict, grid: dict, now: datetime, client: Client, airnow_key: str | None,
                 site: dict | None = None):
        self.cfg, self.prev, self.grid, self.now, self.client, self.airnow_key = cfg, prev, grid, now, client, airnow_key
        self.site = site
        self.edition = edition_date(now)
        self.day = self.edition - timedelta(days=1)
        self.out: dict = {}
        self.updated: dict = {}
        self.errors: list[str] = []
        self.failed: list[str] = []      # sections that could not be fetched this run
        self.attempted: list[str] = []
        self.grid_lock = threading.Lock()
        self.usgs_api = None
        self.sources: dict[str, str] = {}   # which source each same-day section used, for the log
        self.nws: dict[str, tuple | Exception] = {}
        self.ski: dict[str, tuple | Exception] = {}

    # -- bookkeeping --------------------------------------------------------

    def ok(self, section: str, value) -> None:
        self.out[section] = value
        self.updated[section] = iso_utc(self.now)

    def fail(self, section: str, exc: Exception | str) -> None:
        """Keep the previous value if it is from this edition and fresh enough, otherwise null; remember the
        message. (Yesterday's edition is never carried into today's.)"""
        self.failed.append(section)
        self.errors.append(f"{section}: {short_error(exc) if isinstance(exc, Exception) else exc}")
        value, stamp = carried(self.prev, section, self.now) if same_edition(self.prev, self.edition) else (None, None)
        self.out[section] = value
        self.updated[section] = stamp

    def section(self, name: str, build) -> None:
        self.attempted.append(name)
        try:
            self.ok(name, build())
        except Exception as exc:  # one feed must never take the whole run down
            self.fail(name, exc)

    # -- NWS shared by slc, utah_map, utah_extended, nation ----------------

    def places_for_nws(self) -> list[dict]:
        cfg = self.cfg
        seen, places = set(), []
        for p in [cfg["slc"], *cfg["utah_map"], *cfg["nation"]]:
            key = grid_key(p["lat"], p["lon"])
            if key not in seen:
                seen.add(key)
                places.append(p)
        return places

    def fetch_all_nws(self) -> None:
        places = self.places_for_nws()

        def one(place):
            try:
                return fetch_nws(self.client, self.grid, self.grid_lock, place)
            except Exception as exc:
                return exc

        with concurrent.futures.ThreadPoolExecutor(max_workers=NWS_WORKERS) as pool:
            for place, result in zip(places, pool.map(one, places)):
                self.nws[grid_key(place["lat"], place["lon"])] = result

    def fetch_all_ski(self) -> None:
        resorts = self.cfg["ski"]

        def one(resort):
            try:
                return fetch_ski(self.client, self.grid, self.grid_lock, resort)
            except Exception as exc:
                return exc

        with concurrent.futures.ThreadPoolExecutor(max_workers=NWS_WORKERS) as pool:
            for resort, result in zip(resorts, pool.map(one, resorts)):
                self.ski[resort["name"]] = result

    def nws_for(self, place: dict):
        result = self.nws.get(grid_key(place["lat"], place["lon"]))
        if result is None:
            raise FetchError("not fetched")
        if isinstance(result, Exception):
            raise result
        return result

    # -- sections ------------------------------------------------------------

    def build_slc(self) -> dict:
        periods, issued = self.nws_for(self.cfg["slc"])
        if not periods:
            raise ValueError("NWS returned no periods")
        met_days: dict[date, dict] = {}
        if outlook_needs_met(periods, self.edition):
            try:
                entries = fetch_met(self.client, self.cfg["slc"])
                met_days = {self.edition + timedelta(days=i): met_day(entries, self.edition + timedelta(days=i), DENVER)
                            for i in range(1, OUTLOOK_DAYS + 1)}
            except FetchError as exc:
                self.errors.append(f"slc/met: {short_error(exc)}")
        return {"summary": build_summary(periods, self.edition), "issued": issued,
                "outlook": build_outlook(periods, self.edition, met_days)}

    # The almanac is for `day`, with figures up to press time. Sources in order: the NWS climate report (CLI) for
    # the day; NWS station observations with ACIS normals, records and totals; ACIS alone for the last complete day.

    def acis_almanac(self, d: date, observed: dict | None = None) -> dict:
        cfg = self.cfg["almanac"]
        stn = self.client.get_json(ACIS_URL.format(endpoint="StnData"), body={
            "sid": cfg["sid"], "sdate": d.isoformat(), "edate": d.isoformat(), "elems": ALMANAC_ELEMS})
        row = stn["data"][0]
        records = []
        try:  # records are a bonus: the rest of the almanac is still worth publishing without them
            records = self.client.get_json(ACIS_URL.format(endpoint="StnData"), body={
                "sid": cfg["sid"], "sdate": "por", "edate": "por", "elems": RECORD_ELEMS}, timeout=60)["smry"]
        except (FetchError, KeyError, TypeError) as exc:
            self.errors.append(f"almanac/records: {short_error(exc)}")
        return build_almanac(cfg["station"], d, row, records, observed)

    def build_almanac(self) -> dict:
        cfg, d = self.cfg["almanac"], self.day
        try:
            cli = fetch_cli(self.client, cfg.get("cli", "SLC"), d, self.now)
            if cli:
                self.sources["almanac"] = "nws-cli"
                return almanac_from_cli(cfg["station"], cli)
            self.errors.append(f"almanac/cli: no climate report for {d.isoformat()} yet")
        except (FetchError, KeyError, TypeError, AttributeError) as exc:
            self.errors.append(f"almanac/cli: {short_error(exc)}")
        try:
            seen = fetch_observed_day(self.client, cfg.get("obs", cfg["sid"]), d, self.now)
            out = self.acis_almanac(d, {"hi": seen["hi"], "lo": seen["lo"], "pcp": seen["pcp"]})
            through = through_label(seen["last"], d, self.now)
            if through:
                out["through"] = through
            self.sources["almanac"] = "nws-observations+acis"
            return out
        except (FetchError, KeyError, TypeError, ValueError, IndexError) as exc:
            self.errors.append(f"almanac/observations: {short_error(exc)}")
        error: Exception | None = None
        for d2 in (d, d - timedelta(days=1)):   # the last complete day, labelled by its own date
            try:
                out = self.acis_almanac(d2)
                self.sources["almanac"] = "acis"
                return out
            except (FetchError, KeyError, TypeError, ValueError, IndexError) as exc:
                error = exc
        raise error

    def build_air_quality(self) -> dict:
        areas = []
        for a in self.cfg["air_quality"]:
            try:
                rows = self.client.get_json(AIRNOW_URL.format(zip=a["zip"], key=self.airnow_key))
                if not areas and isinstance(rows, list) and rows:
                    # public forecast data, logged so a field rename upstream is visible in the job log
                    print(f"airnow sample ({len(rows)} rows): {json.dumps(rows[0])[:700]}", file=sys.stderr)
                areas.append({"name": a["name"], "rows": rows})
            except FetchError as exc:
                self.errors.append(f"air_quality/{a['name']}: {short_error(exc).replace(self.airnow_key, '***')}")
        result = build_air_quality(areas, self.edition)
        if result is None:
            raise ValueError("no forecast returned for any area")
        # a failed area keeps its old row, so the three areas stay together
        old = {x["name"]: x for x in (self.prev.get("air_quality") or {}).get("areas", [])}
        have = {x["name"] for x in result["areas"]}
        if old and carry_age_ok(self.prev, "air_quality", self.now):
            for a in self.cfg["air_quality"]:
                if a["name"] not in have and a["name"] in old:
                    result["areas"].append(old[a["name"]])
            order = [a["name"] for a in self.cfg["air_quality"]]
            result["areas"].sort(key=lambda x: order.index(x["name"]))
        return result

    def build_rivers(self) -> list[dict]:
        sites = [r["site"] for r in self.cfg["rivers"]]
        series, self.usgs_api = fetch_usgs(self.client, sites, self.now)
        out = []
        for r in self.cfg["rivers"]:
            if r["site"] in series and series[r["site"]].get("00060"):
                out.append(build_river(r["name"], r["site"], series[r["site"]]))
            else:
                self.errors.append(f"rivers/{r['name']}: no discharge reading")
                old = next((x for x in self.prev.get("rivers") or [] if x.get("site") == r["site"]), None)
                out.append(old if old and carry_age_ok(self.prev, "rivers", self.now) else
                           {"name": r["name"], "site": r["site"], "flow_cfs": None, "trend": None, "time": None})
        if all(x["flow_cfs"] is None for x in out):
            raise ValueError("no discharge readings")
        return out

    def build_reservoirs(self) -> dict:
        if self.site is None:
            raise FetchError("tracker data (public/data/site.json) not readable")
        return build_reservoirs(self.site)

    def build_utah_map(self) -> dict:
        old = prev_city_cells(self.prev, "utah_map", self.now, {"date": self.edition.isoformat()})
        cities, failures = [], 0
        for c in self.cfg["utah_map"]:
            try:
                periods, _ = self.nws_for(c)
                cell = cell_from_nws(periods, self.edition)
                hi, lo, icon = cell["hi"], cell["lo"], cell["icon"]
            except Exception as exc:
                failures += 1
                self.errors.append(f"utah_map/{c['name']}: {short_error(exc)}")
                prev_c = old.get(c["name"], {})
                hi, lo, icon = prev_c.get("hi"), prev_c.get("lo"), prev_c.get("icon")
            cities.append({"name": c["name"], "lat": c["lat"], "lon": c["lon"], "hi": hi, "lo": lo, "icon": icon})
        if failures == len(cities):
            raise FetchError("every city failed")
        return {"date": self.edition.isoformat(), "cities": cities}

    def matrix(self, section: str, cities: list[dict], columns: list[dict], cell_for) -> dict:
        """Shared shape of utah_extended / nation / world. cell_for(city, column_index) -> {'hi','lo','w'}."""
        old = prev_city_cells(self.prev, section, self.now, {"days": columns})
        rows, failures = [], 0
        for c in cities:
            try:
                days = [{k: cell[k] for k in ("hi", "lo", "w")} for cell in cell_for(c)]
            except Exception as exc:
                failures += 1
                self.errors.append(f"{section}/{c['name']}: {short_error(exc)}")
                days = old.get(c["name"], {}).get("days") or [{"hi": None, "lo": None, "w": None} for _ in columns]
            rows.append({"name": c["name"], "days": days})
        if failures == len(cities):
            raise FetchError("every city failed")
        return {"days": columns, "cities": rows}

    def build_utah_extended(self) -> dict:
        by_name = {c["name"]: c for c in self.cfg["utah_map"]}
        cities = [by_name[n] for n in self.cfg["utah_extended"]]
        columns = day_columns(self.edition, 2, with_today=False)
        dates = [date.fromisoformat(c["date"]) for c in columns]

        def cell_for(city):
            periods, _ = self.nws_for(city)
            return [cell_from_nws(periods, d) for d in dates]
        return self.matrix("utah_extended", cities, columns, cell_for)

    def build_ski(self) -> dict:
        columns = day_columns(self.edition, SKI_DAYS, with_today=True)
        dates = [date.fromisoformat(c["date"]) for c in columns]
        old = prev_city_cells(self.prev, "ski", self.now, {"days": columns}, key="resorts")
        rows, failures = [], 0
        for r in self.cfg["ski"]:
            try:
                result = self.ski.get(r["name"])
                if result is None:
                    raise FetchError("not fetched")
                if isinstance(result, Exception):
                    raise result
                blocks, metres = result
                days, total = ski_days(blocks, dates)
                row = {"name": r["name"], "elev_ft": elevation_ft(metres), "days": days, "total": total}
            except Exception as exc:
                failures += 1
                self.errors.append(f"ski/{r['name']}: {short_error(exc)}")
                row = old.get(r["name"]) or {"name": r["name"], "elev_ft": None, "days": [None] * len(columns), "total": None}
            rows.append(row)
        if failures == len(rows):
            raise FetchError("every resort failed")
        return {"days": columns, "resorts": rows}

    def build_nation(self) -> dict:
        columns = day_columns(self.edition, 2, with_today=True)
        dates = [date.fromisoformat(c["date"]) for c in columns]

        def cell_for(city):
            periods, _ = self.nws_for(city)
            return [cell_from_nws(periods, d) for d in dates]
        return self.matrix("nation", self.cfg["nation"], columns, cell_for)

    def build_world(self) -> dict:
        """E and E+1 in every city's own time zone. MET's series starts at the current hour, so for cities where
        E has already begun (east Asia, Australia at press time) the early hours of E are not in it."""
        columns = day_columns(self.edition, 2, with_today=True)
        entries: dict[str, list[dict] | Exception] = {}
        for c in self.cfg["world"]:  # one request per city, one after another
            try:
                entries[c["name"]] = fetch_met(self.client, c)
            except Exception as exc:
                entries[c["name"]] = exc

        def cell_for(city):
            result = entries[city["name"]]
            if isinstance(result, Exception):
                raise result
            tz = ZoneInfo(city["tz"])
            return [met_day(result, self.edition + timedelta(days=i), tz) for i in range(2)]
        return self.matrix("world", self.cfg["world"], columns, cell_for)

    # The Utah table is for `day`. Per station, in order: the RTP product (airports; not currently published), the
    # station's own climate report (CLI) where the NWS issues one, then NWS observations. If fewer than half of the
    # cities come out, ACIS's last complete day is used for the whole table.

    def station_day(self, spec: dict, rtp: dict | None) -> dict:
        """{'hi', 'lo', 'pcp', 'source', 'through_at'} for one station spec ({'obs', 'cli'?}), or an Exception."""
        d, sid = self.day, spec["obs"]
        try:
            row = (rtp or {}).get("stations", {}).get(sid[1:] if sid.startswith("K") and len(sid) == 4 else sid)
            if row and not (row["hi"] is None and row["lo"] is None and row["pcp"] is None):
                return {"hi": row["hi"], "lo": row["lo"], "pcp": row["pcp"], "source": "rtp", "through_at": None}
            if spec.get("cli"):
                try:
                    cli = fetch_cli(self.client, spec["cli"], d, self.now)
                except (FetchError, KeyError, TypeError, AttributeError) as exc:
                    cli = None
                    self.errors.append(f"utah_yesterday/{spec['name']}: climate report: {short_error(exc)}")
                if cli:
                    at = cli["through_at"]
                    return {"hi": cli["high"], "lo": cli["low"], "pcp": cli["precip"]["day"], "source": "cli",
                            "through_at": datetime.combine(d, dtime(*at), DENVER) if at else None}
            seen = fetch_observed_day(self.client, sid, d, self.now)
            return {"hi": seen["hi"], "lo": seen["lo"], "pcp": seen["pcp"], "source": "obs",
                    "through_at": seen["last"] if through_label(seen["last"], d, self.now) else None}
        except Exception as exc:
            return exc

    def acis_table(self) -> dict:
        error: Exception | None = None
        for d in (self.day, self.day - timedelta(days=1)):
            try:
                reply = self.client.get_json(ACIS_URL.format(endpoint="MultiStnData"), body={
                    "state": "UT", "date": d.isoformat(), "elems": [{"name": "maxt"}, {"name": "mint"}, {"name": "pcpn"}],
                    "meta": ["name", "sids", "elev"]}, timeout=60)
                result, problems = build_utah_yesterday(d, reply["data"], self.cfg["utah_yesterday"])
            except (FetchError, KeyError, TypeError, ValueError) as exc:
                error = exc
                continue
            if sum(1 for c in result["cities"] if c["hi"] is not None or c["lo"] is not None) * 2 >= len(result["cities"]):
                for p in problems:
                    self.errors.append(f"utah_yesterday/{p}")
                return result
            error = ValueError(f"ACIS has few reports for {d.isoformat()}")
        raise error

    def build_utah_yesterday(self) -> dict:
        cfg = self.cfg
        specs = [{**c, "extra": False} for c in cfg["utah_yesterday"]] + [{**x, "extra": True} for x in cfg.get("utah_extra", [])]
        rtp = None
        try:
            rtp = fetch_rtp(self.client, self.day)
        except (FetchError, KeyError, TypeError, AttributeError) as exc:
            self.errors.append(f"utah_yesterday/rtp: {short_error(exc)}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=NWS_WORKERS) as pool:
            results = list(pool.map(lambda sp: self.station_day(sp, rtp), specs))
        cities, rows, cutoffs, used = [], [], [], set()
        for sp, r in zip(specs, results):
            if isinstance(r, Exception):
                self.errors.append(f"utah_yesterday/{sp['name']}: {short_error(r)}")
                r = {"hi": None, "lo": None, "pcp": None, "source": None, "through_at": None}
            else:
                used.add(r["source"])
                if r["through_at"]:
                    cutoffs.append(r["through_at"])
            rows.append({"station": sp.get("station") or sp["name"], "hi": r["hi"], "lo": r["lo"], "pcp": r["pcp"]})
            if not sp["extra"]:
                cities.append({"name": sp["name"], "hi": r["hi"], "lo": r["lo"], "pcp": r["pcp"]})
        have = sum(1 for c in cities if c["hi"] is not None or c["lo"] is not None)
        if have * 2 < len(cities):
            self.errors.append(f"utah_yesterday: only {have} of {len(cities)} cities from NWS; using ACIS")
            self.sources["utah_yesterday"] = "acis"
            return self.acis_table()
        self.sources["utah_yesterday"] = "+".join(sorted(used))
        out = {"date": self.day.isoformat(), **extremes_of(rows), "cities": cities}
        if cutoffs:
            # The typical cutoff, to the hour. The earliest would let one station that went quiet
            # in the morning mislabel a table whose other stations ran to press time.
            typical = sorted(cutoffs)[len(cutoffs) // 2].astimezone(DENVER)
            out["through"] = ap_clock(typical.hour, 0)
        return out

    # -- the run ---------------------------------------------------------------

    def run(self) -> dict:
        self.fetch_all_nws()
        self.section("slc", self.build_slc)
        self.section("almanac", self.build_almanac)
        if self.airnow_key:
            self.section("air_quality", self.build_air_quality)
        else:  # not an error: the key is optional. Keep a fresh previous forecast (of any edition: its date is
            # on the page) so a keyless run, such as a developer's machine, cannot wipe what the keyed job published.
            self.out["air_quality"], self.updated["air_quality"] = carried(self.prev, "air_quality", self.now)
        self.section("rivers", self.build_rivers)
        self.section("reservoirs", self.build_reservoirs)
        self.section("utah_map", self.build_utah_map)
        self.section("utah_yesterday", self.build_utah_yesterday)
        self.section("utah_extended", self.build_utah_extended)
        self.fetch_all_ski()
        self.section("ski", self.build_ski)
        self.section("nation", self.build_nation)
        self.section("world", self.build_world)
        doc = {"generated": iso_utc(self.now), "edition": {"date": self.edition.isoformat(), "prepared": iso_utc(self.now)},
               "today": self.edition.isoformat()}
        doc.update({name: self.out[name] for name in SECTIONS})
        doc["updated"] = {name: self.updated[name] for name in SECTIONS}
        doc["errors"] = self.errors
        return doc


# --------------------------------------------------------------------------
# Files and CLI
# --------------------------------------------------------------------------

def serialize(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n"


def serialize_grid(grid: dict) -> str:
    return json.dumps(grid, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _fmt(v) -> str:
    return "--" if v is None else str(v)


def print_summary(doc: dict, extra: dict) -> None:
    print(f"generated {doc['generated']}  edition {doc['edition']['date']} "
          f"({datetime.fromisoformat(doc['edition']['date']).strftime('%A')})")
    slc = doc["slc"]
    if slc:
        print(f"slc: issued {slc['issued']}\n  {slc['summary']}")
        for d in slc["outlook"]:
            print(f"  {d['date']} {d['day']:<9} {_fmt(d['hi']):>3}/{_fmt(d['lo']):<3} {d['icon']:<13} {d['text']} [{d['source']}]")
    a = doc["almanac"]
    if a:
        p = a["precip"]
        print(f"almanac {a['date']} [{extra.get('sources', {}).get('almanac')}]"
              f"{', through ' + a['through'] if a.get('through') else ''}: high {a['high']} low {a['low']} normal {a['normal_high']}/{a['normal_low']} "
              f"record high {a['record_high']} record low {a['record_low']}\n  precip {p}")
    aq = doc["air_quality"]
    print("air_quality: " + ("null" if aq is None else f"{aq['date']} " + "; ".join(
        f"{x['name']} {x['category']} {x['aqi']} {x['pollutant']}" for x in aq["areas"])))
    print("rivers: " + "; ".join(f"{r['name']} {r['flow_cfs']} cfs {r['trend']}" for r in doc["rivers"] or []))
    res = doc["reservoirs"]
    if res:
        print(f"reservoirs {res['date_from']}..{res['date_to']}: " + "; ".join(f"{r['name']} {r['pct']}" for r in res["items"]))
    m = doc["utah_map"]
    if m:
        print(f"utah_map {m['date']}: {len(m['cities'])} cities")
        for c in m["cities"]:
            print(f"  {c['name']:<16} {_fmt(c['hi']):>3}/{_fmt(c['lo']):<3} {c['icon']}")
    y = doc["utah_yesterday"]
    if y:
        print(f"utah_yesterday {y['date']} [{extra.get('sources', {}).get('utah_yesterday')}]"
              f"{', through ' + y['through'] if y.get('through') else ''}: high {y['high']} low {y['low']} wettest {y['wettest']}")
        for c in y["cities"]:
            print(f"  {c['name']:<14} {_fmt(c['hi']):>3}/{_fmt(c['lo']):<3} pcp {_fmt(c['pcp'])}")
    ski = doc["ski"]
    if ski:
        print("ski: " + ", ".join(f"{d['label']} {d['date']}" for d in ski["days"]) + "  (inches)")
        for r in ski["resorts"]:
            print(f"  {r['name']:<16} {_fmt(r['elev_ft']):>6} ft  " + "  ".join(f"{_fmt(x):>5}" for x in r["days"])
                  + f"  total {_fmt(r['total'])}")
    for name in ("utah_extended", "nation", "world"):
        s = doc[name]
        if s:
            print(f"{name}: " + ", ".join(f"{d['label']} {d['date']}" for d in s["days"]))
            for c in s["cities"]:
                print(f"  {c['name']:<16} " + "  ".join(f"{_fmt(d['hi']):>3}/{_fmt(d['lo']):<3} {_fmt(d['w']):<3}" for d in c["days"]))
    print(f"errors ({len(doc['errors'])}):")
    for e in doc["errors"]:
        print(f"  {e}")
    print(f"requests {extra['requests']}, USGS api {extra['usgs']}, {extra['seconds']:.1f}s")


def run(args: argparse.Namespace, now: datetime) -> int:
    started = time.monotonic()
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        print("error: cannot read weather_config.json", file=sys.stderr)
        return 1
    prev = load_json(OUT_PATH, {})
    if not isinstance(prev, dict):
        prev = {}
    grid = load_json(GRID_PATH, {})
    grid_before = serialize_grid(grid)
    site = load_json(SITE_PATH, None)
    collector = Collector(cfg, prev, grid, now, Client(), os.environ.get("AIRNOW_API_KEY") or None,
                          site if isinstance(site, dict) else None)
    doc = collector.run()

    if collector.attempted and len(collector.failed) == len(collector.attempted):
        print("error: every section failed; nothing written", file=sys.stderr)
        for e in doc["errors"]:
            print(f"  {e}", file=sys.stderr)
        return 1
    print_summary(doc, {"requests": collector.client.requests, "usgs": collector.usgs_api,
                        "seconds": time.monotonic() - started, "sources": collector.sources})
    if args.dry_run:
        return 0
    changed = []
    if serialize_grid(grid) != grid_before and write_if_changed(GRID_PATH, serialize_grid(grid)):
        changed.append("weather_grid.json")
    if write_if_changed(OUT_PATH, serialize(doc)):
        changed.append("public/data/weather.json")
    print("changed: " + (", ".join(changed) if changed else "nothing"))
    return 0


def iso_arg(text: str) -> datetime:
    dt = parse_iso(text)
    if dt is None:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {text!r}")
    return dt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print a summary and write nothing")
    parser.add_argument("--now", type=iso_arg, help="pretend it is this moment (ISO 8601, e.g. 2026-11-19T19:05:00Z)")
    args = parser.parse_args(argv)
    return run(args, args.now or datetime.now(timezone.utc))


if __name__ == "__main__":
    sys.exit(main())
