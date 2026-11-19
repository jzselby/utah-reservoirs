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
    s = w.build_summary(periods, D("2026-11-19"))   # captured in the morning: E is the first day
    assert s.startswith("Rain likely. Cloudy. Tonight: Rain before 2am")
    assert "Friday: Rain and snow." in s
    assert len(s) <= w.SUMMARY_MAX
    assert "mph" not in s and "High near" not in s


def test_build_summary_evening_run_skips_the_remaining_tonight_and_describes_the_edition_day():
    # nws_forecast_slc_evening.json is the live forecast with its first ("Today") period removed, which is the
    # shape the API has at 6 p.m.: Tonight(D), E day, E night, E+1 day, ...
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc_evening.json"))
    assert [(p["date"].isoformat(), p["day"]) for p in periods[:4]] == [
        ("2026-11-19", False), ("2026-11-20", True), ("2026-11-20", False), ("2026-11-21", True)]
    s = w.build_summary(periods, D("2026-11-20"))
    assert s == ("Rain and snow likely. Mostly cloudy. Tonight: Rain and snow likely. Mostly cloudy. "
                 "Saturday: A slight chance of snow before 11am. Partly sunny.")
    assert w.nws_day(periods, D("2026-11-20"))["hi"] == 42      # Friday's high, not tonight's 35
    # the same list for an edition that is not there yet, or already gone, describes nothing
    assert w.build_summary(periods, D("2026-12-25")) is None


def test_build_summary_without_the_edition_day_starts_with_its_night():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    s = w.build_summary(periods[1:], D("2026-11-19"))   # a 6 p.m. list, edition = the same date: the day is gone
    assert s.startswith("Tonight: Rain before 2am") and "Friday:" in s


def test_build_summary_is_cut_at_a_sentence_end():
    long = " ".join(f"Sentence number {i} about clouds." for i in range(30))
    p = [period("2026-11-19T06:00:00-07:00", True, 50, detailed=long)]
    s = w.build_summary(p, D("2026-11-19"))
    assert len(s) <= w.SUMMARY_MAX and s.endswith(".")
    assert w.build_summary([], D("2026-11-19")) is None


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


def test_outlook_from_the_evening_list_starts_the_day_after_the_edition():
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc_evening.json"))
    e = D("2026-11-20")
    assert w.outlook_needs_met(periods, e)
    met = {D("2026-11-26"): {"hi": 46, "lo": 37, "w": "r"}, D("2026-11-27"): {"hi": 40, "lo": 30, "w": "c"}}
    outlook = w.build_outlook(periods, e, met)
    assert [d["date"] for d in outlook] == [f"2026-11-{n}" for n in range(21, 28)]
    assert [d["source"] for d in outlook] == ["nws"] * 5 + ["met"] * 2      # NWS stops two days short of seven
    assert (outlook[0]["hi"], outlook[0]["lo"]) == (41, 26) and outlook[0]["day"] == "Saturday"
    morning, _ = w.parse_nws_forecast(fixture("nws_forecast_slc.json"))
    assert w.build_outlook(morning, D("2026-11-19"), {})[0]["date"] == "2026-11-20"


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
    assert w.snow_inches(blocks, D("2026-11-19")) == pytest.approx(1.0)
    assert w.snow_inches(blocks, D("2026-11-20")) == pytest.approx(5.0)
    assert w.snow_inches(blocks, D("2026-11-21")) is None


def test_snow_day_boundaries_follow_daylight_saving_time():
    # Mountain time is UTC-6 in summer, so local midnight is 06:00Z; the block 00:00Z-12:00Z is 6 h on each side
    blocks = [snow_block("2026-07-02T00:00:00+00:00", 254, hours=12)]
    assert w.snow_inches(blocks, D("2026-07-01")) == pytest.approx(5.0)
    assert w.snow_inches(blocks, D("2026-07-02")) == pytest.approx(5.0)


def test_snow_counts_the_whole_edition_day_whatever_the_time_of_the_run():
    blocks = [snow_block("2026-11-19T12:00:00+00:00", 25.4), snow_block("2026-11-19T18:00:00+00:00", 152.4)]
    assert w.snow_inches(blocks, D("2026-11-19")) == pytest.approx(7.0)   # nothing is clipped to "now" any more


def test_ski_days_round_each_day_and_total_the_unrounded_days():
    # 3.81 mm is 0.15 in: each day rounds up to 0.2 but the total is 0.45, which rounds to 0.5 (not 0.6)
    blocks = [snow_block(f"2026-11-{d}T12:00:00+00:00", 3.81) for d in (19, 20, 21)]
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    assert w.ski_days(blocks, dates) == ([0.2, 0.2, 0.2], 0.5)
    whole = [snow_block(f"2026-11-{d}T12:00:00+00:00", mm) for d, mm in ((19, 12.7), (20, 0), (21, 254))]
    assert w.ski_days(whole, dates) == ([0.5, 0.0, 10.0], 10.5)


def test_ski_days_null_values_and_missing_coverage():
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    blocks = [snow_block("2026-11-19T12:00:00+00:00", None), snow_block("2026-11-19T18:00:00+00:00", 25.4),
              snow_block("2026-11-20T12:00:00+00:00", None)]
    # a null block adds nothing; a day with only null blocks, or none, is unknown rather than zero
    assert w.ski_days(blocks, dates) == ([1.0, None, None], 1.0)
    assert w.ski_days([snow_block("2026-11-19T12:00:00+00:00", None)], dates) == ([None, None, None], None)
    assert w.ski_days([], dates) == ([None, None, None], None)


