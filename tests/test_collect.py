import json
import sys
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collect as c  # noqa: E402

D = date.fromisoformat
CAP = 1000  # 10% spike threshold = 100


def res(id="r", cadence="daily", cap=CAP, nrcs="T", usbr="1"):
    return c.Reservoir(id, id.title(), "Utah", nrcs, usbr, cap, cadence)


def run_of(start, values):
    d = D(start)
    return {d + timedelta(days=i): v for i, v in enumerate(values)}


# ---- parsing ---------------------------------------------------------------

def test_parse_nrcs_daily_keeps_missing_values_as_none():
    payload = [{"stationTriplet": "A", "data": [{"values": [{"date": "2026-01-01", "value": 5}, {"date": "2026-01-02"}]}]},
               {"stationTriplet": "B", "data": []}]
    assert c.parse_nrcs_daily(payload) == {"A": {D("2026-01-01"): 5, D("2026-01-02"): None}}


def test_parse_nrcs_monthly_values_and_latest_medians():
    payload = [{"stationTriplet": "A", "data": [{"values": [
        {"month": 10, "year": 2024, "value": 10, "median": 100},
        {"month": 10, "year": 2025, "value": 20, "median": 110.4}]}]}]
    values, medians = c.parse_nrcs_monthly(payload)["A"]
    assert values == {D("2024-10-01"): 10, D("2025-10-01"): 20}
    assert medians == {10: 110}


def test_parse_usbr():
    assert c.parse_usbr({"data": [["1963-06-28", 0.0], ["1963-06-29", None]]}) == {D("1963-06-28"): 0.0, D("1963-06-29"): None}


# ---- validation ------------------------------------------------------------

def test_clean_values_drops_bad_and_rounds():
    raw = {1: None, 2: -1, 3: 1200.4, 4: 1200, 5: 0, 6: 10.5, 7: float("nan"), 8: "9", 9: True}
    assert c.clean_values(raw, CAP) == {4: 1200, 5: 0, 6: 10}  # 1200 == 1.2*cap kept, 10.5 -> 10 (banker's)


# ---- merge / spike guard ---------------------------------------------------

def test_merge_overwrites_existing_dates_and_keeps_others():
    hist = run_of("2026-01-01", [500, 500, 500])
    merged, held = c.merge_history(hist, {D("2026-01-02"): 510, D("2026-01-04"): 520}, CAP, True)
    assert merged == {D("2026-01-01"): 500, D("2026-01-02"): 510, D("2026-01-03"): 500, D("2026-01-04"): 520}
    assert held == []


def test_spike_on_newest_day_is_held_until_confirmed():
    hist = run_of("2026-01-01", [500, 500])
    merged, held = c.merge_history(hist, {D("2026-01-03"): 800}, CAP, True)
    assert D("2026-01-03") not in merged
    assert [(d, v) for d, v, _ in held] == [(D("2026-01-03"), 800)]
    # next day confirms the shift: both accepted, nothing held
    merged, held = c.merge_history(hist, {D("2026-01-03"): 800, D("2026-01-04"): 810}, CAP, True)
    assert merged[D("2026-01-03")] == 800 and merged[D("2026-01-04")] == 810 and held == []


def test_single_day_spike_is_skipped_and_next_value_compared_to_last_accepted():
    hist = {D("2026-01-01"): 500}
    merged, held = c.merge_history(hist, {D("2026-01-02"): 900, D("2026-01-03"): 510}, CAP, True)
    assert merged == {D("2026-01-01"): 500, D("2026-01-03"): 510}
    assert len(held) == 1 and held[0][0] == D("2026-01-02")


def test_spike_threshold_is_strictly_greater_than_ten_percent():
    hist = {D("2026-01-01"): 500}
    merged, held = c.merge_history(hist, {D("2026-01-02"): 600}, CAP, True)  # exactly 100: fine
    assert merged[D("2026-01-02")] == 600 and not held


