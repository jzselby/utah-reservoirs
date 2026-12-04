// Run with: node --test tests/test_worker.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { jobsFor, utahHour } from "../src/worker.js";

const names = (cron, when) => jobsFor(cron, Date.parse(when)).map((job) => `${job.repo} ${job.workflow}`);
const LEG = "jzselby/utah-leg sync.yml";
const SCOUT = "jzselby/civic-scout daily.yml";
const SKI = "jzselby/utahski refresh-data.yml";

test("the briefing starts at 7:21 a.m. in Utah in winter and in summer", () => {
  assert.equal(utahHour(Date.parse("2026-12-04T14:21:00Z")), 7);
  assert.equal(utahHour(Date.parse("2027-07-04T13:21:00Z")), 7);
  assert.deepEqual(names("21 * * * *", "2026-12-04T14:21:00Z"), [LEG, SCOUT, SKI]);
  assert.deepEqual(names("21 * * * *", "2027-07-04T13:21:00Z"), [LEG, SCOUT, SKI]);
  assert.deepEqual(names("21 * * * *", "2027-07-04T14:21:00Z"), [LEG, SCOUT, SKI]);   // 8:21, a second try
  assert.deepEqual(names("21 * * * *", "2026-12-04T13:21:00Z"), [LEG, SKI]);     // 6:21 in winter
  assert.deepEqual(names("21 * * * *", "2026-12-04T17:21:00Z"), [LEG, SKI]);     // 10:21: tries are over
});

test("the Legislature tracker runs from 6:21 a.m. to 11:21 p.m. and rests overnight", () => {
  assert.deepEqual(names("21 * * * *", "2026-12-05T06:21:00Z"), [LEG]);          // 11:21 p.m.
  for (const hour of ["07", "08", "09", "10", "11"]) {                            // midnight to 4:21 a.m.
    assert.deepEqual(names("21 * * * *", `2026-12-05T${hour}:21:00Z`), []);
  }
  assert.deepEqual(names("21 * * * *", "2026-12-05T12:21:00Z"), [SKI]);          // 5:21 a.m.: ski reports
});

test("the ski site refreshes from 5:21 a.m. to 9:21 p.m. in Utah", () => {
  assert.deepEqual(names("21 * * * *", "2026-12-05T04:21:00Z"), [LEG, SKI]);     // 9:21 p.m.
  assert.deepEqual(names("21 * * * *", "2026-12-05T05:21:00Z"), [LEG]);          // 10:21 p.m.
  assert.deepEqual(names("21 * * * *", "2027-07-04T11:21:00Z"), [SKI]);          // 5:21 a.m. in summer
});

test("jobs started by the hourly line say so, and this repository's own jobs are unchanged", () => {
  assert.deepEqual(jobsFor("21 * * * *", Date.parse("2026-12-04T20:21:00Z")),
    [{ repo: "jzselby/utah-leg", workflow: "sync.yml", inputs: { scheduled: "true" } },
     { repo: "jzselby/utahski", workflow: "refresh-data.yml", inputs: { scheduled: "true" } }]);
  assert.deepEqual(jobsFor("11 1 * * *", 0), [
    { repo: "jzselby/utah-reservoirs", workflow: "weather.yml" }, { repo: "jzselby/utah-reservoirs", workflow: "lake.yml" }]);
  assert.deepEqual(names("11 */3 * * *", 0), ["jzselby/utah-reservoirs update.yml"]);
  assert.deepEqual(jobsFor("5 5 * * *", 0), []);
});
