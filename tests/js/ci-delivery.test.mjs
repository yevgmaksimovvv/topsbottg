import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { runInNewContext } from "node:vm";
import { findBaseline, verifyBaseline } from "../../scripts/ci/delivery-baseline.mjs";

const repo = { id: 12 };
const current = "999";
const confirmedJob = {
  name: "Deploy production",
  conclusion: "success",
  steps: [{ name: "Deploy exact CI-verified commit", conclusion: "success" }],
};
const run = (id, sha, extra = {}) => ({
  id, head_sha: sha, path: ".github/workflows/ci.yml", head_branch: "main",
  repository: repo, head_repository: repo, event: "push", ...extra,
});

function readHistory(pages, runsToJobs = new Map()) {
  return async (path) => {
    const page = /&page=(\d+)$/u.exec(path);
    if (page) return { workflow_runs: pages[Number(page[1]) - 1] ?? [] };
    const id = Number(/\/runs\/(\d+)\/jobs/u.exec(path)[1]);
    const jobs = runsToJobs.get(id);
    assert.ok(jobs, `Unexpected job history lookup for run ${id}`);
    assert.match(path, /filter=all/u);
    return { total_count: jobs.length, jobs };
  };
}

test("only successful production work from main in the same repository confirms delivery", async () => {
  const sha = "a".repeat(40);
  const runs = [
    run(999, sha), run(8, sha, { event: "pull_request" }),
    run(7, sha, { event: "workflow_dispatch", head_branch: "feature" }),
    run(6, sha, { head_repository: { id: 13 } }),
    run(5, sha, { path: ".github/workflows/other.yml" }),
    run(12, sha, { path: ".github/workflows/ci.yml@feature" }),
    run(11, sha, { path: ".github/workflows/ci.yml@refs/tags/main" }),
    run(10, sha, { path: ".github/workflows/ci.yml@refs/heads/main-extra" }),
    run(4, "b".repeat(40)), run(3, "c".repeat(40)), run(2, "d".repeat(40)),
    run(1, sha, { event: "workflow_dispatch" }),
  ];
  const jobs = new Map([
    [4, [{ ...confirmedJob, conclusion: "cancelled" }]],
    [3, [{ ...confirmedJob, steps: [{ ...confirmedJob.steps[0], conclusion: "skipped" }] }]],
    [2, [{ name: "checks", conclusion: "success" }]],
    [1, [confirmedJob, { ...confirmedJob, conclusion: "failure" }]],
  ]);
  assert.deepEqual(await findBaseline(readHistory([runs], jobs), "12", current), { state: "found", sha });
});

test("history pagination, first run, limit, incomplete jobs, and inaccessible API stay distinct", async () => {
  const sha = "a".repeat(40);
  const page = Array.from({ length: 30 }, (_, i) =>
    run(i + 10, sha, { event: "pull_request" }));
  const search = (read) => findBaseline(read, "12", current);
  assert.deepEqual(await search(readHistory([page, [run(1, sha)]], new Map([[1, [confirmedJob]]]))),
    { state: "found", sha });
  assert.equal((await search(readHistory([[]]))).reason, "no_confirmed_deploy");
  assert.equal((await search(readHistory([page, page, page]))).reason, "history_limit_reached");
  assert.equal((await search(async (path) => path.includes("/jobs?")
    ? { total_count: 101, jobs: [confirmedJob] } : { workflow_runs: [run(1, sha)] })).reason, "incomplete_job_history");
  assert.equal((await search(async () => { throw new Error("private API data"); })).reason, "history_unavailable");
});

test("the workflow path accepts bare and main-qualified GitHub API values", async () => {
  const sha = "a".repeat(40);
  for (const suffix of ["", "@main", "@refs/heads/main"]) {
    const read = readHistory([[run(1, sha, { path: `.github/workflows/ci.yml${suffix}` })]],
      new Map([[1, [confirmedJob]]]));
    assert.deepEqual(await findBaseline(read, "12", current), { state: "found", sha });
  }
});

test("a shared history deadline aborts a slow request and stops the scan", { timeout: 2_000 }, async () => {
  const sha = "a".repeat(40);
  const requested = [];
  const signal = AbortSignal.timeout(50);
  const result = await findBaseline(async (path, requestSignal) => {
    assert.equal(requestSignal, signal);
    requested.push(path);
    if (path.includes("/workflows/")) return { workflow_runs: [run(2, sha), run(1, sha)] };
    await delay(500, undefined, { signal: requestSignal });
    return { total_count: 1, jobs: [confirmedJob] };
  }, "12", current, signal);

  assert.equal(result.reason, "history_deadline_exceeded");
  assert.deepEqual(requested, [
    "/actions/workflows/ci.yml/runs?branch=main&per_page=30&page=1",
    "/actions/runs/2/jobs?filter=all&per_page=100",
  ]);
});