def test_first_incoming_value_is_compared_with_prior_history():
    hist = {D("2026-01-01"): 500, D("2026-03-01"): 100}
    _, held = c.merge_history(hist, {D("2026-02-01"): 900}, CAP, True)
    assert len(held) == 1  # compared with Jan 1 (earlier), not the later Mar 1 value


def test_backfill_has_no_spike_guard():
    merged, held = c.merge_history({}, {D("2026-01-01"): 100, D("2026-01-02"): 900, D("2026-01-03"): 100}, CAP, False)
    assert len(merged) == 3 and not held


def test_invalid_values_never_reach_history():
    merged, _ = c.merge_history({}, {D("2026-01-01"): None, D("2026-01-02"): -5, D("2026-01-03"): 5000}, CAP, True)
    assert merged == {}


def test_held_reading_does_not_replace_existing_value():
    hist = {D("2026-01-01"): 500, D("2026-01-02"): 505}
    merged, held = c.merge_history(hist, {D("2026-01-02"): 900}, CAP, True)
    assert merged[D("2026-01-02")] == 505 and len(held) == 1


# ---- feed selection --------------------------------------------------------

def test_pick_daily_incoming():
    nrcs = {D("2026-01-01"): 1, D("2026-01-02"): 2}
    usbr_newer = {D("2026-01-02"): 9, D("2026-01-03"): 3}
    assert c.pick_daily_incoming(nrcs, usbr_newer, False) == {D("2026-01-01"): 1, D("2026-01-02"): 2, D("2026-01-03"): 3}
    assert c.pick_daily_incoming(nrcs, {D("2026-01-02"): 9}, False) == nrcs
    assert c.pick_daily_incoming({}, usbr_newer, False) == usbr_newer
    assert c.pick_daily_incoming(nrcs, {D("2025-12-01"): 7}, True)[D("2025-12-01")] == 7
    assert c.pick_daily_incoming(nrcs, {}, False) == nrcs


TODAY = D("2026-02-10")


def test_merge_feeds_falls_back_to_usbr_and_respects_window():
    r = res()
    feeds = c.FeedData(usbr={"1": {D("2025-01-01"): 400.2, D("2026-02-05"): 500.4}})
    hist, _, flags, n = c.merge_feeds([r], {}, {}, feeds, TODAY, TODAY - timedelta(days=60), False)
    assert hist["r"] == {D("2026-02-05"): 500} and n == 1 and flags == []


def test_merge_feeds_nothing_fetched():
    existing = {"r": {D("2026-01-01"): 5}}
    hist, _, flags, n = c.merge_feeds([res()], existing, {}, c.FeedData(), TODAY, None, False)
    assert n == 0 and hist == existing


def test_merge_feeds_backfill_replaces_history_but_keeps_it_if_feed_empty():
    r, r2 = res("a"), res("b", nrcs="T2", usbr="2")
    feeds = c.FeedData(nrcs_daily={"T": {D("2026-01-01"): 10}})
    existing = {"a": {D("2020-01-01"): 99}, "b": {D("2020-01-01"): 98}}
    hist, _, _, n = c.merge_feeds([r, r2], existing, {}, feeds, TODAY, None, True)
    assert hist["a"] == {D("2026-01-01"): 10} and hist["b"] == existing["b"] and n == 1


def test_merge_feeds_monthly_skips_unfinished_month_and_merges_medians():
    r = res("m", "monthly", usbr=None)
    values = {D("2026-01-01"): 100, D("2026-02-01"): 120}
    feeds = c.FeedData(nrcs_monthly={"T": (values, {1: 90, 2: 95})})
    hist, med, flags, _ = c.merge_feeds([r], {}, {"m": {3: 7}}, feeds, TODAY, None, False)
    assert hist["m"] == {D("2026-01-01"): 100}
    assert med["m"] == {1: 90, 2: 95, 3: 7}


