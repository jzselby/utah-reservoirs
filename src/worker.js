// Starts the GitHub Actions update jobs on a timer.
//
// GitHub's own scheduler never fired for this repository, so Cloudflare's cron
// (see "triggers" in wrangler.jsonc) asks GitHub to run the workflows instead.
// Needs a secret named GITHUB_TOKEN: a fine-grained token for this repository
// only, with "Actions: read and write".

const REPO = "jzselby/utah-reservoirs";
const WORKFLOWS = ["weather.yml", "update.yml"];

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
    const results = await Promise.allSettled(WORKFLOWS.map((w) => dispatch(w, env.GITHUB_TOKEN)));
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