def test_ski_days_from_the_fixture_cover_whole_days():
    blocks, _ = w.parse_snowfall(fixture("nws_gridpoint_alta.json"))
    dates = [D("2026-11-19"), D("2026-11-20"), D("2026-11-21")]
    days, total = w.ski_days(blocks, dates)
    assert days == [7.9, 13.0, 0.7] and total == 21.6   # 7.3 plus the hours of the first block that were already gone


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

EVENING = datetime(2026, 11, 19, 1, 11, tzinfo=timezone.utc)   # 6:11 p.m. on Nov. 18 in Denver: edition Nov. 19
SITE = fixture("site_reservoirs.json")
CFG = {
    "slc": {"name": "Salt Lake City", "lat": 40.7608, "lon": -111.8910},
    "almanac": {"sid": "KSLC", "station": "Salt Lake City International Airport", "cli": "SLC", "obs": "KSLC"},
    "air_quality": [{"name": "Salt Lake/Davis counties", "zip": "84101"}],
    "rivers": [{"name": "Bear (near Corinne)", "site": "10126000"}],
    "utah_map": [{"name": "Salt Lake City", "lat": 40.7608, "lon": -111.8910},
                 {"name": "Logan", "lat": 41.737, "lon": -111.8338}],
    "utah_extended": ["Logan"],
    "utah_yesterday": [{"name": "Alta", "sid": "USC00420072", "station": "Alta Base", "obs": "ATB"},
                       {"name": "Logan", "sid": "KLGU", "station": "Logan-Cache Airport", "obs": "KLGU"},
                       {"name": "Moab", "sid": "KCNY", "station": "Canyonlands Field (Moab)", "obs": "KCNY", "cli": "CNY"},
                       {"name": "Ogden", "sid": "USC00426405", "station": "Ogden-Hinckley Airport", "obs": "KOGD"}],
    "utah_extra": [{"name": "Wendover", "obs": "KENV"}],
    "nation": [{"name": "Denver", "lat": 39.7392, "lon": -104.9903, "tz": "America/Denver"},
               {"name": "Honolulu", "lat": 21.3069, "lon": -157.8583, "tz": "Pacific/Honolulu"}],
    "world": [{"name": "London", "lat": 51.5074, "lon": -0.1278, "tz": "Europe/London"}],
    "ski": [{"name": "Alta", "lat": 40.5884, "lon": -111.6386, "base_ft": 8530, "summit_ft": 10550},
            {"name": "Brian Head", "lat": 37.702, "lon": -112.85, "base_ft": 9600, "summit_ft": 10970}],
}
GRID = {w.grid_key(p["lat"], p["lon"]): {"office": "SLC", "gridX": 1, "gridY": 1, "name": p["name"]}
        for p in [CFG["slc"], *CFG["utah_map"], *CFG["nation"], *CFG["ski"]]}
CLI_IDS = {"1baa5b85-c083-472d-8d41-d54a153e2430": "nws_cli_slc_evening.txt",
           "cc9149aa-d488-4419-9040-3c85676bf806": "nws_cli_slc_final.txt", "cny-evening": "nws_cli_cny_evening.txt"}


def evening_forecast():
    """The evening list (Tonight(D), E day, ...) moved back a day, so it fits the Nov. 18 6:11 p.m. run."""
    d = fixture("nws_forecast_slc_evening.json")
    for p in d["properties"]["periods"]:
        for k in ("startTime", "endTime"):
            p[k] = (datetime.fromisoformat(p[k]) - timedelta(days=1)).isoformat()
    return d


class FakeClient:
    """Answers each endpoint from the fixtures; `down` lists URL fragments that fail with HTTP 503."""

    def __init__(self, down=(), evening=False):
        self.down, self.requests, self.seen, self.evening = list(down), 0, [], evening

    def get_json(self, url, body=None, timeout=30, retries=3):
        self.requests += 1
        self.seen.append(url)
        if any(fragment in url for fragment in self.down):
            raise w.FetchError("HTTP 503", 503)
        if url.startswith("https://api.weather.gov/gridpoints") and not url.endswith("/forecast"):
            return fixture("nws_gridpoint_alta.json")
        if url.startswith("https://api.weather.gov/gridpoints"):
            return evening_forecast() if self.evening else fixture("nws_forecast_slc.json")
        if url.startswith("https://api.weather.gov/products/types/CLI/locations/"):
            loc = url.rsplit("/", 1)[1]
            if loc == "CNY":
                return {"@graph": [{"id": "cny-evening", "issuanceTime": "2026-11-18T23:29:00+00:00"}]}
            return fixture("nws_products_cli_slc.json") if loc == "SLC" else {"@graph": []}
        if url.startswith("https://api.weather.gov/products/types/RTP/"):
            return {"@graph": []}
        if url.startswith("https://api.weather.gov/products/"):
            return {"productText": (FIXTURES / CLI_IDS[url.rsplit("/", 1)[1]]).read_text()}
        if url.startswith("https://api.weather.gov/stations/"):
            station = url.split("/")[4]
            name = f"nws_obs_{station.lower()}.json"
            return fixture(name) if (FIXTURES / name).exists() else {"features": []}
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


def collect(prev=None, grid=None, client=None, key=None, now=NOW, site=SITE):
    c = w.Collector(CFG, prev or {}, copy.deepcopy(grid if grid is not None else GRID), now, client or FakeClient(), key, site)
    return c, c.run()