def test_merge_feeds_monthly_has_no_spike_guard():
    r = res("m", "monthly", usbr=None)
    feeds = c.FeedData(nrcs_monthly={"T": ({D("2025-11-01"): 100, D("2025-12-01"): 900}, {})})
    hist, _, flags, _ = c.merge_feeds([r], {}, {}, feeds, TODAY, None, False)
    assert len(hist["m"]) == 2 and flags == []


def test_merge_feeds_flags_carry_reservoir_id():
    feeds = c.FeedData(nrcs_daily={"T": {D("2026-02-09"): 900}})
    _, _, flags, _ = c.merge_feeds([res()], {"r": {D("2026-02-08"): 500}}, {}, feeds, TODAY, None, False)
    assert [(f["id"], f["date"], f["value"]) for f in flags] == [("r", "2026-02-09", 900)]


# ---- serialization ---------------------------------------------------------

def test_daily_round_trip_with_gaps_and_year_lines():
    r = res()
    values = {D("2025-12-30"): 1, D("2025-12-31"): 2, D("2026-01-02"): 4, D("2026-01-03"): 5}
    text = c.serialize_history(r, values)
    doc = json.loads(text)
    assert doc["values"] == [1, 2, None, 4, 5] and doc["start"] == "2025-12-30"
    assert list(doc) == ["id", "name", "unit", "cadence", "start", "values"]
    assert text.count("\n1,2,\nnull,4,5\n]") == 1  # one line per calendar year
    assert c.parse_history(text) == (values, {})


def test_monthly_round_trip_with_medians():
    r = res("m", "monthly")
    values = {D("2025-11-01"): 10, D("2026-01-01"): 30, D("2026-02-01"): 40}
    medians = {m: m * 100 for m in range(1, 13)}
    text = c.serialize_history(r, values, medians)
    doc = json.loads(text)
    assert doc["start"] == "2025-11" and doc["values"] == [10, None, 30, 40]
    assert doc["nrcs_median_by_month"]["12"] == 1200
    assert c.parse_history(text) == (values, medians)


def test_serialization_is_deterministic():
    r = res()
    values = run_of("2024-02-27", [1, 2, 3, 4])
    assert c.serialize_history(r, values) == c.serialize_history(r, dict(reversed(list(values.items()))))


def test_write_if_changed(tmp_path):
    p = tmp_path / "a" / "x.json"
    assert c.write_if_changed(p, "hi\n") is True
    mtime = p.stat().st_mtime_ns
    assert c.write_if_changed(p, "hi\n") is False and p.stat().st_mtime_ns == mtime
    assert c.write_if_changed(p, "ho\n") is True


# ---- typical / lookups -----------------------------------------------------

def years_of(month_day, years, value_fn):
    m, d = month_day
    return {date(y, m, d): value_fn(y) for y in years}


def test_daily_typical_median_needs_ten_years_and_uses_1991_2020_only():
    values = years_of((6, 1), range(1991, 2001), lambda y: y)       # 10 yrs -> median 1995.5
    values.update(years_of((6, 2), range(1991, 2000), lambda y: y))  # 9 yrs -> none
    values.update(years_of((6, 1), [1985, 2023], lambda y: 10 ** 7))  # outside window
    table = c.daily_typical_table(values)
    assert table == {(6, 1): 1996}  # 1995.5 rounds half up


def test_daily_typical_feb29_uses_feb28():
    values = years_of((2, 28), range(1991, 2002), lambda y: 100)
    values[D("1992-02-29")] = 999_999
    table = c.daily_typical_table(values)
    assert table == {(2, 28): 100}
    assert c.typical_key(D("2024-02-29")) == (2, 28)


def test_nearest_reading_prefers_exact_then_closest_earlier():
    v = {D("2026-01-05"): 1, D("2026-01-09"): 2}
    assert c.nearest_reading(v, D("2026-01-07"), 3) == D("2026-01-05")  # tie -> earlier
    assert c.nearest_reading(v, D("2026-01-09"), 3) == D("2026-01-09")
    assert c.nearest_reading(v, D("2026-02-01"), 3) is None


