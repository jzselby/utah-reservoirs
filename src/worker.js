// Starts the GitHub Actions jobs on a timer, for this repository and for the other
// sites on jzselby.com.
//
// GitHub's own scheduler starts runs hours late for this account, or not at all, so
// Cloudflare's cron (see "triggers" in wrangler.jsonc) asks GitHub to run the workflows
// instead. Needs a secret named GITHUB_TOKEN: a fine-grained token with "Actions: read
// and write" on every repository named below.

const REPO = "jzselby/utah-reservoirs";
// Which job each cron line in wrangler.jsonc starts. Times are UTC and ignore daylight saving:
// the weather edition is prepared at 6:11 p.m. Mountain standard time (7:11 p.m. in summer).
// The Great Salt Lake gauges are refreshed on the same daily run; its water outline is retraced
// from satellite imagery on the 1st of February, May, August and November.
const SCHEDULE = {
  "11 1 * * *": ["weather.yml", "lake.yml"],
  "11 */3 * * *": ["update.yml"],
  "17 9 1 2,5,8,11 *": ["lake_satellite.yml"],
};

// Jobs in the other repositories go by Utah's clock, so daylight saving does not move
// them: this cron line ticks every hour, and each job names the Utah hours it runs in.
// Both workflows take `scheduled`, which makes a start that turns out to be unneeded
// harmless: the briefing skips itself once the day's report exists, so 8:21 and 9:21
// are second and third tries, not second and third briefings.
const HOURLY = "21 * * * *";
const BY_UTAH_HOUR = [
  // The Legislature tracker: every hour from 6:21 a.m. to 11:21 p.m.
  { repo: "jzselby/utah-leg", workflow: "sync.yml", from: 6, to: 23 },
  // Civic Scout's morning briefing: 7:21 a.m., after slcbuilding's update at about 7.
  { repo: "jzselby/civic-scout", workflow: "daily.yml", from: 7, to: 9 },
  // The ski conditions site: every hour from 5:21 a.m. (resort reports post from about 5) to 9:21 p.m.
  { repo: "jzselby/utahski", workflow: "refresh-data.yml", from: 5, to: 21 },
];

export function utahHour(time) {
  return Number(new Intl.DateTimeFormat("en-US", { timeZone: "America/Denver", hour: "numeric", hourCycle: "h23" })
    .format(new Date(time)));
}

// The jobs one cron tick starts: [{ repo, workflow, inputs }].
export function jobsFor(cron, time) {
  if (cron === HOURLY) {
    const hour = utahHour(time);
    return BY_UTAH_HOUR.filter((job) => job.from <= hour && hour <= job.to)
      .map(({ repo, workflow }) => ({ repo, workflow, inputs: { scheduled: "true" } }));
  }
  return (SCHEDULE[cron] || []).map((workflow) => ({ repo: REPO, workflow }));
}

async function dispatch({ repo, workflow, inputs }, token) {
  const name = `${repo} ${workflow}`;
  const res = await fetch(`https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "utah-reservoirs-scheduler",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(inputs ? { ref: "main", inputs } : { ref: "main" }),
  });
  if (!res.ok) throw new Error(`${name}: GitHub answered ${res.status} ${(await res.text()).slice(0, 200)}`);
  return name;
}

export default {
  async scheduled(event, env, ctx) {
    if (!env.GITHUB_TOKEN) {
      console.error("GITHUB_TOKEN secret is not set; no jobs were started");
      return;
    }
    const jobs = jobsFor(event.cron, event.scheduledTime);
    // The hourly line has nothing to start overnight; any other line always has a job.
    if (!jobs.length && event.cron !== HOURLY) console.error(`no job is mapped to cron "${event.cron}"`);
    const results = await Promise.allSettled(jobs.map((job) => dispatch(job, env.GITHUB_TOKEN)));
    for (const r of results) {
      if (r.status === "fulfilled") console.log(`started ${r.value}`);
      else console.error(String(r.reason));
    }
    if (results.some((r) => r.status === "rejected")) throw new Error("one or more jobs failed to start");
  },

  // Every request comes here first (run_worker_first in wrangler.jsonc) so that each
  // hostname can show its own page; the files themselves still come from ./public.
  async fetch(request, env) {
    return route(request, (path) => env.ASSETS.fetch(new Request(new URL(path, request.url), request)));
  },
};

const DOMAIN = "jzselby.com";
const LAKE = "/great-salt-lake";

// asset(path) fetches a file from ./public by its path there.
export async function route(request, asset) {
  const url = new URL(request.url);
  const host = url.hostname.toLowerCase();
  const path = url.pathname;

  if (host === `weather.${DOMAIN}`) {
    // The weather page lives in /weather/ but is this hostname's front page. Its own files
    // (suncalc.js) are tried there first; shared ones (/data/...) fall through to the root.
    if (path === "/weather" || path.startsWith("/weather/")) {
      return Response.redirect(`https://${host}${path.slice("/weather".length) || "/"}${url.search}`, 301);
    }
    const own = await asset(`/weather${path}`);
    return own.status === 404 && path !== "/" ? asset(path) : own;
  }

  if (host === `reservoirs.${DOMAIN}`) {
    if (path === "/weather" || path.startsWith("/weather/")) {
      return Response.redirect(`https://weather.${DOMAIN}${path.slice("/weather".length) || "/"}${url.search}`, 301);
    }
    return path.startsWith("/landing") ? asset("/__missing__") : asset(path);
  }

  if (host === `greatsaltlake.${DOMAIN}`) {
    // Same arrangement as weather: the page lives in /great-salt-lake/ but is this hostname's front page.
    if (path === LAKE || path.startsWith(`${LAKE}/`)) {
      return Response.redirect(`https://${host}${path.slice(LAKE.length) || "/"}${url.search}`, 301);
    }
    return asset(`${LAKE}${path}`);
  }

  if (host === DOMAIN || host === `www.${DOMAIN}`) {
    // The project list, plus the fonts it loads and the Great Salt Lake page at /great-salt-lake/.
    if (path === "/") return asset("/landing/");
    if (path === LAKE || path.startsWith(`${LAKE}/`)) return asset(path);
    return path.startsWith("/fonts/") ? asset(path) : asset("/__missing__");
  }

  // The workers.dev address keeps the original layout: reservoirs at /, weather at /weather/.
  return asset(path);
}