def test_full_run_produces_the_contract_shape():
    c, doc = collect()
    assert list(doc) == ["generated", "edition", "today", "slc", "almanac", "air_quality", "rivers", "reservoirs", "utah_map",
                         "utah_yesterday", "utah_extended", "ski", "nation", "world", "updated", "errors"]
    assert doc["generated"] == "2026-11-19T16:50:00Z" and doc["today"] == "2026-11-19"
    assert doc["edition"] == {"date": "2026-11-19", "prepared": "2026-11-19T16:50:00Z"}
    assert doc["air_quality"] is None and doc["updated"]["air_quality"] is None  # no key, nothing to carry: not an error
    assert c.failed == []
    assert doc["slc"]["issued"] == "2026-11-19T06:31:27Z" and len(doc["slc"]["outlook"]) == 7
    assert doc["almanac"]["record_high"] == {"value": 69, "year": 2020} and doc["almanac"]["date"] == "2026-11-18"
    assert doc["rivers"][0]["site"] == "10126000"
    assert doc["reservoirs"]["items"][0] == {"name": "Deer Creek", "pct": 53.3}
    assert doc["utah_map"]["date"] == "2026-11-19" and doc["utah_map"]["cities"][0]["hi"] == 47
    assert doc["utah_yesterday"]["date"] == "2026-11-18"
    assert doc["utah_extended"]["days"] == [{"date": "2026-11-20", "label": "Fri."}, {"date": "2026-11-21", "label": "Sat."}]
    assert doc["nation"]["cities"][0]["days"][0]["hi"] == 47 and len(doc["world"]["cities"][0]["days"]) == 2
    assert doc["ski"]["days"] == [{"date": "2026-11-19", "label": "Today"}, {"date": "2026-11-20", "label": "Fri."},
                                  {"date": "2026-11-21", "label": "Sat."}]
    assert doc["ski"]["resorts"][0] == {"name": "Alta", "elev_ft": 9800, "days": [7.9, 13.0, 0.7], "total": 21.6}
    assert all(doc["updated"][s] == "2026-11-19T16:50:00Z" for s in w.SECTIONS if s != "air_quality")
    json.loads(w.serialize(doc))


def test_the_evening_run_prepares_tomorrows_paper():
    """6:11 p.m. on Nov. 18: edition Nov. 19; forecasts for Nov. 19, same-day figures for Nov. 18."""
    c, doc = collect(now=EVENING, client=FakeClient(evening=True))
    assert doc["edition"] == {"date": "2026-11-19", "prepared": "2026-11-19T01:11:00Z"} and doc["today"] == "2026-11-19"
    assert doc["slc"]["summary"].startswith("Rain and snow likely. Mostly cloudy. Tonight: Rain and snow likely.")
    assert [d["date"] for d in doc["slc"]["outlook"]] == [f"2026-11-{n}" for n in range(20, 27)]
    sources = [d["source"] for d in doc["slc"]["outlook"]]
    assert sources[:5] == ["nws"] * 5 and sources[5] == "met"        # NWS runs out two days short; MET fills in
    # the almanac is Nov. 18 from the afternoon climate report, marked as a partial day
    assert doc["almanac"]["date"] == "2026-11-18" and doc["almanac"]["through"] == "5 p.m."
    assert (doc["almanac"]["high"], doc["almanac"]["low"]) == (47, 32) and c.sources["almanac"] == "nws-cli"
    y = doc["utah_yesterday"]
    assert y["date"] == "2026-11-18" and y["through"] == "4 p.m."           # the Moab report is valid as of 4 p.m.
    by = {x["name"]: x for x in y["cities"]}
    assert by["Moab"] == {"name": "Moab", "hi": 50, "lo": 32, "pcp": 0.0}   # the climate report
    assert by["Ogden"]["hi"] == 45 and by["Ogden"]["lo"] == 30              # observations
    assert by["Alta"] == {"name": "Alta", "hi": None, "lo": None, "pcp": None}
    assert y["high"] == {"value": 50, "station": "Canyonlands Field (Moab)"}
    assert doc["utah_map"]["date"] == "2026-11-19"
    assert [c_["label"] for c_ in doc["ski"]["days"]] == ["Today", "Fri.", "Sat."]
    assert doc["utah_extended"]["days"][0] == {"date": "2026-11-20", "label": "Fri."}
    assert doc["nation"]["days"] == [{"date": "2026-11-19", "label": "Today"}, {"date": "2026-11-20", "label": "Fri."}]


def test_met_is_asked_once_per_city_with_four_decimals():
    client = FakeClient()
    collect(client=client)
    met = [u for u in client.seen if "api.met.no" in u]
    assert len(met) == 2  # London, plus Salt Lake City for the days NWS does not reach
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


def test_air_quality_forecast_is_the_one_for_the_edition_date():
    # the fixture holds Nov. 19 (Moderate, 58) and Nov. 20 (USG); the evening run of Nov. 19 makes edition Nov. 20
    _, doc = collect(now=NOW + timedelta(hours=8), key="K")
    assert doc["edition"]["date"] == "2026-11-20"
    assert doc["air_quality"]["date"] == "2026-11-20"
    assert doc["air_quality"]["areas"][0]["category"] == "Unhealthy for Sensitive Groups"


def test_keyless_run_keeps_a_fresh_air_quality_forecast_even_from_the_last_edition():
    kept = {"date": "2026-11-19", "areas": [{"name": "Utah County", "category": "Good", "aqi": 31, "pollutant": "PM2.5"}]}
    prev = {"edition": {"date": "2026-11-19"}, "air_quality": kept, "updated": {"air_quality": "2026-11-19T01:00:00Z"}}
    _, doc = collect(prev=prev, key=None, now=NOW)
    assert doc["air_quality"] == kept and doc["updated"]["air_quality"] == "2026-11-19T01:00:00Z"
    assert not any(e.startswith("air_quality") for e in doc["errors"])
    # the next evening's edition (the file is 24 hours old by then) does not blank it while it is under 24 hours
    _, doc = collect(prev=prev, key=None, now=datetime(2026, 11, 20, 0, 59, tzinfo=timezone.utc))
    assert doc["edition"]["date"] == "2026-11-20" and doc["air_quality"] == kept
    # but an old forecast is dropped
    _, doc = collect(prev=prev, key=None, now=datetime(2026, 11, 20, 1, 11, tzinfo=timezone.utc))
    assert doc["air_quality"] is None


