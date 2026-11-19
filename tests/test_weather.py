import copy
import io
import json
import sys
import threading
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import weather as w  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "weather"
D = date.fromisoformat
DENVER = ZoneInfo("America/Denver")
NOW = datetime(2026, 11, 19, 16, 50, tzinfo=timezone.utc)  # 09:50 in Denver, the day the fixtures were saved


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def period(start, day, temp, short="Sunny", detailed=""):
    return {"start": datetime.fromisoformat(start), "date": datetime.fromisoformat(start).date(),
            "day": day, "temp": temp, "short": short, "detailed": detailed}


# ---- vocabulary ------------------------------------------------------------

@pytest.mark.parametrize("text,code", [
    ("Sunny", "s"), ("Mostly Sunny", "s"), ("Mostly Clear", "s"), ("Clear", "s"),
    ("Partly Sunny", "pc"), ("Partly Cloudy", "pc"), ("Mostly Cloudy", "pc"), ("Cloudy", "c"),
    ("Mostly Cloudy then Sunny", "pc"), ("Sunny then Mostly Cloudy", "s"), ("Increasing Clouds", "pc"),
    ("Chance Showers", "sh"), ("Slight Chance Rain Showers", "sh"), ("Light Rain Likely", "r"), ("Rain", "r"),
    ("Showers And Thunderstorms Likely", "t"), ("Chance Rain And Thunderstorms", "t"),
    ("Chance Snow Showers", "sn"), ("Rain And Snow", "sn"), ("Snow Showers And Thunderstorms", "t"),
    ("Slight Chance Flurries", "sf"), ("Light Snow", "sn"), ("Blizzard", "sn"),
    ("Freezing Rain", "i"), ("Rain And Sleet", "i"), ("Wintry Mix", "i"), ("Ice Pellets", "i"),
    ("Patchy Fog", "c"), ("Haze", "s"), ("Mostly Sunny then Chance Light Rain", "r"),
    ("", None), (None, None), ("Gibberish", None),
])
def test_code_from_nws(text, code):
    assert w.code_from_nws(text) == code


@pytest.mark.parametrize("symbol,code", [
    ("clearsky_day", "s"), ("fair_night", "s"), ("partlycloudy_day", "pc"), ("cloudy", "c"), ("fog", "c"),
    ("lightrain", "r"), ("rain", "r"), ("heavyrain", "r"), ("lightrainshowers_day", "sh"), ("rainshowers_night", "sh"),
    ("rainandthunder", "t"), ("lightrainshowersandthunder_day", "t"), ("heavysnowandthunder", "t"),
    ("sleet", "i"), ("lightssleetshowersandthunder_day", "t"), ("lightsleetshowers_day", "i"),
    ("snow", "sn"), ("heavysnow", "sn"), ("snowshowers_day", "sn"), ("lightsnowshowers_night", "sf"),
    ("", None), (None, None), ("mystery", None),
])
def test_code_from_met(symbol, code):
    assert w.code_from_met(symbol) == code


def test_icons_cover_every_code():
    assert {w.icon_for(c) for c in ("s", "pc", "c", "sh", "t", "r", "sf", "sn", "i")} == \
        {"sunny", "partly-sunny", "cloudy", "rain", "thunderstorms", "snow"}
    assert w.icon_for(None) is None


# ---- NWS ---------------------------------------------------------------------

def test_parse_nws_forecast_fixture():
    periods, updated = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    assert updated == "2026-11-19T06:31:27Z"
    assert [p["day"] for p in periods] == [True, False, True, False, True, False]
    assert periods[0]["date"] == D("2026-11-19") and periods[0]["temp"] == 47
    assert periods[0]["start"].utcoffset() == timedelta(hours=-7)


def test_nws_day_high_from_daytime_low_from_following_night():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    today = w.nws_day(periods, D("2026-11-19"))
    assert (today["hi"], today["lo"]) == (47, 33)  # tonight's low belongs to today
    friday = w.nws_day(periods, D("2026-11-20"))
    assert friday["hi"] == periods[2]["temp"] and friday["lo"] == periods[3]["temp"]


def test_nws_day_late_in_the_day_has_no_high_but_keeps_tonights_low():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    late = periods[1:]  # "Today" has dropped off
    today = w.nws_day(late, D("2026-11-19"))
    assert today["hi"] is None and today["lo"] == 33 and today["short"] == "Light Rain"


def test_nws_day_after_midnight_overnight_period_belongs_to_the_day_before():
    periods = [period("2026-11-20T02:00:00-07:00", False, 30, "Cloudy"),
               period("2026-11-20T06:00:00-07:00", True, 50, "Sunny"),
               period("2026-11-20T18:00:00-07:00", False, 35, "Clear")]
    assert w.nws_day(periods, D("2026-11-20")) == {"hi": 50, "lo": 35, "short": "Sunny"}
    assert w.nws_day(periods, D("2026-11-19"))["lo"] == 30


def test_parse_nws_forecast_converts_celsius_and_tolerates_gaps():
    payload = {"properties": {"updateTime": "2026-11-19T06:31:27+00:00", "periods": [
        {"startTime": "2026-11-19T06:00:00-07:00", "isDaytime": True, "temperature": 10, "temperatureUnit": "C"},
        {"startTime": "garbage", "isDaytime": False, "temperature": 5},
        {"startTime": "2026-11-19T18:00:00-07:00", "isDaytime": False, "temperature": None}]}}
    periods, _ = w.parse_nws_forecast(payload)
    assert [p["temp"] for p in periods] == [50, None]


def test_cell_from_nws():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    cell = w.cell_from_nws(periods, D("2026-11-19"))
    assert cell["hi"] == 47 and cell["lo"] == 33 and cell["w"] == "r" and cell["icon"] == "rain"
    assert w.cell_from_nws(periods, D("2026-12-25")) == {"hi": None, "lo": None, "w": None, "icon": None, "text": None}


def test_trim_detail_drops_wind_and_temperature_sentences():
    text = ("Rain likely. Cloudy. High near 47, with temperatures falling to around 45 in the afternoon. "
            "Southeast wind 3 to 9 mph. Chance of precipitation is 70%.")
    assert w.trim_detail(text) == "Rain likely. Cloudy."
    assert w.trim_detail("Mostly sunny, with a high near 52. West wind around 10 mph.") == "Mostly sunny."
    assert w.trim_detail("Snow before 11pm. New snow accumulation of around an inch possible. "
                         "Low around 20. Gusts as high as 25 mph.") == \
        "Snow before 11pm."
    assert w.trim_detail("") == ""


