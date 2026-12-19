import { spawnSync } from "node:child_process";
import { appendFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const workflow = ".github/workflows/ci.yml";
const trustedPaths = new Set([workflow, `${workflow}@main`, `${workflow}@refs/heads/main`]);
const historyTimeoutMs = 120_000;
const pageSize = 30;
const maxPages = 3;
const isSha = (value) => typeof value === "string" && /^[0-9a-f]{40}$/u.test(value) && !/^0+$/u.test(value);
const unknown = (reason, sha = "") => ({ state: "unknown", reason, sha });

export async function findBaseline(read, repositoryId, currentRunId, signal = AbortSignal.timeout(historyTimeoutMs)) {
  const readWithinDeadline = async (path) => {
    signal.throwIfAborted();
    const result = await read(path, signal);
    signal.throwIfAborted();
    return result;
  };

  try {
    for (let page = 1; page <= maxPages; page++) {
      const { workflow_runs: runs } = await readWithinDeadline(
        `/actions/workflows/ci.yml/runs?branch=main&per_page=${pageSize}&page=${page}`,
      );
      if (!Array.isArray(runs) || runs.length > pageSize) return unknown("invalid_workflow_history");
      for (const run of runs) {
        if (String(run.id) === currentRunId || run.head_branch !== "main" || !trustedPaths.has(run.path) ||
            String(run.repository?.id) !== repositoryId || String(run.head_repository?.id) !== repositoryId ||
            !["push", "workflow_dispatch"].includes(run.event)) continue;
        if (!Number.isSafeInteger(run.id) || run.id <= 0) return unknown("invalid_workflow_history");

        // A retry can fail after an earlier attempt already confirmed delivery.
        const { total_count: total, jobs } = await readWithinDeadline(`/actions/runs/${run.id}/jobs?filter=all&per_page=100`);
        if (!Array.isArray(jobs) || total !== jobs.length) return unknown("incomplete_job_history");
        if (jobs.some((job) =>
          job.name === "Deploy production" && job.conclusion === "success" &&
          job.steps?.some((step) =>
            step.name === "Deploy exact CI-verified commit" && step.conclusion === "success"))) {
          if (!isSha(run.head_sha)) return unknown("invalid_baseline_sha");
          return { state: "found", sha: run.head_sha };
        }
      }
      if (runs.length < pageSize) return unknown("no_confirmed_deploy");
    }
    return unknown("history_limit_reached");
  } catch {
    // API errors can include credentials or internal URLs. The workflow reports a fixed reason.
    return unknown(signal.aborted ? "history_deadline_exceeded" : "history_unavailable");
  }
}

export function verifyBaseline(baseline, candidate, cwd = process.cwd()) {
  if (!isSha(candidate)) return unknown("invalid_candidate_sha");
  const head = spawnSync("git", ["rev-parse", "HEAD"], { cwd, encoding: "utf8" });
  if (head.status !== 0 || head.stdout.trim() !== candidate) return unknown("candidate_checkout_mismatch");
  if (baseline.state !== "found") return baseline;
  if (baseline.sha === candidate) return { state: "same", sha: baseline.sha };
  const ancestry = spawnSync("git", ["merge-base", "--is-ancestor", baseline.sha, candidate], { cwd });
  if (ancestry.status !== 0) return unknown("baseline_not_ancestor_or_missing", baseline.sha);
  return { state: "compare", sha: baseline.sha };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const {
    GH_TOKEN, GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_REPOSITORY_ID, GITHUB_RUN_ID, GITHUB_SHA, GITHUB_OUTPUT,
  } = process.env;
  const read = async (path, historySignal) => {
    const response = await fetch(`${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}${path}`, {
      headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${GH_TOKEN}` },
      redirect: "error",
      signal: AbortSignal.any([historySignal, AbortSignal.timeout(8000)]),
    });
    if (!response.ok) throw new Error("Cannot read Actions history");
    return response.json();
  };
  const baseline = GH_TOKEN && /^\d+$/u.test(GITHUB_REPOSITORY_ID ?? "")
    ? await findBaseline(read, GITHUB_REPOSITORY_ID, GITHUB_RUN_ID)
    : unknown("history_unavailable");
  const { state, reason = "", sha } = verifyBaseline(baseline, GITHUB_SHA);
  appendFileSync(GITHUB_OUTPUT, `state=${state}\nreason=${reason}\nsha=${sha}\n`);
}