def test_one_city_failing_carries_the_previous_value():
    _, first = collect()
    c = w.Collector(CFG, first, copy.deepcopy(GRID), NOW + timedelta(hours=1), FakeClient(), None, SITE)
    c.fetch_all_nws()
    c.nws[w.grid_key(39.7392, -104.9903)] = w.FetchError("HTTP 503", 503)   # Denver fails, Honolulu works
    c.section("nation", c.build_nation)
    assert c.out["nation"]["cities"][0]["days"] == first["nation"]["cities"][0]["days"]
    assert "nation/Denver: HTTP 503" in c.errors and c.failed == []     # a city is not a failed section
    assert c.updated["nation"] == "2026-11-19T17:50:00Z"


def test_city_without_history_is_null_not_missing():
    c = w.Collector(CFG, {}, copy.deepcopy(GRID), NOW, FakeClient(), None, SITE)
    c.fetch_all_nws()
    c.nws[w.grid_key(21.3069, -157.8583)] = w.FetchError("HTTP 503", 503)
    c.section("nation", c.build_nation)
    honolulu = c.out["nation"]["cities"][1]
    assert honolulu == {"name": "Honolulu", "days": [{"hi": None, "lo": None, "w": None}] * 2}
    assert c.errors == ["nation/Honolulu: HTTP 503"]


def test_failed_section_carries_the_same_edition_and_never_the_last_one():
    _, first = collect()
    c, doc = collect(prev=first, client=FakeClient(down=["data.rcc-acis.org", "api.weather.gov/products", "api.weather.gov/stations"]),
                     now=NOW + timedelta(hours=1))
    assert "almanac" in c.failed and "utah_yesterday" in c.failed
    assert doc["almanac"] == first["almanac"] and doc["updated"]["almanac"] == first["updated"]["almanac"]
    assert doc["utah_yesterday"] == first["utah_yesterday"]
    assert doc["slc"]["issued"] and doc["updated"]["slc"] == "2026-11-19T17:50:00Z"
    # 30 hours later the carried copy is too old
    c, doc = collect(prev=first, client=FakeClient(down=["data.rcc-acis.org", "api.weather.gov/products", "api.weather.gov/stations"]),
                     now=NOW + timedelta(hours=30))
    assert doc["almanac"] is None and doc["updated"]["almanac"] is None
    # and a run of the next edition (it is 11:50 p.m. in Denver, the file is 14 hours old) must not show it as its own
    c, doc = collect(prev=first, client=FakeClient(down=["data.rcc-acis.org", "api.weather.gov/products", "api.weather.gov/stations"]),
                     now=NOW + timedelta(hours=14))
    assert doc["edition"]["date"] == "2026-11-20" and doc["almanac"] is None and doc["utah_yesterday"] is None


def test_no_carry_of_the_high_that_is_gone_late_in_the_day_any_more():
    """A run from 4 p.m. on is for tomorrow: the daytime period that belongs to the edition is always there."""
    late = NOW + timedelta(hours=9)   # 18:50 in Denver on Nov. 19: edition Nov. 20
    periods, _ = w.parse_nws_forecast(fixture("nws_forecast_slc_evening.json"))
    cell = w.cell_from_nws(periods, w.edition_date(late))
    assert (cell["hi"], cell["lo"]) == (42, 30)


def test_world_columns_follow_the_edition_in_every_local_time_zone():
    c, doc = collect(now=EVENING, client=FakeClient(evening=True))
    assert doc["world"]["days"] == [{"date": "2026-11-19", "label": "Today"}, {"date": "2026-11-20", "label": "Fri."}]
    assert len(doc["world"]["cities"][0]["days"]) == 2


def test_every_section_failing_is_detected():
    client = FakeClient(down=["api.weather.gov", "api.met.no", "rcc-acis", "usgs.gov", "airnowapi"])
    c, doc = collect(client=client, key="K", site=None)
    assert sorted(c.failed) == sorted(c.attempted) and len(c.attempted) == 11
    assert all(doc[s] is None for s in w.SECTIONS)
    assert len(doc["errors"]) >= 10


def test_utah_table_falls_back_to_acis_when_nws_has_too_little():
    c, doc = collect(client=FakeClient(down=["api.weather.gov/products", "api.weather.gov/stations"]))
    y = doc["utah_yesterday"]
    assert c.sources["utah_yesterday"] == "acis" and y["date"] == "2026-11-18" and "through" not in y
    assert y["cities"][0]["name"] == "Alta" and y["cities"][0]["hi"] == 29
    assert any("using ACIS" in e for e in doc["errors"])


def test_almanac_falls_back_to_observations_with_acis_normals_and_records():
    c, doc = collect(now=EVENING, client=FakeClient(evening=True, down=["api.weather.gov/products"]))
    a = doc["almanac"]
    assert c.sources["almanac"] == "nws-observations+acis" and a["date"] == "2026-11-18"
    assert (a["high"], a["low"]) == (46, 32)                         # from the observations (whole degrees C)
    assert (a["normal_high"], a["normal_low"]) == (49, 32) and a["record_high"] == {"value": 69, "year": 2020}
    assert a["through"] == "6 p.m." and a["precip"]["day"] == 0.0 and a["precip"]["month"] == 2.77