def test_build_summary_structure_and_length():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    s = w.build_summary(periods)
    assert s.startswith("Rain likely. Cloudy. Tonight: Rain before 2am")
    assert "Friday: Rain and snow." in s
    assert len(s) <= w.SUMMARY_MAX
    assert "mph" not in s and "High near" not in s


def test_build_summary_late_in_the_day_starts_with_tonight():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    s = w.build_summary(periods[1:])
    assert s.startswith("Rain before 2am") and "Friday:" in s and "Tonight:" not in s


def test_build_summary_is_cut_at_a_sentence_end():
    long = " ".join(f"Sentence number {i} about clouds." for i in range(30))
    p = [period("2026-11-19T06:00:00-07:00", True, 50, detailed=long)]
    s = w.build_summary(p)
    assert len(s) <= w.SUMMARY_MAX and s.endswith(".")
    assert w.build_summary([]) is None


def test_build_outlook_nws_days_and_met_fill_for_the_seventh():
    periods = []
    for i in range(1, 7):  # NWS covers tomorrow through the 6th day
        d = D("2026-11-19") + timedelta(days=i)
        periods.append(period(f"{d}T06:00:00-07:00", True, 40 + i, "Partly Sunny"))
        periods.append(period(f"{d}T18:00:00-07:00", False, 30 + i, "Clear"))
    met = {D("2026-11-26"): {"hi": 46, "lo": 37, "w": "r"}}
    outlook = w.build_outlook(periods, D("2026-11-19"), met)
    assert len(outlook) == 7 and outlook[0]["date"] == "2026-11-20" and outlook[0]["day"] == "Friday"
    assert outlook[0] == {"date": "2026-11-20", "day": "Friday", "hi": 41, "lo": 31, "text": "Partly Sunny",
                          "icon": "partly-sunny", "source": "nws"}
    assert outlook[6] == {"date": "2026-11-26", "day": "Thursday", "hi": 46, "lo": 37, "text": "Rain",
                          "icon": "rain", "source": "met"}
    assert w.outlook_needs_met(periods, D("2026-11-19"))
    # without MET the row stays, empty
    assert w.build_outlook(periods, D("2026-11-19"), {})[6]["hi"] is None


# ---- MET Norway ----------------------------------------------------------------

def test_parse_met_fixture():
    entries = w.parse_met(fixture("met_slc.json"))
    assert entries[0]["time"] == datetime(2026, 11, 19, 16, tzinfo=timezone.utc)
    assert entries[0]["temp_c"] == 2.8 and entries[0]["s1"] == "rain" and entries[0]["s12"] == "lightrain"
    assert entries[-1]["s1"] is None


def test_met_day_converts_to_fahrenheit_in_the_local_day():
    entries = w.parse_met(fixture("met_slc.json"))
    # Denver Nov 19 holds the instants from 16:00Z (09:00 local) through 06:00Z on the 20th
    day = [e for e in entries if e["time"].astimezone(DENVER).date() == D("2026-11-19")]
    temps = [e["temp_c"] for e in day]
    got = w.met_day(entries, D("2026-11-19"), DENVER)
    assert got["hi"] == w.c_to_f(max(temps)) and got["lo"] == w.c_to_f(min(temps))
    assert got["w"] in {"r", "sh", "c", "pc", "sn", "sf", "s", "t", "i"}


def test_met_day_symbol_nearest_local_noon_and_rounding():
    def entry(hour_utc, temp, s12=None, s6=None, s1=None):
        return {"time": datetime(2026, 7, 1, hour_utc, tzinfo=timezone.utc), "temp_c": temp, "s1": s1, "s6": s6, "s12": s12}
    # Denver is UTC-6 in July: 18:00Z is local noon
    entries = [entry(12, 10.0, s12="rain"), entry(18, 30.0, s12="clearsky_day"), entry(23, 20.2, s6="cloudy")]
    got = w.met_day(entries, D("2026-07-01"), DENVER)
    assert got == {"hi": 86, "lo": 50, "w": "s"}
    assert w.met_day(entries, D("2026-07-02"), DENVER) == {"hi": None, "lo": None, "w": None}
    # 6-hour symbols are used when no 12-hour one exists
    assert w.met_day([entry(18, 1.0, s6="snow")], D("2026-07-01"), DENVER)["w"] == "sn"


def test_merge_extremes_keeps_the_day_so_far():
    assert w.merge_extremes({"hi": 50, "lo": 44, "w": "c"}, {"hi": 55, "lo": 46, "w": "s"}) == {"hi": 55, "lo": 44, "w": "c"}
    assert w.merge_extremes({"hi": None, "lo": 44, "w": None}, {"hi": 55, "lo": None}) == {"hi": 55, "lo": 44, "w": None}
    assert w.merge_extremes({"hi": 1, "lo": 0, "w": "s"}, None) == {"hi": 1, "lo": 0, "w": "s"}


# ---- ACIS --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("47", (47.0, "")), ("0.64A", (0.64, "A")), ("73S", (73.0, "S")), ("T", ("T", "")), ("M", (None, "")),
    ("", (None, "")), (None, (None, "")), ("-5", (-5.0, "")), ("junk", (None, "")),
])
def test_parse_acis_value(raw, expected):
    assert w.parse_acis_value(raw) == expected


def test_acis_filters():
    assert w.acis_temp("73") == 73 and w.acis_temp("M") is None
    assert w.acis_temp("130") is None and w.acis_temp("-41") is None and w.acis_temp("-40") == -40
    assert w.acis_precip("T") == "T" and w.acis_precip("T", allow_trace=False) is None
    assert w.acis_precip("0.64") == 0.64 and w.acis_precip("12.5") is None and w.acis_precip("M") is None
    assert w.acis_amount("T") == 0.0 and w.acis_amount("2.03") == 2.03 and w.acis_amount("M") is None