# ---- summary ---------------------------------------------------------------

def daily_history(latest="2026-02-10", n=800, cap=CAP):
    end = D(latest)
    return {end - timedelta(days=i): 400 + (i % 50) for i in range(n)}


def test_summarize_daily_lookups_and_series_shape():
    r = res()
    values = daily_history()
    del values[D("2026-02-03")]            # exact week-ago missing -> nearest within 3 days
    e = c.summarize_daily(r, values, TODAY)
    assert e["latest"] == {"date": "2026-02-10", "storage_af": 400, "pct": 40.0}
    assert e["week_ago"]["date"] == "2026-02-02"      # earlier neighbour wins the tie
    assert e["year_ago"]["date"] == "2025-02-10"
    assert e["typical"] is None and e["typical_series"] is None  # no 1991-2020 data
    assert e["stale"] is False and e["cadence"] == "daily"
    assert e["series"]["start"] == "2021-02-10" and e["series"]["step"] == "day"
    assert len(e["series"]["values"]) == (D("2026-02-10") - D("2021-02-10")).days + 1
    assert e["series"]["values"][-1] == 400 and e["series"]["values"][0] is None  # history shorter than 5y
    assert e["source"]["name"] == "Bureau of Reclamation via USDA NRCS"


def test_summarize_daily_week_ago_null_when_nothing_nearby_and_stale():
    values = {D("2026-02-10"): 400}
    e = c.summarize_daily(res(), values, D("2026-02-16"))
    assert e["week_ago"] is None and e["year_ago"] is None
    assert e["stale"] is True  # 6 days old
    assert c.summarize_daily(res(), values, D("2026-02-15"))["stale"] is False  # exactly 5 days


def test_summarize_daily_typical_aligned_with_series():
    values = {}
    for y in range(1991, 2021):
        for d in c.days(date(y, 1, 1), date(y, 12, 31)):
            values[d] = 300 + (y - 1991)  # median 314.5 -> 315 for every day
    values.update(daily_history("2026-02-10", 30))
    e = c.summarize_daily(res(), values, TODAY)
    assert e["typical"] == {"storage_af": 315, "pct": 31.5, "basis": "1991–2020 median for this date"}
    assert len(e["typical_series"]["values"]) == len(e["series"]["values"])
    assert e["typical_series"]["start"] == e["series"]["start"]
    assert set(e["typical_series"]["values"]) == {315}


def test_summarize_monthly():
    r = res("m", "monthly", usbr=None)
    values = {D("2025-10-01"): 300, D("2025-12-01"): 310, D("2026-10-01"): 400}
    medians = {m: 500 for m in range(1, 13)}
    e = c.summarize_monthly(r, values, medians, D("2026-12-01"))
    assert e["latest"] == {"date": "2026-10-31", "storage_af": 400, "pct": 40.0}
    assert e["year_ago"] == {"date": "2025-10-31", "storage_af": 300, "pct": 30.0}
    assert e["week_ago"] is None
    assert e["typical"] == {"storage_af": 500, "pct": 50.0, "basis": "NRCS 1991–2020 median for this month"}
    assert e["series"]["start"] == "2021-11" and e["series"]["step"] == "month" and len(e["series"]["values"]) == 60
    assert len(e["typical_series"]["values"]) == 60
    assert e["stale"] is False
    assert c.summarize_monthly(r, values, medians, D("2027-01-15"))["stale"] is True  # 76 days
    assert c.summarize_monthly(r, values, {}, TODAY)["typical"] is None