def test_almanac_last_resort_is_the_last_complete_day_under_its_own_date():
    class Client(FakeClient):
        def get_json(self, url, body=None, timeout=30, retries=3):
            if url.endswith("StnData") and body["sdate"] == "2026-11-18":
                return {"data": [["2026-11-18", "M", "M", "M", "49", "32", "M", "0.79", "M", "13.59"]]}
            if url.endswith("StnData") and body["sdate"] == "2026-11-17":
                return {"data": [["2026-11-17", "50", "33", "0.00", "49", "32", "2.77", "0.79", "13.68", "13.59"]]}
            return super().get_json(url, body, timeout, retries)
    c, doc = collect(now=EVENING, client=Client(evening=True, down=["api.weather.gov/products", "api.weather.gov/stations"]))
    assert c.sources["almanac"] == "acis" and doc["almanac"]["date"] == "2026-11-17" and "through" not in doc["almanac"]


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
    assert alta["total"] == 21.6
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


# ---- the edition date ----------------------------------------------------------------------------------

def denver(text):
    return datetime.fromisoformat(text).replace(tzinfo=DENVER)


@pytest.mark.parametrize("local,edition", [
    ("2026-11-19 09:50", "2026-11-19"),    # the morning: the paper of the same date
    ("2026-11-19 15:59", "2026-11-19"),    # last minute of the old edition
    ("2026-11-19 16:00", "2026-11-20"),    # the boundary: from 4 p.m. on it is tomorrow's paper
    ("2026-11-19 18:11", "2026-11-20"),    # the scheduled run
    ("2026-11-19 23:59", "2026-11-20"),
    ("2026-11-20 00:00", "2026-11-20"),
    ("2026-11-20 15:59", "2026-11-20"),
    ("2026-11-20 16:00", "2026-11-21"),
    ("2026-12-31 18:11", "2027-01-01"),    # the year turns
])
def test_edition_date_is_the_denver_date_eight_hours_on(local, edition):
    assert w.edition_date(denver(local)) == D(edition)
    assert w.edition_date(denver(local).astimezone(timezone.utc)) == D(edition)


def test_edition_date_across_daylight_saving_changes():
    # Nov. 1, 2026: clocks go back at 2 a.m. (MDT to MST), so 4 p.m. is 9 hours of real time after midnight
    assert w.edition_date(datetime(2026, 11, 1, 22, 59, tzinfo=timezone.utc)) == D("2026-11-01")    # 15:59 MST
    assert w.edition_date(datetime(2026, 11, 1, 23, 0, tzinfo=timezone.utc)) == D("2026-11-02")      # 16:00 MST
    assert w.edition_date(datetime(2026, 11, 1, 5, 59, tzinfo=timezone.utc)) == D("2026-11-01")      # 23:59 MDT on Oct. 31
    # Mar. 8, 2026: clocks go forward at 2 a.m., so the real-time 8 hours land an hour later on the wall clock
    assert w.edition_date(datetime(2026, 3, 8, 21, 59, tzinfo=timezone.utc)) == D("2026-03-08")      # 15:59 MDT
    assert w.edition_date(datetime(2026, 3, 8, 22, 0, tzinfo=timezone.utc)) == D("2026-03-09")       # 16:00 MDT
    assert w.edition_date(datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)) == D("2026-03-08")        # 00:00 MST
    # the scheduled 6:11 p.m. run is always the next day's paper, on either side of a change
    for day in ("2026-03-07", "2026-03-08", "2026-10-31", "2026-11-01"):
        assert w.edition_date(denver(f"{day} 18:11")) == D(day) + timedelta(days=1)


def test_edition_labels_and_day_before():
    c = w.Collector(CFG, {}, {}, datetime(2026, 11, 19, 1, 11, tzinfo=timezone.utc), FakeClient(), None)
    assert (c.edition, c.day) == (D("2026-11-19"), D("2026-11-18"))
    assert [x["label"] for x in w.day_columns(c.edition, 3, with_today=True)] == ["Today", "Fri.", "Sat."]


def test_ap_clock():
    assert [w.ap_clock(*t) for t in ((17, 0), (16, 30), (12, 0), (0, 0), (9, 5), (0, 15), (12, 20), (23, 45))] == \
        ["5 p.m.", "4:30 p.m.", "noon", "midnight", "9:05 a.m.", "12:15 a.m.", "12:20 p.m.", "11:45 p.m."]


# ---- NWS climate report (CLI) --------------------------------------------------------------------------

def text_fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_cli_afternoon_issuance_is_a_partial_day():
    c = w.parse_cli(text_fixture("nws_cli_slc_evening.txt"))
    assert c["date"] == D("2026-11-18") and c["through"] == "5 p.m."
    assert (c["high"], c["low"], c["normal_high"], c["normal_low"]) == (47, 32, 49, 32)
    assert c["record_high"] == {"value": 69, "year": 2020} and c["record_low"] == {"value": 3, "year": 1880}
    assert c["precip"] == {"day": 0.0, "month": 2.77, "month_normal": 0.79, "year": 13.68, "year_normal": 13.59}


def test_parse_cli_after_midnight_issuance_is_the_complete_day_headed_yesterday():
    c = w.parse_cli(text_fixture("nws_cli_slc_final.txt"))     # issued 1:22 a.m. Nov. 19 for Nov. 18, rows say YESTERDAY
    assert c["date"] == D("2026-11-18") and c["through"] is None and c["through_at"] is None
    assert (c["high"], c["low"]) == (47, 32) and c["precip"]["month"] == 2.77