def test_build_almanac_from_fixtures():
    row = fixture("acis_stn_kslc.json")["data"][0]
    smry = fixture("acis_records_kslc.json")["smry"]
    a = w.build_almanac("Salt Lake City International Airport", D("2026-11-18"), row, smry)
    assert a["date"] == "2026-11-18" and (a["high"], a["low"]) == (47, 32)
    assert (a["normal_high"], a["normal_low"]) == (49, 32)
    assert a["record_high"] == {"value": 69, "year": 2020}
    assert a["record_low"] == {"value": 6, "year": 1958}
    assert a["precip"] == {"day": 0.0, "month": 2.77, "month_normal": 0.79, "year": 13.68, "year_normal": 13.59}


def test_build_almanac_trace_missing_and_no_data():
    row = ["2026-11-18", "47", "M", "T", "49", "32", "2.77", "0.79", "13.68", "13.59"]
    a = w.build_almanac("X", D("2026-11-18"), row, [])
    assert a["precip"]["day"] == "T" and a["low"] is None and a["record_high"] is None
    with pytest.raises(ValueError):
        w.build_almanac("X", D("2026-11-18"), ["2026-11-18", "M", "M", "M"], [])


def test_parse_record_uses_leap_year_day_index():
    smry = [["M", "M"]] * 366
    smry = [list(r) for r in smry]
    smry[59] = ["77", "1996-02-29"]    # Feb 29
    smry[60] = ["60A", "1900-03-01"]   # Mar 1, with a flag
    assert w.parse_record(smry, D("2026-02-28")) is None
    assert w.parse_record(smry, D("2028-02-29")) == {"value": 77, "year": 1996}
    assert w.parse_record(smry, D("2026-03-01")) == {"value": 60, "year": 1900}
    assert w.parse_record([], D("2026-03-01")) is None


def test_title_case_station():
    assert w.title_case_station("OGDEN NE BENCH") == "Ogden NE Bench"
    assert w.title_case_station("BLANDING 0.3 WSW") == "Blanding 0.3 WSW"
    assert w.title_case_station("ST. GEORGE") == "St. George"
    assert w.title_case_station("SCOFIELD DAM") == "Scofield Dam"
    assert w.title_case_station("FREMONT INDIAN S.P.") == "Fremont Indian S.P."
    assert w.title_case_station("ARCHES NP HQS") == "Arches NP HQS"


def test_statewide_extremes_from_fixture():
    rows = fixture("acis_multi_ut.json")["data"]
    got = w.statewide_extremes(rows)
    assert got["high"] == {"value": 64, "station": "Arches NP HQS"}
    assert got["low"] == {"value": 8, "station": "Silver Lake Brighton"}
    assert got["wettest"] == {"value": 1.61, "station": "Fruit Heights 1.3 N"}


def station(name, data, elev=5000):
    return {"meta": {"name": name, "sids": [], "elev": elev}, "data": data}


def test_statewide_extremes_drops_broken_values():
    rows = [station("GOOD", ["60", "20", "0.50"]),
            station("HOT", ["130", "40", "0.1"]),             # high > 125
            station("COLD", ["50", "-45", "0.2"]),            # low < -40
            station("SWAPPED", ["30", "70", "0.1"]),          # low > high: both dropped
            station("FLOOD", ["55", "30", "10.5"]),           # precip > 10
            station("TRACE", ["55", "30", "T"]),
            station("ACCUM", ["55", "30", "3.00A"]),          # multi-day total
            station("MISSING", ["M", "M", "M"]),
            station("Area Thing", ["99", "-30", "9"], elev=None)]
    del rows[-1]["meta"]["elev"]
    got = w.statewide_extremes(rows)
    assert got["high"] == {"value": 60, "station": "Good"}
    assert got["low"] == {"value": 20, "station": "Good"}
    assert got["wettest"] == {"value": 0.5, "station": "Good"}
    assert w.statewide_extremes([station("EMPTY", ["M", "M", "M"])]) == {"high": None, "low": None, "wettest": None}


def test_build_utah_yesterday_pins_stations_by_id():
    rows = fixture("acis_multi_ut.json")["data"]
    cities = [{"name": "Alta", "sid": "USC00420072", "station": "Alta"},
              {"name": "Bryce Canyon", "sid": "KBCE", "station": "Bryce Canyon Airport"},
              {"name": "Logan", "sid": "KLGU", "station": "Logan-Cache Airport"},
              {"name": "Nowhere", "sid": "KXXX", "station": "Nowhere"}]
    result, problems = w.build_utah_yesterday(D("2026-11-18"), rows, cities)
    assert result["date"] == "2026-11-18"
    assert result["cities"][0] == {"name": "Alta", "hi": 29, "lo": 11, "pcp": 1.05}
    assert result["cities"][1] == {"name": "Bryce Canyon", "hi": 37, "lo": 15, "pcp": 0.0}
    assert result["cities"][2]["pcp"] == 0.01
    assert result["cities"][3] == {"name": "Nowhere", "hi": None, "lo": None, "pcp": None}
    assert problems == ["Nowhere: station KXXX not in the ACIS reply"]


def test_build_utah_yesterday_trace_and_missing():
    rows = [{"meta": {"name": "A", "sids": ["USC1 6"], "elev": 1}, "data": ["50", "30", "T"]},
            {"meta": {"name": "B", "sids": ["USC2 6"], "elev": 1}, "data": ["M", "M", "M"]}]
    cities = [{"name": "A", "sid": "usc1", "station": "A"}, {"name": "B", "sid": "USC2", "station": "B"}]
    result, problems = w.build_utah_yesterday(D("2026-11-18"), rows, cities)
    assert result["cities"][0]["pcp"] == "T" and result["cities"][1]["hi"] is None
    assert problems == ["B: no report for 2026-11-18"]


# ---- USGS ---------------------------------------------------------------------------------

def test_parse_usgs_ogc_fixture():
    series = w.parse_usgs_ogc(fixture("usgs_ogc.json"))
    assert set(series) == {"10126000", "09315000"}
    flow = series["10126000"]["00060"]
    assert flow == sorted(flow) and flow[0][0].tzinfo is not None
    assert all(isinstance(v, float) for _, v in flow)


def test_parse_usgs_legacy_fixture_matches_the_same_shape():
    series = w.parse_usgs_legacy(fixture("usgs_legacy.json"))
    assert set(series) == {"10126000"} and set(series["10126000"]) == {"00060", "00065"}
    t, v = series["10126000"]["00060"][-1]
    assert t == datetime(2026, 11, 19, 15, 30, tzinfo=timezone.utc) and v == 618.0