test("synthetic delivery history compares the confirmed revision through multiple pushes and a revert", (t) => {
  const cwd = mkdtempSync(join(tmpdir(), "topsbot-delivery-test-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
  const commit = (file, content) => {
    writeFileSync(join(cwd, file), content);
    git("add", file);
    git("commit", "-qm", file);
    return git("rev-parse", "HEAD");
  };
  git("init", "--quiet");
  git("config", "user.email", "test@example.invalid");
  git("config", "user.name", "Test");
  git("config", "commit.gpgsign", "false");
  mkdirSync(join(cwd, "src"));
  mkdirSync(join(cwd, "docs"));
  const baseline = commit("src/app.py", "VERSION = 1\n");
  const runtime = commit("src/app.py", "VERSION = 2\n");
  const firstDocs = commit("docs/readme.md", "First docs change\n");
  const laterDocs = commit("docs/readme.md", "Second docs change\n");

  const changedPaths = (from, to) => git("diff", "--no-renames", "--name-only", from, to).split("\n");
  const verify = (sha, candidate) => verifyBaseline({ state: "found", sha }, candidate, cwd);
  assert.deepEqual(changedPaths(runtime, firstDocs), ["docs/readme.md"]);
  assert.deepEqual(verify(baseline, laterDocs), { state: "compare", sha: baseline });
  assert.deepEqual(changedPaths(baseline, laterDocs), ["docs/readme.md", "src/app.py"]);
  assert.deepEqual(verify(runtime, laterDocs), { state: "compare", sha: runtime });
  assert.deepEqual(changedPaths(runtime, laterDocs), ["docs/readme.md"]);
  assert.deepEqual(verify(laterDocs, laterDocs), { state: "same", sha: laterDocs });
  assert.equal(verify("d".repeat(40), laterDocs).reason, "baseline_not_ancestor_or_missing");
  assert.equal(verify(baseline, runtime).reason, "candidate_checkout_mismatch");

  const reverted = commit("src/app.py", "VERSION = 1\n");
  assert.equal(verify(baseline, reverted).state, "compare");
  assert.deepEqual(changedPaths(baseline, reverted), ["docs/readme.md"]);
});

const workflow = readFileSync(new URL("../../.github/workflows/ci.yml", import.meta.url), "utf8");
const delivery = workflow.split("\n  delivery:\n")[1];

test("the read-only workflow job runs exclusively after a CI-verified skip on main", () => {
  assert.match(delivery, /permissions:\s+contents: read\s+actions: read/u);
  assert.doesNotMatch(delivery, /secrets\.|environment:|workflow_dispatch|scripts\/ci-deploy/u);
  assert.match(delivery, /base: \$\{\{ steps\.baseline\.outputs\.sha \}\}\s+ref: \$\{\{ github\.sha \}\}/u);
  assert.match(delivery, /filters: \.github\/ci-paths\.yml\s+predicate-quantifier: some-with-excludes/u);
  const gate = /if: >-\s+\$\{\{([\s\S]*?)\}\}/u.exec(delivery)[1];
  function shouldVerify({ event = "push", ref = "refs/heads/main", deployment = "false",
    result = "success", cancelled = false } = {}) {
    return runInNewContext(gate, {
      github: { event_name: event, ref }, cancelled: () => cancelled,
      needs: { checks: { result }, changes: { outputs: { deployment } } },
    });
  }
  assert.equal(shouldVerify(), true);
  for (const input of [
    { event: "pull_request" }, { event: "workflow_dispatch" }, { ref: "refs/heads/feature" },
    { deployment: "true" }, { deployment: "" }, { result: "failure" }, { cancelled: true },
  ]) assert.equal(shouldVerify(input), false, JSON.stringify(input));
});

test("workflow reports a verified skip, a gap, and an unknown state with the candidate SHA", () => {
  const report = delivery.split("        run: |\n").at(-1);
  const base = "a".repeat(40);
  const candidate = "b".repeat(40);
  for (const [state, range, diff, status, message] of [
    ["same", "", "", 0, "Production skip confirmed"],
    ["compare", "success", "false", 0, "Production skip confirmed"],
    ["compare", "success", "true", 1, "Production delivery gap"],
    ["compare", "failure", "", 1, "Production delivery state unknown"],
    ["unknown", "", "", 1, "Production delivery state unknown"],
  ]) {
    const result = spawnSync("bash", ["-c", report], {
      encoding: "utf8",
      env: {
        BASE_SHA: base, GITHUB_SHA: candidate, BASELINE_STATE: state,
        RANGE_RESULT: range, DEPLOYMENT_DIFF: diff, REASON: "synthetic",
      },
    });
    assert.equal(result.status, status);
    assert.match(result.stdout, new RegExp(`${message}.*${base}.*${candidate}`, "u"));
  }
});