def test_parse_cli_other_office_without_records_and_with_missing_values():
    c = w.parse_cli(text_fixture("nws_cli_cny_evening.txt"))   # Grand Junction's format: MM for records, 9999 record years
    assert c["through"] == "4 p.m." and (c["high"], c["low"]) == (50, 32) and (c["normal_high"], c["normal_low"]) == (51, 26)
    assert c["record_high"] is None and c["record_low"] is None
    assert c["precip"]["year"] == 8.24 and c["precip"]["month_normal"] == 0.24


def test_parse_cli_handles_trace_negative_temperatures_and_missing_observations():
    text = text_fixture("nws_cli_slc_evening.txt")
    text = text.replace("  MINIMUM         32    724 AM   3    1880  32      0       45",
                        "  MINIMUM         -4    724 AM   -12  1880  32      0       45")
    text = text.replace("  TODAY            0.00          1.56 1875   0.05  -0.05     0.00", "  TODAY              T          1.56 1875   0.05  -0.05     0.00")
    c = w.parse_cli(text)
    assert c["low"] == -4 and c["record_low"] == {"value": -12, "year": 1880} and c["precip"]["day"] == "T"
    text = text_fixture("nws_cli_slc_evening.txt").replace("MAXIMUM         47    337 PM", "MAXIMUM         MM     MM").replace("MINIMUM         32    724 AM", "MINIMUM         MM    MM")
    assert w.parse_cli(text)["high"] is None


def test_parse_cli_rejects_other_text():
    for text in ("", "NO REPORT", text_fixture("nws_rtp_slc.txt"), "THE X CLIMATE SUMMARY FOR SMARCH 3 2026"):
        with pytest.raises(ValueError):
            w.parse_cli(text)
    empty = text_fixture("nws_cli_slc_evening.txt").replace("47", "MM").replace("32", "MM").replace("0.00", "MM")
    with pytest.raises(ValueError, match="no observations"):
        w.parse_cli(empty)


def test_almanac_from_cli_marks_the_partial_day_only_when_there_is_one():
    a = w.almanac_from_cli("Salt Lake City International Airport", w.parse_cli(text_fixture("nws_cli_slc_evening.txt")))
    assert a["date"] == "2026-11-18" and a["through"] == "5 p.m." and a["precip"]["year"] == 13.68
    final = w.almanac_from_cli("X", w.parse_cli(text_fixture("nws_cli_slc_final.txt")))
    assert "through" not in final and set(final) == {"station", "date", "high", "low", "normal_high", "normal_low",
                                                       "record_high", "record_low", "precip"}


class ListingClient:
    """Serves a product listing and the given text for every product."""

    def __init__(self, listing, text):
        self.listing, self.text, self.seen = listing, text, []

    def get_json(self, url, body=None, timeout=30, retries=3):
        self.seen.append(url)
        if "/products/types/" in url:
            return self.listing
        return {"productText": self.text}


def test_fetch_cli_takes_the_newest_report_for_the_day_and_checks_the_header_date():
    listing = fixture("nws_products_cli_slc.json")
    final_text = text_fixture("nws_cli_slc_final.txt")
    cli = w.fetch_cli(ListingClient(listing, final_text), "SLC", D("2026-11-18"))
    assert cli["date"] == D("2026-11-18") and cli["through"] is None            # the 1:22 a.m. issuance wins
    # at 6:11 p.m. on the day itself only the afternoon report exists
    evening = ListingClient(listing, text_fixture("nws_cli_slc_evening.txt"))
    assert w.fetch_cli(evening, "SLC", D("2026-11-18"), utc("2026-11-19T01:11:00+00:00"))["through"] == "5 p.m."
    assert len([u for u in evening.seen if "/products/types/" not in u]) == 1       # one product fetched, not both
    # a report for another day is never used: Nov. 19's window holds nothing yet, and a stale text is rejected
    assert w.fetch_cli(ListingClient(listing, final_text), "SLC", D("2026-11-19")) is None
    other = {"@graph": [{"id": "x", "issuanceTime": "2026-11-19T20:00:00+00:00"}]}
    assert w.fetch_cli(ListingClient(other, final_text), "SLC", D("2026-11-19")) is None   # header says Nov. 18
    junk = ListingClient(other, "garbage")
    assert w.fetch_cli(junk, "SLC", D("2026-11-19")) is None
    assert w.fetch_cli(ListingClient({"@graph": []}, ""), "SLC", D("2026-11-19")) is None


# ---- NWS RTP product -----------------------------------------------------------------------------------

def test_parse_rtp_reads_the_airport_tables_and_dates_them_by_the_data_day():
    r = w.parse_rtp(text_fixture("nws_rtp_slc.txt"))        # issued 9:15 a.m. June 16, 2026 (the last one ever listed)
    assert r["issued"] == D("2026-06-16") and r["date"] == D("2026-06-15")     # ASOS tables run 06Z yesterday to 06Z
    assert len(r["stations"]) == 34
    assert r["stations"]["SLC"] == {"name": "Salt Lake City Intl", "hi": 88, "lo": 64, "pcp": 0.0}
    assert r["stations"]["LGU"]["pcp"] == "T" and r["stations"]["SGU"]["hi"] == 103
    assert r["stations"]["HCR"]["lo"] == 40        # AWOS table too
    assert "CALU1" not in r["stations"]            # COOP and CoCoRaHS tables (morning-observer reports) are not read


def test_parse_rtp_rejects_other_text_and_empty_tables():
    for text in ("", text_fixture("nws_cli_slc_final.txt"), "RTPSLC\n\nNational Weather Service Salt Lake City UT\n915 AM MDT Tue Jun 16 2026\n"):
        with pytest.raises(ValueError):
            w.parse_rtp(text)