def test_parse_usgs_skips_no_data_values():
    payload = {"value": {"timeSeries": [{"sourceInfo": {"siteCode": [{"value": "1"}]},
                                         "variable": {"variableCode": [{"value": "00060"}], "noDataValue": -999999.0},
                                         "values": [{"value": [{"value": "-999999", "dateTime": "2026-11-19T00:00:00.000-07:00"},
                                                               {"value": "Ice", "dateTime": "2026-11-19T00:15:00.000-07:00"},
                                                               {"value": "5.5", "dateTime": "2026-11-19T00:30:00.000-07:00"}]}]}]}}
    assert w.parse_usgs_legacy(payload) == {"1": {"00060": [(datetime(2026, 11, 19, 7, 30, tzinfo=timezone.utc), 5.5)]}}
    assert w.parse_usgs_ogc({"features": [{"properties": {"monitoring_location_id": "USGS-1", "parameter_code": "00060",
                                                          "time": "2026-11-19T00:00:00+00:00", "value": None}}]}) == {}


def gage(*values, step_hours=6):
    start = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
    return [(start + timedelta(hours=step_hours * i), v) for i, v in enumerate(values)]


def test_river_trend():
    assert w.river_trend(gage(4.00, 4.1, 4.2, 4.3, 4.4)) == "up"        # latest vs 24 h before: +0.4
    assert w.river_trend(gage(4.40, 4.3, 4.2, 4.1, 4.0)) == "down"
    assert w.river_trend(gage(4.00, 4.5, 3.9, 4.8, 4.01)) == "steady"   # within 0.02 of 24 h earlier
    assert w.river_trend(gage(4.00, 4.5, 3.9, 4.8, 4.03)) == "up"
    assert w.river_trend(gage(4.0, 4.1)) is None                          # nothing near 24 h earlier
    assert w.river_trend([]) is None


def test_build_river_flow_rounding_and_missing_gage():
    series = {"00060": [(datetime(2026, 11, 19, 15, 30, tzinfo=timezone.utc), 618.4)]}
    assert w.build_river("Bear", "1", series) == {"name": "Bear", "site": "1", "flow_cfs": 618,
                                                  "trend": None, "time": "2026-11-19T15:30:00Z"}
    small = {"00060": [(datetime(2026, 11, 19, 15, 30, tzinfo=timezone.utc), 88.46)]}
    assert w.build_river("Logan", "2", small)["flow_cfs"] == 88.5
    assert w.build_river("X", "3", {})["flow_cfs"] is None


# ---- AirNow -------------------------------------------------------------------------------------

def test_parse_airnow_area_worst_pollutant_for_today():
    rows = fixture("airnow_forecast.json")
    got = w.parse_airnow_area(rows, D("2026-11-19"))
    assert got == {"date": "2026-11-19", "category": "Moderate", "pollutant": "PM2.5", "aqi": 58}


def test_parse_airnow_area_falls_back_to_first_date_and_handles_missing_aqi():
    rows = [r for r in fixture("airnow_forecast.json") if r["DateForecast"].strip() == "2026-11-20"]
    got = w.parse_airnow_area(rows, D("2026-11-19"))
    assert got == {"date": "2026-11-20", "category": "Unhealthy for Sensitive Groups", "pollutant": "PM2.5", "aqi": None}
    assert w.parse_airnow_area([], D("2026-11-19")) is None


def test_build_air_quality_keeps_area_order_and_skips_empty_areas():
    rows = fixture("airnow_forecast.json")
    areas = [{"name": "Salt Lake/Davis counties", "rows": rows}, {"name": "Utah County", "rows": []},
             {"name": "Weber County", "rows": rows[:1]}]
    got = w.build_air_quality(areas, D("2026-11-19"))
    assert got["date"] == "2026-11-19"
    assert [a["name"] for a in got["areas"]] == ["Salt Lake/Davis counties", "Weber County"]
    assert got["areas"][1] == {"name": "Weber County", "category": "Good", "aqi": 42, "pollutant": "O3"}
    assert w.build_air_quality([{"name": "X", "rows": []}], D("2026-11-19")) is None


# ---- ski resort snowfall -------------------------------------------------------------------------

def utc(text):
    return datetime.fromisoformat(text)


def snow_block(start, mm, hours=6):
    t = utc(start)
    return (t, t + timedelta(hours=hours), mm)


def test_parse_valid_time_reads_start_and_duration():
    assert w.parse_valid_time("2026-11-19T12:00:00+00:00/PT6H") == (utc("2026-11-19T12:00:00+00:00"), timedelta(hours=6))
    assert w.parse_valid_time("2026-11-19T12:00:00+00:00/P1DT6H") == (utc("2026-11-19T12:00:00+00:00"), timedelta(hours=30))
    assert w.parse_valid_time("2026-11-19T06:00:00-07:00/PT90M")[1] == timedelta(minutes=90)
    assert w.parse_valid_time("2026-11-19T12:00:00+00:00/P2D")[1] == timedelta(days=2)
    for bad in ("", None, "2026-11-19T12:00:00+00:00", "2026-11-19T12:00:00+00:00/PT0H", "soon/PT6H",
                "2026-11-19T12:00:00+00:00/6H"):
        assert w.parse_valid_time(bad) is None


def test_parse_snowfall_fixture():
    blocks, metres = w.parse_snowfall(fixture("nws_gridpoint_alta.json"))
    assert metres == 2987.04 and w.elevation_ft(metres) == 9800
    assert len(blocks) == 30
    assert blocks[0] == (utc("2026-11-19T12:00:00+00:00"), utc("2026-11-19T18:00:00+00:00"), 17.78)
    assert blocks[-1][1] == utc("2026-11-27T00:00:00+00:00")


def test_parse_snowfall_tolerates_gaps_and_rejects_nonsense():
    payload = {"properties": {"snowfallAmount": {"uom": "wmoUnit:mm", "values": [
        {"validTime": "2026-11-19T12:00:00+00:00/PT6H", "value": None},
        {"validTime": "garbage", "value": 5},
        {"validTime": "2026-11-19T18:00:00+00:00/PT6H", "value": -3},
        {"validTime": "2026-11-20T00:00:00+00:00/PT6H", "value": 0}]}}}
    blocks, metres = w.parse_snowfall(payload)
    assert [b[2] for b in blocks] == [None, None, 0] and metres is None   # no elevation: unknown, not an error
    payload["properties"]["snowfallAmount"]["values"] = []
    with pytest.raises(ValueError):
        w.parse_snowfall(payload)
    payload["properties"]["snowfallAmount"] = {"uom": "wmoUnit:cm", "values": [{"validTime": "2026-11-19T12:00:00+00:00/PT6H", "value": 1}]}
    with pytest.raises(ValueError):
        w.parse_snowfall(payload)
    with pytest.raises(KeyError):
        w.parse_snowfall({"properties": {}})


