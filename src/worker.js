// Starts the GitHub Actions update jobs on a timer.
//
// GitHub's own scheduler never fired for this repository, so Cloudflare's cron
// (see "triggers" in wrangler.jsonc) asks GitHub to run the workflows instead.
// Needs a secret named GITHUB_TOKEN: a fine-grained token for this repository
// only, with "Actions: read and write".

const REPO = "jzselby/utah-reservoirs";
// Which job each cron line in wrangler.jsonc starts. Times are UTC and ignore daylight saving:
// the weather edition is prepared at 6:11 p.m. Mountain standard time (7:11 p.m. in summer).
const SCHEDULE = {
  "11 1 * * *": ["weather.yml"],
  "11 */3 * * *": ["update.yml"],
};

async function dispatch(workflow, token) {
  const res = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${workflow}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "utah-reservoirs-scheduler",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (!res.ok) throw new Error(`${workflow}: GitHub answered ${res.status} ${(await res.text()).slice(0, 200)}`);
  return workflow;
}

export default {
  async scheduled(event, env, ctx) {
    if (!env.GITHUB_TOKEN) {
      console.error("GITHUB_TOKEN secret is not set; no update jobs were started");
      return;
    }
    const workflows = SCHEDULE[event.cron] || [];
    if (!workflows.length) console.error(`no job is mapped to cron "${event.cron}"`);
    const results = await Promise.allSettled(workflows.map((w) => dispatch(w, env.GITHUB_TOKEN)));
    for (const r of results) {
      if (r.status === "fulfilled") console.log(`started ${r.value}`);
      else console.error(String(r.reason));
    }
    if (results.some((r) => r.status === "rejected")) throw new Error("one or more update jobs failed to start");
  },

  // Files in ./public are served directly; anything else lands here and gets the assets 404.
  async fetch(request, env) {
    return env.ASSETS.fetch(request);
  },
};