def test_fetch_rtp_uses_only_a_product_for_the_day_and_copes_with_an_empty_list():
    text = text_fixture("nws_rtp_slc.txt")
    listing = {"@graph": [{"id": "a", "issuanceTime": "2026-06-16T15:16:00+00:00"}]}
    assert w.fetch_rtp(ListingClient(listing, text), D("2026-06-15"))["stations"]["SLC"]["hi"] == 88
    assert w.fetch_rtp(ListingClient(listing, text), D("2026-11-18")) is None
    assert w.fetch_rtp(ListingClient({"@graph": []}, ""), D("2026-11-18")) is None


def test_station_day_prefers_rtp_then_the_climate_report_then_observations():
    c = w.Collector(CFG, {}, {}, EVENING, FakeClient(), None, SITE)
    rtp = {"stations": {"LGU": {"name": "x", "hi": 41, "lo": 20, "pcp": 0.01}}}
    assert c.station_day({"name": "Logan", "obs": "KLGU"}, rtp) == {"hi": 41, "lo": 20, "pcp": 0.01, "source": "rtp", "through_at": None}
    moab = c.station_day({"name": "Moab", "obs": "KCNY", "cli": "CNY"}, None)
    assert (moab["source"], moab["hi"], moab["lo"]) == ("cli", 50, 32) and moab["through_at"].hour == 16
    ogden = c.station_day({"name": "Ogden", "obs": "KOGD"}, None)
    assert (ogden["source"], ogden["hi"], ogden["lo"]) == ("obs", 45, 30)
    assert isinstance(c.station_day({"name": "Nobody", "obs": "KXXX"}, None), w.FetchError)


# ---- station observations ------------------------------------------------------------------------------

def test_parse_observations_and_observed_day_from_saved_replies():
    kslc = w.parse_observations(fixture("nws_obs_kslc.json"))
    assert len(kslc) == 105 and kslc[0]["time"] > kslc[-1]["time"]
    day = w.observed_day(kslc)
    # the climate report for the same afternoon says 47/32: observations are whole degrees Celsius between hours
    assert (day["hi"], day["lo"], day["pcp"]) == (46, 32, 0.0) and day["last"] == utc("2026-11-19T01:00:00+00:00")
    ogden = w.observed_day(w.parse_observations(fixture("nws_obs_kogd.json")))
    assert (ogden["hi"], ogden["lo"]) == (45, 30)
    assert w.observed_day(w.parse_observations(fixture("nws_obs_klgu.json")))["pcp"] is None   # too few reports to say


def test_observed_day_precipitation_rules():
    def ob(hour, c=5.0, mm=None, text=""):
        return {"time": utc("2026-11-18T07:00:00+00:00") + timedelta(hours=hour), "temp_c": c,
                "precip_in": None if mm is None else mm / 25.4, "has_text": bool(text), "wet": "rain" in text.lower()}
    hourly = [ob(h, mm=0.0 if h != 5 else 2.54, text="Cloudy" if h != 5 else "Light Rain") for h in range(10)]
    assert w.observed_day(hourly)["pcp"] == 0.1                                            # reported every hour: summed
    assert w.observed_day([ob(h, text="Rain") for h in range(10)])["pcp"] is None          # rain, no amounts: unknown
    assert w.observed_day([ob(h, mm=0.0) for h in range(10)] [:3] + [ob(h, text="Rain") for h in range(3, 10)])["pcp"] is None
    assert w.observed_day([ob(h, text="Clear") for h in range(10)])["pcp"] == 0.0           # no precipitation reported at all
    assert w.observed_day([ob(h) for h in range(10)])["pcp"] is None                        # a station that says nothing
    assert w.observed_day([ob(h, mm=0.0, text="Rain") for h in range(10)])["pcp"] == "T"    # wet, hourly zeros: a trace
    assert w.observed_day([]) == {"hi": None, "lo": None, "pcp": None, "last": None}
    # failed quality control and absurd temperatures are dropped
    payload = {"features": [
        {"properties": {"timestamp": "2026-11-18T20:00:00+00:00", "temperature": {"value": 60, "qualityControl": "X"}}},
        {"properties": {"timestamp": "2026-11-18T19:00:00+00:00", "temperature": {"value": 5, "unitCode": "wmoUnit:degC"}}},
        {"properties": {"timestamp": "2026-11-18T18:00:00+00:00", "temperature": {"value": None}}},
        {"properties": {"timestamp": "bad", "temperature": {"value": 1}}}]}
    assert [e["temp_c"] for e in w.parse_observations(payload)] == [None, 5, None]


def test_through_label_only_while_the_day_is_still_going():
    run = utc("2026-11-19T01:11:00+00:00")       # 6:11 p.m. on Nov. 18
    assert w.through_label(utc("2026-11-19T01:00:00+00:00"), D("2026-11-18"), run) == "6 p.m."
    assert w.through_label(utc("2026-11-19T00:54:00+00:00"), D("2026-11-18"), run) == "5:54 p.m."
    assert w.through_label(utc("2026-11-19T04:00:00+00:00"), D("2026-11-18"), utc("2026-11-19T06:59:00+00:00")) == "9 p.m."   # 11:59 p.m. run
    assert w.through_label(utc("2026-11-19T04:00:00+00:00"), D("2026-11-18"), utc("2026-11-19T20:00:00+00:00")) is None   # the day is over: complete
    assert w.through_label(None, D("2026-11-18"), run) is None