def test_elevation_ft_rounds_to_the_nearest_hundred():
    assert [w.elevation_ft(m) for m in (2987.04, 2669, 1936, 3109, None)] == [9800, 8800, 6400, 10200, None]


def test_snow_is_split_by_the_hours_in_each_local_day():
    # 11 p.m. to 5 a.m. Mountain time (06:00Z to 12:00Z); 25.4 mm an hour is an inch an hour
    blocks = [snow_block("2026-11-20T06:00:00+00:00", 152.4)]
    now = utc("2026-11-19T12:00:00+00:00")
    assert w.snow_inches(blocks, D("2026-11-19"), now) == pytest.approx(1.0)
    assert w.snow_inches(blocks, D("2026-11-20"), now) == pytest.approx(5.0)
    assert w.snow_inches(blocks, D("2026-11-21"), now) is None


def test_snow_day_boundaries_follow_daylight_saving_time():
    # Mountain time is UTC-6 in summer, so local midnight is 06:00Z; the block 00:00Z-12:00Z is 6 h on each side
    blocks = [snow_block("2026-07-02T00:00:00+00:00", 254, hours=12)]
    now = utc("2026-07-01T12:00:00+00:00")
    assert w.snow_inches(blocks, D("2026-07-01"), now) == pytest.approx(5.0)
    assert w.snow_inches(blocks, D("2026-07-02"), now) == pytest.approx(5.0)


def test_snow_now_in_the_middle_of_a_block_counts_only_the_rest():
    blocks = [snow_block("2026-11-19T12:00:00+00:00", 25.4), snow_block("2026-11-19T18:00:00+00:00", 152.4)]
    now = utc("2026-11-19T21:00:00+00:00")   # half way through the second block, the first is over
    assert w.snow_inches(blocks, D("2026-11-19"), now) == pytest.approx(3.0)
    assert w.snow_inches(blocks, D("2026-11-19"), utc("2026-11-19T15:00:00+00:00")) == pytest.approx(0.5 + 6.0)   # three hours of the first block are left
    assert w.snow_inches(blocks, D("2026-11-19"), utc("2026-11-20T00:00:00+00:00")) is None   # the feed has nothing left


def test_ski_days_round_each_day_and_total_the_unrounded_days():
    # 3.81 mm is 0.15 in: each day rounds up to 0.2 but the total is 0.45, which rounds to 0.5 (not 0.6)
    blocks = [snow_block(f"2026-11-{d}T12:00:00+00:00", 3.81) for d in (19, 20, 21)]
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    assert w.ski_days(blocks, dates, utc("2026-11-19T12:00:00+00:00")) == ([0.2, 0.2, 0.2], 0.5)
    whole = [snow_block(f"2026-11-{d}T12:00:00+00:00", mm) for d, mm in ((19, 12.7), (20, 0), (21, 254))]
    assert w.ski_days(whole, dates, utc("2026-11-19T12:00:00+00:00")) == ([0.5, 0.0, 10.0], 10.5)


def test_ski_days_null_values_and_missing_coverage():
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    now = utc("2026-11-19T12:00:00+00:00")
    blocks = [snow_block("2026-11-19T12:00:00+00:00", None), snow_block("2026-11-19T18:00:00+00:00", 25.4),
              snow_block("2026-11-20T12:00:00+00:00", None)]
    # a null block adds nothing; a day with only null blocks, or none, is unknown rather than zero
    assert w.ski_days(blocks, dates, now) == ([1.0, None, None], 1.0)
    assert w.ski_days([snow_block("2026-11-19T12:00:00+00:00", None)], dates, now) == ([None, None, None], None)
    assert w.ski_days([], dates, now) == ([None, None, None], None)


def test_ski_days_from_the_fixture_at_the_time_it_was_saved():
    blocks, _ = w.parse_snowfall(fixture("nws_gridpoint_alta.json"))
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    # 09:50 in Denver: seventy minutes of the 05:00-11:00 block are left today
    assert w.ski_days(blocks, dates, NOW) == ([7.3, 13.0, 0.7], 21.0)
    assert w.ski_days(blocks, dates, utc("2026-11-19T12:00:00+00:00"))[0][0] == 7.9   # the whole 05:00 block counts


# ---- labels, carry-over, serialization --------------------------------------------------------

def test_day_columns_ap_style():
    assert w.day_columns(D("2026-11-19"), 2, with_today=True) == [
        {"date": "2026-11-19", "label": "Today"}, {"date": "2026-11-20", "label": "Fri."}]
    assert w.day_columns(D("2026-11-19"), 2, with_today=False) == [
        {"date": "2026-11-20", "label": "Fri."}, {"date": "2026-11-21", "label": "Sat."}]
    assert [w.ap_label(D("2026-11-16") + timedelta(days=i)) for i in range(7)] == \
        ["Mon.", "Tues.", "Wed.", "Thurs.", "Fri.", "Sat.", "Sun."]


def test_carried_requires_a_fresh_stamp():
    prev = {"rivers": [1], "updated": {"rivers": "2026-11-19T00:00:00Z"}}
    assert w.carried(prev, "rivers", NOW) == ([1], "2026-11-19T00:00:00Z")
    assert w.carried(prev, "rivers", NOW + timedelta(hours=8)) == (None, None)   # 32 hours old
    assert w.carried(prev, "nation", NOW) == (None, None)
    assert w.carried({"rivers": None, "updated": {"rivers": "2026-11-19T00:00:00Z"}}, "rivers", NOW) == (None, None)
    assert w.carried({}, "rivers", NOW) == (None, None)


def test_serialize_is_compact_and_stable():
    text = w.serialize({"b": 1, "a": [1, None], "é": "x"})
    assert text == '{"b":1,"a":[1,null],"é":"x"}\n'


# ---- the network layer ---------------------------------------------------------------------------

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(b""))