def test_build_summary_totals_order_and_flags():
    big = res("lake-powell", cap=2000)
    mid = res("mid", cap=1000)
    small = res("small", "monthly", cap=500, usbr=None)
    hist = {
        "lake-powell": daily_history(n=400, cap=2000),
        "mid": daily_history(n=400),
        "small": {D("2026-01-01"): 250, D("2025-01-01"): 100},
    }
    flags = [{"id": "z", "date": "2026-02-01", "value": 1, "reason": "x"}, {"id": "a", "date": "2026-02-02", "value": 2, "reason": "y"}]
    s = c.build_summary([small, mid, big], hist, {}, flags, TODAY)
    assert [e["id"] for e in s["reservoirs"]] == ["lake-powell", "mid", "small"]
    assert s["generated"] == "2026-02-10"
    allt, ex = s["totals"]["all"], s["totals"]["ex_powell"]
    assert allt["storage_af"] == 400 + 400 + 250 and allt["capacity_af"] == 3500
    assert allt["pct"] == round(1050 / 3500 * 100, 1)
    assert ex["capacity_af"] == 1500 and ex["storage_af"] == 650
    assert allt["year_ago_pct"] is not None
    assert [f["id"] for f in s["flags"]] == ["a", "z"]


def test_year_ago_pct_null_if_any_missing():
    r = res()
    s = c.build_summary([r], {"r": {D("2026-02-10"): 400}}, {}, [], TODAY)
    assert s["totals"]["all"]["year_ago_pct"] is None
    assert s["totals"]["ex_powell"]["year_ago_pct"] is None


def test_summary_is_deterministic_and_compact():
    r = res()
    s = c.build_summary([r], {"r": daily_history()}, {}, [], TODAY)
    text = c.serialize_summary(s)
    assert text == c.serialize_summary(c.build_summary([r], {"r": daily_history()}, {}, [], TODAY))
    assert "\n" not in text[:-1] and ", " not in text
    assert json.loads(text)["generated"] == "2026-02-10"


def test_summary_skips_reservoirs_without_data():
    s = c.build_summary([res("a"), res("b")], {"a": {D("2026-02-10"): 1}}, {}, [], TODAY)
    assert [e["id"] for e in s["reservoirs"]] == ["a"]


# ---- date helpers / config / retry ----------------------------------------

def test_date_helpers():
    assert c.add_months(D("2026-01-01"), -13) == D("2024-12-01")
    assert c.month_end(D("2024-02-01")) == D("2024-02-29")
    assert c.years_before(D("2024-02-29"), 5) == D("2019-02-28")


def test_config_matches_spec():
    rs = c.load_config()
    assert len({r.id for r in rs}) == len(rs) >= 10 and {r.cadence for r in rs} == {"daily", "monthly"}
    assert [r.id for r in rs if not r.daily] == ["bear-lake", "sevier-bridge"]
    assert next(r for r in rs if r.id == "lake-powell").capacity_af == 23314000


def test_fetch_json_retries_then_succeeds(monkeypatch):
    calls = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return b'{"ok": 1}'

    def fake_urlopen(req, timeout):
        calls.append(req.get_header("User-agent"))
        if len(calls) < 3:
            raise urllib.error.URLError("boom")
        return Resp()

    sleeps = []
    monkeypatch.setattr(c.urllib.request, "urlopen", fake_urlopen)
    assert c.fetch_json("http://x", sleep=sleeps.append) == {"ok": 1}
    assert len(calls) == 3 and sleeps == [2, 4] and calls[0] == "utah-reservoirs-collector"


def test_fetch_json_gives_up(monkeypatch):
    monkeypatch.setattr(c.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(c.FetchError):
        c.fetch_json("http://x", sleep=lambda s: None)


def test_smooth_typical_averages_neighbours_and_wraps_at_new_year():
    raw = {(d.month, d.day): 100.0 for d in c.days(date(2001, 1, 1), date(2001, 12, 31))}
    raw[(1, 1)] = 1600.0  # one jagged day
    out = c.smooth_typical(raw)
    assert out[(1, 1)] == out[(12, 25)] == out[(1, 8)] == 200  # 14 neighbours at 100 + one at 1600
    assert out[(6, 15)] == 100
    assert set(out) == set(raw)