def test_fetch_observed_day_asks_for_the_local_day_up_to_now():
    seen = []

    class Client:
        def get_json(self, url, body=None, timeout=30, retries=3):
            seen.append(url)
            return fixture("nws_obs_kogd.json")
    w.fetch_observed_day(Client(), "KOGD", D("2026-11-18"), utc("2026-11-19T01:11:00+00:00"))
    assert seen == ["https://api.weather.gov/stations/KOGD/observations?start=2026-11-18T07:00:00Z&end=2026-11-19T01:11:00Z&limit=500"]
    with pytest.raises(w.FetchError, match="not started"):
        w.fetch_observed_day(Client(), "KOGD", D("2026-11-19"), utc("2026-11-19T01:11:00+00:00"))
    class Empty:
        def get_json(self, url, body=None, timeout=30, retries=3):
            return {"features": []}
    with pytest.raises(w.FetchError, match="no temperature"):
        w.fetch_observed_day(Empty(), "KOGD", D("2026-11-18"), utc("2026-11-19T01:11:00+00:00"))


def test_build_almanac_with_observations_adds_the_day_to_acis_totals_once():
    row = ["2026-11-18", "M", "M", "M", "49", "32", "2.77", "0.79", "13.68", "13.59"]      # ACIS has no report for the day yet
    a = w.build_almanac("X", D("2026-11-18"), row, [], {"hi": 46, "lo": 32, "pcp": 0.12})
    assert (a["high"], a["low"]) == (46, 32) and a["precip"]["day"] == 0.12
    assert a["precip"]["month"] == 2.89 and a["precip"]["year"] == 13.8 and a["precip"]["month_normal"] == 0.79
    done = ["2026-11-18", "47", "32", "0.12", "49", "32", "2.89", "0.79", "13.80", "13.59"]   # ACIS already counts the day
    assert w.build_almanac("X", D("2026-11-18"), done, [], {"hi": 46, "lo": 32, "pcp": 0.12})["precip"]["month"] == 2.89
    unknown = w.build_almanac("X", D("2026-11-18"), row, [], {"hi": 46, "lo": 32, "pcp": None})
    assert unknown["precip"]["day"] is None and unknown["precip"]["month"] is None and unknown["precip"]["year"] is None
    assert w.build_almanac("X", D("2026-11-18"), row, [], {"hi": 46, "lo": 32, "pcp": "T"})["precip"]["month"] == 2.77


def test_extremes_of_station_rows():
    rows = [{"station": "B", "hi": 50, "lo": 20, "pcp": 0.1}, {"station": "A", "hi": 50, "lo": 25, "pcp": "T"},
            {"station": "C", "hi": None, "lo": 5, "pcp": None}]
    assert w.extremes_of(rows) == {"high": {"value": 50, "station": "A"}, "low": {"value": 5, "station": "C"},
                                   "wettest": {"value": 0.1, "station": "B"}}
    assert w.extremes_of([]) == {"high": None, "low": None, "wettest": None}
    dry = w.extremes_of([{"station": "A", "hi": 40, "lo": 20, "pcp": 0.0}])
    assert dry["wettest"] == {"value": 0.0, "station": None}        # a dry day names no station


# ---- reservoirs and air quality for the edition -------------------------------------------------------------

def test_build_reservoirs_snapshot():
    r = w.build_reservoirs(SITE)
    assert [x["name"] for x in r["items"]] == ["Deer Creek", "Flaming Gorge", "Jordanelle", "Lake Powell", "Pineview",
                                               "Rockport", "Strawberry"]
    assert r["items"][0] == {"name": "Deer Creek", "pct": 53.3} and r["items"][3] == {"name": "Lake Powell", "pct": 27.8}
    assert (r["date_from"], r["date_to"]) == ("2026-11-17", "2026-11-18")        # Bear Lake and the others are not in the box
    odd = {"reservoirs": [{"id": "pineview", "name": "Pineview Reservoir", "latest": {"pct": None}},
                          {"id": "rockport", "name": "Rockport Reservoir", "latest": {"pct": 42.46, "date": "2026-11-18"}}]}
    assert w.build_reservoirs(odd)["items"] == [{"name": "Pineview", "pct": None}, {"name": "Rockport", "pct": 42.5}]
    for bad in ({}, {"reservoirs": []}, {"reservoirs": [{"id": "bear-lake", "name": "Bear Lake"}]}):
        with pytest.raises(ValueError):
            w.build_reservoirs(bad)


def test_reservoirs_section_fails_cleanly_without_tracker_data():
    c, doc = collect(site=None)
    assert doc["reservoirs"] is None and "reservoirs" in c.failed
    assert any(e.startswith("reservoirs:") for e in doc["errors"])


def test_airnow_picks_the_edition_date_then_the_nearest_later_then_the_latest_earlier():
    rows = [{"DateForecast": "2026-11-19 ", "AQI": 40, "Category": {"Number": 1, "Name": "Good"}, "ParameterName": "PM2.5"},
            {"DateForecast": "2026-11-21 ", "AQI": 120, "Category": {"Number": 3, "Name": "Unhealthy for Sensitive Groups"}, "ParameterName": "PM2.5"},
            {"DateForecast": "2026-11-23 ", "AQI": 60, "Category": {"Number": 2, "Name": "Moderate"}, "ParameterName": "PM2.5"}]
    assert w.parse_airnow_area(rows, D("2026-11-21"))["date"] == "2026-11-21"       # exact
    assert w.parse_airnow_area(rows, D("2026-11-20"))["date"] == "2026-11-21"       # nearest later
    assert w.parse_airnow_area(rows, D("2026-11-22"))["date"] == "2026-11-23"
    assert w.parse_airnow_area(rows, D("2026-11-30"))["date"] == "2026-11-23"       # only earlier ones left: the latest
    assert w.build_air_quality([{"name": "X", "rows": rows}], D("2026-11-20"))["date"] == "2026-11-21"