def scripted(*steps):
    """A urlopen stand-in: each step is an exception to raise or a JSON-able value to return."""
    calls = []

    def urlopen(req, timeout=None):
        calls.append((req, timeout))
        step = steps[min(len(calls), len(steps)) - 1]
        if isinstance(step, Exception):
            raise step
        return FakeResponse(json.dumps(step).encode())
    return urlopen, calls


def test_client_retries_server_errors_with_backoff_and_sends_user_agent():
    urlopen, calls = scripted(http_error(503), http_error(500), {"ok": True})
    sleeps = []
    client = w.Client(urlopen=urlopen, sleep=sleeps.append)
    assert client.get_json("http://x") == {"ok": True}
    assert sleeps == [2, 4] and client.requests == 3
    req, timeout = calls[0]
    assert req.get_header("User-agent") == "utah-reservoirs-weather (+https://github.com/jzselby/utah-reservoirs)"
    assert timeout == 30


def test_client_gives_up_after_three_retries():
    urlopen, calls = scripted(http_error(503))
    client = w.Client(urlopen=urlopen, sleep=lambda s: None)
    with pytest.raises(w.FetchError, match="HTTP 503") as info:
        client.get_json("http://x")
    assert len(calls) == 4 and info.value.status == 503


def test_client_does_not_retry_client_errors_and_retries_network_errors():
    urlopen, calls = scripted(http_error(404))
    with pytest.raises(w.FetchError) as info:
        w.Client(urlopen=urlopen, sleep=lambda s: None).get_json("http://x")
    assert len(calls) == 1 and info.value.status == 404
    urlopen, calls = scripted(TimeoutError("timed out"), {"ok": 1})
    assert w.Client(urlopen=urlopen, sleep=lambda s: None).get_json("http://x") == {"ok": 1}


def test_client_posts_json_and_respects_the_time_budget():
    urlopen, calls = scripted({"ok": 1})
    client = w.Client(urlopen=urlopen, sleep=lambda s: None)
    client.get_json("http://x", body={"sid": "KSLC"})
    req = calls[0][0]
    assert req.data == b'{"sid": "KSLC"}' and req.get_header("Content-type") == "application/json"
    out_of_time = w.Client(urlopen=urlopen, sleep=lambda s: None, budget=-1)
    with pytest.raises(w.FetchError, match="budget"):
        out_of_time.get_json("http://x")


# ---- a whole run against canned replies -----------------------------------------------------------

CFG = {
    "slc": {"name": "Salt Lake City", "lat": 40.7608, "lon": -111.8910},
    "almanac": {"sid": "KSLC", "station": "Salt Lake City International Airport"},
    "air_quality": [{"name": "Salt Lake/Davis counties", "zip": "84101"}],
    "rivers": [{"name": "Bear (near Corinne)", "site": "10126000"}],
    "utah_map": [{"name": "Salt Lake City", "lat": 40.7608, "lon": -111.8910},
                 {"name": "Logan", "lat": 41.737, "lon": -111.8338}],
    "utah_extended": ["Logan"],
    "utah_yesterday": [{"name": "Alta", "sid": "USC00420072", "station": "Alta"}],
    "nation": [{"name": "Denver", "lat": 39.7392, "lon": -104.9903, "tz": "America/Denver"},
               {"name": "Honolulu", "lat": 21.3069, "lon": -157.8583, "tz": "Pacific/Honolulu"}],
    "world": [{"name": "London", "lat": 51.5074, "lon": -0.1278, "tz": "Europe/London"}],
    "ski": [{"name": "Alta", "lat": 40.5884, "lon": -111.6386, "base_ft": 8530, "summit_ft": 10550},
            {"name": "Brian Head", "lat": 37.702, "lon": -112.85, "base_ft": 9600, "summit_ft": 10970}],
}
GRID = {w.grid_key(p["lat"], p["lon"]): {"office": "SLC", "gridX": 1, "gridY": 1, "name": p["name"]}
        for p in [CFG["slc"], *CFG["utah_map"], *CFG["nation"], *CFG["ski"]]}


class FakeClient:
    """Answers each endpoint from the fixtures; `down` lists URL fragments that fail with HTTP 503."""

    def __init__(self, down=()):
        self.down, self.requests, self.seen = list(down), 0, []

    def get_json(self, url, body=None, timeout=30, retries=3):
        self.requests += 1
        self.seen.append(url)
        if any(fragment in url for fragment in self.down):
            raise w.FetchError("HTTP 503", 503)
        if url.startswith("https://api.weather.gov/gridpoints") and not url.endswith("/forecast"):
            return fixture("nws_gridpoint_alta.json")
        if url.startswith("https://api.weather.gov/gridpoints"):
            return fixture("nws_forecast_slc.json")
        if "api.met.no" in url:
            return fixture("met_slc.json")
        if "waterdata.usgs.gov" in url:
            return fixture("usgs_ogc.json")
        if "waterservices.usgs.gov" in url:
            return fixture("usgs_legacy.json")
        if "airnowapi" in url:
            return fixture("airnow_forecast.json")
        if url.endswith("MultiStnData"):
            return fixture("acis_multi_ut.json")
        if url.endswith("StnData"):
            return fixture("acis_stn_kslc.json") if body["sdate"] != "por" else fixture("acis_records_kslc.json")
        raise AssertionError(url)


def collect(prev=None, grid=None, client=None, key=None, now=NOW):
    c = w.Collector(CFG, prev or {}, copy.deepcopy(grid if grid is not None else GRID), now, client or FakeClient(), key)
    return c, c.run()


