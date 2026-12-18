// Run with: node --test tests/test_worker.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { jobsFor, route, utahHour } from "../src/worker.js";

const names = (cron, when) => jobsFor(cron, Date.parse(when)).map((job) => `${job.repo} ${job.workflow}`);
const LEG = "jzselby/utah-leg sync.yml";
const SCOUT = "jzselby/civic-scout daily.yml";

test("the briefing starts at 7:21 a.m. in Utah in winter and in summer", () => {
  assert.equal(utahHour(Date.parse("2026-12-04T14:21:00Z")), 7);
  assert.equal(utahHour(Date.parse("2027-07-04T13:21:00Z")), 7);
  assert.deepEqual(names("21 * * * *", "2026-12-04T14:21:00Z"), [SCOUT]);
  assert.deepEqual(names("21 * * * *", "2027-07-04T13:21:00Z"), [SCOUT]);
  assert.deepEqual(names("21 * * * *", "2027-07-04T14:21:00Z"), [SCOUT]);        // 8:21, a second try
  assert.deepEqual(names("21 * * * *", "2026-12-04T13:21:00Z"), [LEG]);          // 6:21 in winter
  assert.deepEqual(names("21 * * * *", "2026-12-04T17:21:00Z"), [LEG]);          // 10:21: tries are over
});

test("the Legislature tracker runs every four hours from 6:21 a.m. to 10:21 p.m. and rests overnight", () => {
  for (const utc of ["2026-12-04T13", "2026-12-04T17", "2026-12-04T21", "2026-12-05T01", "2026-12-05T05"]) {
    assert.ok(names("21 * * * *", `${utc}:21:00Z`).includes(LEG), utc);           // 6:21, 10:21, 2:21, 6:21, 10:21
  }
  for (const utc of ["2026-12-04T18", "2026-12-04T20", "2026-12-05T04", "2026-12-05T06"]) {
    assert.ok(!names("21 * * * *", `${utc}:21:00Z`).includes(LEG), utc);          // 11:21, 1:21, 9:21, 11:21 p.m.
  }
  assert.ok(names("21 * * * *", "2027-07-04T16:21:00Z").includes(LEG));          // 10:21 a.m. MDT
  for (const hour of ["07", "08", "09", "10", "11", "12"]) {                      // midnight to 5:21 a.m.
    assert.deepEqual(names("21 * * * *", `2026-12-05T${hour}:21:00Z`), []);
  }
});

test("jobs started by the hourly line say so, and this repository's own jobs are unchanged", () => {
  assert.deepEqual(jobsFor("21 * * * *", Date.parse("2026-12-04T21:21:00Z")),
    [{ repo: "jzselby/utah-leg", workflow: "sync.yml", inputs: { scheduled: "true" } }]);
  assert.deepEqual(jobsFor("11 */3 * * *", 0), [{ repo: "jzselby/utah-reservoirs", workflow: "update.yml" }]);
  assert.deepEqual(jobsFor("11 1 * * *", 0), []);                                // the weather edition's old line
  assert.deepEqual(jobsFor("5 5 * * *", 0), []);
});

const LAKE = "jzselby/great-salt-lake update.yml";
const OUTLINE = "jzselby/great-salt-lake outline.yml";

const WEATHER = "jzselby/utah-weather weather.yml";

test("the Great Salt Lake gauges and the weather edition start at 6:21 p.m. in Utah, winter and summer", () => {
  assert.deepEqual(names("21 * * * *", "2026-12-05T01:21:00Z"), [LEG, LAKE, WEATHER]);    // 6:21 p.m. MST
  assert.deepEqual(names("21 * * * *", "2027-07-05T00:21:00Z"), [LEG, LAKE, WEATHER]);    // 6:21 p.m. MDT
  assert.deepEqual(names("21 * * * *", "2026-12-05T00:21:00Z"), []);             // 5:21 p.m.
  assert.deepEqual(names("21 * * * *", "2026-12-05T02:21:00Z"), []);             // 7:21 p.m.
});

test("the Great Salt Lake outline is retraced at 3:21 a.m. on the 1st of Feb, May, Aug and Nov only", () => {
  assert.deepEqual(names("21 * * * *", "2027-02-01T10:21:00Z"), [OUTLINE]);      // Feb. 1, MST
  assert.deepEqual(names("21 * * * *", "2027-05-01T09:21:00Z"), [OUTLINE]);      // May 1, MDT
  assert.deepEqual(names("21 * * * *", "2027-08-01T09:21:00Z"), [OUTLINE]);
  assert.deepEqual(names("21 * * * *", "2027-11-01T09:21:00Z"), [OUTLINE]);      // Nov. 1 is still MDT in 2027
  assert.deepEqual(names("21 * * * *", "2027-02-02T10:21:00Z"), []);             // the 2nd
  assert.deepEqual(names("21 * * * *", "2027-03-01T10:21:00Z"), []);             // March
  assert.deepEqual(names("21 * * * *", "2027-02-01T11:21:00Z"), []);             // 4:21 a.m.
});

test("old /weather/ addresses go to the weather site; everything else is served from ./public", async () => {
  const asset = async (path) => new Response(path);
  for (const host of ["reservoirs.jzselby.com", "utah-reservoirs.example.workers.dev"]) {
    const moved = await route(new Request(`https://${host}/weather/`), asset);
    assert.equal(moved.status, 301);
    assert.equal(moved.headers.get("location"), "https://weather.jzselby.com/");
    const file = await route(new Request(`https://${host}/weather/suncalc.js?v=2`), asset);
    assert.equal(file.headers.get("location"), "https://weather.jzselby.com/suncalc.js?v=2");
    assert.equal(await (await route(new Request(`https://${host}/data/site.json`), asset)).text(), "/data/site.json");
    assert.equal(await (await route(new Request(`https://${host}/weatherman`), asset)).text(), "/weatherman");
  }
});