def test_full_run_produces_the_contract_shape():
    c, doc = collect()
    assert list(doc) == ["generated", "today", "slc", "almanac", "air_quality", "rivers", "utah_map",
                         "utah_yesterday", "utah_extended", "ski", "nation", "world", "updated", "errors"]
    assert doc["generated"] == "2026-11-19T16:50:00Z" and doc["today"] == "2026-11-19"
    assert doc["air_quality"] is None and doc["updated"]["air_quality"] is None  # no key: not an error
    assert c.failed == [] and doc["errors"] == []
    assert doc["slc"]["issued"] == "2026-11-19T06:31:27Z" and len(doc["slc"]["outlook"]) == 7
    assert doc["almanac"]["record_high"] == {"value": 69, "year": 2020}
    assert doc["rivers"][0]["site"] == "10126000"
    assert doc["utah_map"]["date"] == "2026-11-19" and doc["utah_map"]["cities"][0]["hi"] == 47
    assert doc["utah_yesterday"]["cities"][0]["hi"] == 29
    assert doc["utah_extended"]["days"] == [{"date": "2026-11-20", "label": "Fri."}, {"date": "2026-11-21", "label": "Sat."}]
    assert doc["nation"]["cities"][0]["days"][0]["hi"] == 47 and len(doc["world"]["cities"][0]["days"]) == 2
    assert doc["ski"] == {"days": [{"date": "2026-11-19", "label": "Today"}, {"date": "2026-11-20", "label": "Fri."},
                                   {"date": "2026-11-21", "label": "Sat."}],
                          "resorts": [{"name": "Alta", "elev_ft": 9800, "days": [7.3, 13.0, 0.7], "total": 21.0},
                                      {"name": "Brian Head", "elev_ft": 9800, "days": [7.3, 13.0, 0.7], "total": 21.0}]}
    assert all(doc["updated"][s] == "2026-11-19T16:50:00Z" for s in w.SECTIONS if s != "air_quality")
    json.loads(w.serialize(doc))


def test_met_is_asked_once_per_city_with_four_decimals():
    client = FakeClient()
    collect(client=client)
    met = [u for u in client.seen if "api.met.no" in u]
    assert len(met) == 2  # London, plus Salt Lake City for the seventh outlook day
    assert any("lat=51.5074&lon=-0.1278" in u for u in met) and any("lat=40.7608&lon=-111.8910" in u for u in met)


def test_air_quality_runs_only_with_a_key_and_hides_it_from_errors():
    client = FakeClient()
    c, doc = collect(client=client, key="SECRET")
    assert doc["air_quality"]["areas"] == [{"name": "Salt Lake/Davis counties", "category": "Moderate",
                                            "aqi": 58, "pollutant": "PM2.5"}]
    assert any("API_KEY=SECRET" in u for u in client.seen)
    c, doc = collect(client=FakeClient(down=["airnowapi"]), key="SECRET")
    assert doc["air_quality"] is None and "SECRET" not in json.dumps(doc["errors"])
    assert any(e.startswith("air_quality") for e in doc["errors"])


def test_one_city_failing_carries_the_previous_value():
    _, first = collect()
    c = w.Collector(CFG, first, copy.deepcopy(GRID), NOW + timedelta(hours=1), FakeClient(), None)
    c.fetch_all_nws()
    c.nws[w.grid_key(39.7392, -104.9903)] = w.FetchError("HTTP 503", 503)   # Denver fails, Honolulu works
    c.section("nation", c.build_nation)
    assert c.out["nation"]["cities"][0]["days"] == first["nation"]["cities"][0]["days"]
    assert "nation/Denver: HTTP 503" in c.errors and c.failed == []     # a city is not a failed section
    assert c.updated["nation"] == "2026-11-19T17:50:00Z"


def test_city_without_history_is_null_not_missing():
    c = w.Collector(CFG, {}, copy.deepcopy(GRID), NOW, FakeClient(), None)
    c.fetch_all_nws()
    c.nws[w.grid_key(21.3069, -157.8583)] = w.FetchError("HTTP 503", 503)
    c.section("nation", c.build_nation)
    honolulu = c.out["nation"]["cities"][1]
    assert honolulu == {"name": "Honolulu", "days": [{"hi": None, "lo": None, "w": None}] * 2}
    assert c.errors == ["nation/Honolulu: HTTP 503"]


def test_failed_section_carries_fresh_data_and_nulls_stale_data():
    _, first = collect()
    c, doc = collect(prev=first, client=FakeClient(down=["data.rcc-acis.org"]), now=NOW + timedelta(hours=1))
    assert "almanac" in c.failed and "utah_yesterday" in c.failed
    assert doc["almanac"] == first["almanac"] and doc["updated"]["almanac"] == first["updated"]["almanac"]
    assert "almanac: HTTP 503" in doc["errors"]
    assert doc["slc"]["issued"] and doc["updated"]["slc"] == "2026-11-19T17:50:00Z"
    c, doc = collect(prev=first, client=FakeClient(down=["data.rcc-acis.org"]), now=NOW + timedelta(hours=30))
    assert doc["almanac"] is None and doc["updated"]["almanac"] is None


def test_todays_high_is_reused_when_the_daytime_period_is_gone():
    _, first = collect()
    late = NOW + timedelta(hours=9)  # 18:50 in Denver
    shifted = fixture("nws_forecast_slc.json")
    shifted["properties"]["periods"] = shifted["properties"]["periods"][1:]
    client = FakeClient()
    original = client.get_json
    client.get_json = lambda url, body=None, timeout=30, retries=3: (
        shifted if url.startswith("https://api.weather.gov/gridpoints") else original(url, body, timeout, retries))
    _, doc = collect(prev=first, client=client, now=late)
    assert doc["utah_map"]["cities"][0]["hi"] == 47 and doc["utah_map"]["cities"][0]["lo"] == 33
    assert doc["nation"]["cities"][0]["days"][0]["hi"] == 47
    _, bare = collect(prev={}, client=client, now=late)
    assert bare["utah_map"]["cities"][0]["hi"] is None and bare["utah_map"]["cities"][0]["lo"] == 33


def test_world_today_folds_in_the_previous_run_on_the_same_local_day():
    _, first = collect()
    earlier = copy.deepcopy(first)
    earlier["world"]["cities"][0]["days"][0] = {"hi": 99, "lo": 1, "w": "s"}
    _, doc = collect(prev=earlier, now=NOW + timedelta(hours=1))
    london = doc["world"]["cities"][0]["days"]
    assert london[0]["hi"] == 99 and london[0]["lo"] == 1
    assert london[1] == first["world"]["cities"][0]["days"][1]   # tomorrow is never merged


def test_every_section_failing_is_detected():
    client = FakeClient(down=["api.weather.gov", "api.met.no", "rcc-acis", "usgs.gov", "airnowapi"])
    c, doc = collect(client=client, key="K")
    assert sorted(c.failed) == sorted(c.attempted) and len(c.attempted) == 10
    assert all(doc[s] is None for s in w.SECTIONS)
    assert len(doc["errors"]) >= 9


def test_usgs_falls_back_to_the_legacy_service():
    client = FakeClient(down=["api.waterdata.usgs.gov"])
    c, doc = collect(client=client)
    assert c.usgs_api == "legacy" and doc["rivers"][0]["flow_cfs"] == 618 and c.failed == []


def test_rivers_missing_a_site_keep_a_null_row():
    cfg = copy.deepcopy(CFG)
    cfg["rivers"].append({"name": "Ghost", "site": "99999999"})
    c = w.Collector(cfg, {}, copy.deepcopy(GRID), NOW, FakeClient(), None)
    c.section("rivers", c.build_rivers)
    assert c.out["rivers"][1] == {"name": "Ghost", "site": "99999999", "flow_cfs": None, "trend": None, "time": None}
    assert c.errors == ["rivers/Ghost: no discharge reading"]


def test_grid_cell_is_looked_up_once_and_cached():
    client = FakeClient()
    calls = []
    original = client.get_json

    def get_json(url, body=None, timeout=30, retries=3):
        if "/points/" in url:
            calls.append(url)
            return fixture("nws_points_slc.json")
        return original(url, body, timeout, retries)
    client.get_json = get_json
    grid = {}
    lock = threading.Lock()
    place = CFG["slc"]
    w.fetch_nws(client, grid, lock, place)
    w.fetch_nws(client, grid, lock, place)
    assert calls == ["https://api.weather.gov/points/40.7608,-111.8910"]
    assert grid["40.7608,-111.8910"] == {"office": "SLC", "gridX": 100, "gridY": 175, "near": "Salt Lake City, UT",
                                          "name": "Salt Lake City"}


def test_airnow_accepts_renamed_flat_fields():
    rows = [
        {"dateValid": "2026-11-19", "reportingArea": "Salt Lake City", "parameterName": "PM2.5", "aqi": 58, "aqiCategoryName": "Moderate"},
        {"dateValid": "2026-11-19", "reportingArea": "Salt Lake City", "parameterName": "OZONE", "aqi": -1, "categoryNumber": 1},
        {"dateValid": "2026-11-18", "reportingArea": "Salt Lake City", "parameterName": "PM2.5", "aqi": 160},
    ]
    got = w.parse_airnow_area(rows, D("2026-11-19"))
    assert got == {"date": "2026-11-19", "category": "Moderate", "pollutant": "PM2.5", "aqi": 58}
    # no forecast for today: the next upcoming date wins over a past one, and the category comes from the AQI
    late = w.parse_airnow_area([rows[2], {"dateValid": "2026-11-21", "parameterName": "PM2.5", "aqi": 120}], D("2026-11-20"))
    assert late == {"date": "2026-11-21", "category": "Unhealthy for Sensitive Groups", "pollutant": "PM2.5", "aqi": 120}


def ski_failing(prev, now, failing=("Brian Head",)):
    c = w.Collector(CFG, prev, copy.deepcopy(GRID), now, FakeClient(), None)
    c.fetch_all_ski()
    for name in failing:
        c.ski[name] = w.FetchError("HTTP 503", 503)
    c.section("ski", c.build_ski)
    return c


def test_ski_one_resort_failing_is_null_without_history():
    c = ski_failing({}, NOW)
    alta, head = c.out["ski"]["resorts"]
    assert alta["total"] == 21.0
    assert head == {"name": "Brian Head", "elev_ft": None, "days": [None, None, None], "total": None}
    assert c.errors == ["ski/Brian Head: HTTP 503"] and c.failed == []   # a resort is not a failed section
    assert c.updated["ski"] == "2026-11-19T16:50:00Z"


def test_ski_one_resort_failing_carries_the_previous_row_for_the_same_days():
    _, first = collect()
    first["ski"]["resorts"][1] = {"name": "Brian Head", "elev_ft": 10200, "days": [6.3, 2.5, 0.0], "total": 8.8}
    c = ski_failing(first, NOW + timedelta(hours=1))
    assert c.out["ski"]["resorts"][1] == first["ski"]["resorts"][1]
    assert c.errors == ["ski/Brian Head: HTTP 503"]
    # the next morning the columns are other dates, so yesterday's numbers must not be shown under them
    c = ski_failing(first, NOW + timedelta(hours=20))
    assert c.out["ski"]["resorts"][1]["days"] == [None, None, None]
    # and a carried row older than a day is dropped like any other
    c = ski_failing(first, NOW + timedelta(hours=30))
    assert c.out["ski"]["resorts"][1]["total"] is None


def test_ski_every_resort_failing_fails_the_section_and_carries_it():
    _, first = collect()
    c, doc = collect(prev=first, client=FakeClient(down=["gridpoints/SLC/1,1"]), now=NOW + timedelta(hours=1))
    assert "ski" in c.failed and doc["ski"] == first["ski"] and doc["updated"]["ski"] == first["updated"]["ski"]
    assert "ski: every resort failed" in doc["errors"] and "ski/Alta: HTTP 503" in doc["errors"]


def test_ski_fetch_uses_the_cached_cell_and_a_long_timeout():
    seen = []

    class Client(FakeClient):
        def get_json(self, url, body=None, timeout=30, retries=3):
            seen.append((url, timeout))
            return super().get_json(url, body, timeout, retries)
    grid = {"40.5884,-111.6386": {"office": "SLC", "gridX": 108, "gridY": 167, "name": "Alta"}}
    blocks, metres = w.fetch_ski(Client(), grid, threading.Lock(), CFG["ski"][0])
    assert seen == [("https://api.weather.gov/gridpoints/SLC/108,167", 60)]
    assert metres == 2987.04 and len(blocks) == 30


def test_ski_fetch_looks_the_cell_up_again_once_when_it_is_gone():
    class Client(FakeClient):
        def get_json(self, url, body=None, timeout=30, retries=3):
            if "/points/" in url:
                self.seen.append(url)
                return fixture("nws_points_slc.json")
            if url.endswith("/100,175") and not self.seen:
                self.seen.append("gone")
                raise w.FetchError("HTTP 404", 404)
            return super().get_json(url, body, timeout, retries)
    client = Client()
    grid = {"40.5884,-111.6386": {"office": "SLC", "gridX": 100, "gridY": 175, "name": "Alta"}}
    w.fetch_ski(client, grid, threading.Lock(), CFG["ski"][0])
    assert client.seen[0] == "gone" and "/points/40.5884,-111.6386" in client.seen[1]
