import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { posix as path } from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { extraJobs, jobs as workflowJobs, suites, verifyResults } from "../../scripts/ci/check-results.mjs";

const source = await readFile(new URL("../../.github/ci-paths.yml", import.meta.url), "utf8");
const workflow = await readFile(new URL("../../.github/workflows/ci.yml", import.meta.url), "utf8");

// The file uses a deliberately small YAML subset. Reject unrecognized syntax.
function readFilters(content) {
  const filters = {};
  let current;
  for (const rawLine of content.split(/\r?\n/u)) {
    if (!rawLine.trim() || rawLine.trimStart().startsWith("#")) continue;
    const group = /^([a-z][a-z0-9_-]*):$/u.exec(rawLine);
    if (group) {
      current = group[1];
      assert.equal(filters[current], undefined, `Duplicate filter: ${current}`);
      filters[current] = [];
      continue;
    }
    const entry = /^  - '([^']+)'$/u.exec(rawLine);
    assert.ok(entry && current, `Unsupported filter configuration: ${rawLine}`);
    filters[current].push(entry[1]);
  }
  return filters;
}

const filters = readFilters(source);
assert.deepEqual(Object.keys(filters), ["full", ...suites, "unclassified", "deployment"]);
assert.match(workflow, /predicate-quantifier:\s*some-with-excludes/u);

// GitHub's paths-filter uses picomatch with dot=true. Mask leading dots in both
// the path and glob so Node's matchesGlob exercises the same hidden-path policy.
function matchWithHiddenFiles(file, glob) {
  const normalize = (value) => value.split("/").map((segment) =>
    segment.startsWith(".") ? `__dot__${segment.slice(1)}` : segment
  ).join("/");
  return path.matchesGlob(normalize(file), normalize(glob));
}

// some-with-excludes is evaluated per changed file: one positive match is enough,
// but a negated pattern permanently excludes that file from this group.
function matches(file, rules) {
  const included = rules.filter((rule) => !rule.startsWith("!"));
  const excluded = rules.filter((rule) => rule.startsWith("!")).map((rule) => rule.slice(1));
  return included.some((glob) => matchWithHiddenFiles(file, glob)) &&
    !excluded.some((glob) => matchWithHiddenFiles(file, glob));
}

function changed(groups, files) {
  return Object.fromEntries(Object.entries(groups).map(([name, rules]) =>
    [name, files.some((file) => matches(file, rules))]));
}

function jobBlock(name) {
  const block = workflow.split(`\n  ${name}:\n`)[1];
  assert.ok(block, `Missing job: ${name}`);
  return block.split(/\n  [\w-]+:/u)[0];
}

const selectors = Object.fromEntries(suites.map((suite) => {
  const output = new RegExp(`^ {6}${suite}: \\$\\{\\{ (.+) \\}\\}$`, "mu").exec(workflow);
  assert.ok(output, `Missing ${suite} selection expression`);
  const condition = suite === "python"
    ? "    if: ${{ !cancelled() && needs.changes.outputs.python == 'true' }}"
    : `    if: needs.changes.outputs.${suite} == 'true'`;
  assert.ok(jobBlock(suite).includes(condition));
  assert.ok(workflow.includes(`          RUN_${suite.toUpperCase()}: \${{ needs.changes.outputs.${suite} }}`));
  assert.ok(workflow.includes(`          RESULT_${suite.toUpperCase()}: \${{ needs.${suite}.result }}`));
  return [suite, output[1]];
}));
assert.ok(workflow.includes(`    needs: [changes, ${workflowJobs.join(", ")}]`));
for (const [job, suite] of Object.entries(extraJobs)) {
  assert.ok(jobBlock(job).includes(`    if: needs.changes.outputs.${suite} == 'true'`));
  assert.ok(workflow.includes(`          RESULT_${job.toUpperCase()}: \${{ needs.${job}.result }}`));
}

test("the workflow runs and combines all Python groups and isolates Blue-Green", () => {
  assert.ok(jobBlock("python_tests").includes("group: [app, deploy, backup]"));
  assert.ok(jobBlock("python_tests").includes('bash scripts/ci/test-group.sh "${{ matrix.group }}"'));
  assert.ok(jobBlock("python_tests").includes("if-no-files-found: error"));
  assert.ok(jobBlock("python_tests").includes("python scripts/ci/check-test-groups.py python"));
  assert.ok(jobBlock("package").includes("python scripts/ci/check-test-groups.py package"));
  assert.ok(jobBlock("python").includes("needs: [changes, python_tests]"));
  assert.ok(jobBlock("python").includes("bash scripts/ci/combine-coverage.sh"));
  assert.ok(jobBlock("package").includes("bash scripts/ci/test-group.sh package"));
  assert.ok(jobBlock("bluegreen").includes("bash scripts/ci/test-group.sh switch"));
  for (const name of ["bluegreen", "package"]) assert.ok(jobBlock(name).includes("needs: changes"));
});

function jobsFor(files, event = "pull_request") {
  const groups = changed(filters, files);
  const outputs = Object.fromEntries(Object.entries(groups).map(([name, value]) => [name, String(value)]));
  return suites.filter((suite) => runInNewContext(selectors[suite], {
    github: { event_name: event },
    steps: { filter: { outputs } },
  }));
}

function deploymentFor(files) {
  return changed(filters, files).deployment;
}

const hostScriptsAndUnits = [
  "scripts/backup-offsite.sh",
  "scripts/ci-deploy.sh",
  "scripts/generate-local-certs.sh",
  "scripts/issue-letsencrypt-cert.sh",
  "scripts/prod-bootstrap.sh",
  "scripts/renew-letsencrypt-cert.sh",
  "scripts/topsbottg-backup.service.in",
  "scripts/topsbottg-backup.timer",
  "scripts/topsbottg-backup-check.service.in",
  "scripts/topsbottg-backup-check.timer",
  "scripts/topsbottg-backup-offsite.service.in",
  "scripts/topsbottg-backup-offsite.timer",
];

const skillFiles = [
  ".agents/skills/topsbot-ci/SKILL.md",
  ".agents/skills/topsbot-ci/LICENSE.txt",
  ".agents/skills/topsbot-ci/NOTICE.txt",
];

const cases = [
  { files: ["README.md", "docs/ci.md"], expected: ["docs"], deployment: false },
  { files: ["frontend/README.md"], expected: ["docs"], deployment: false },
  { files: ["AGENTS.md"], expected: ["docs"], deployment: false },
  { files: ["docs/diagrams/architecture.svg"], expected: ["docs"], deployment: false },
  { files: [".agents/skills/topsbot-ci/NOTICE.txt"], expected: ["docs"], deployment: false },
  { files: skillFiles, expected: ["docs"], deployment: false },
  { files: ["AGENTS.md", "docs/ci.md", ...skillFiles], expected: ["docs"], deployment: false },
  { files: ["frontend/styles.css"], expected: ["lint", "browser", "package"], deployment: true },
  { files: ["src/topsbottg/services.py"], expected: ["lint", "python", "postgres", "package"], deployment: true },
  { files: ["src/topsbottg/models.py"], expected: ["lint", "python", "postgres", "migrations", "package"], deployment: true },
  { files: ["migrations/versions/0011_new_table.py"], expected: ["lint", "python", "postgres", "migrations", "package"], deployment: true },
  { files: ["tests/browser/frontend.test.mjs"], expected: ["lint", "browser"], deployment: false },
  { files: ["tests/browser/nginx-csp.mjs"], expected: ["lint", "browser", "package"], deployment: false },
  { files: ["tests/js/message-limit.test.mjs"], expected: ["lint"], deployment: false },
  { files: ["nginx/templates/default.conf.template"], expected: ["python", "package"], deployment: true },
  { files: ["README.md", "frontend/styles.css"], expected: ["lint", "browser", "package", "docs"], deployment: true },
  { files: [".github/workflows/ci.yml"], expected: suites, deployment: false },
  { files: [".github/ci-paths.yml"], expected: suites, deployment: false },
  { files: ["scripts/ci/check-results.mjs"], expected: suites, deployment: false },
  { files: ["scripts/ci/check-docs.mjs"], expected: suites, deployment: false },
  { files: ["scripts/ci/nginx_test_upstream.py"], expected: suites, deployment: false },
  ...["deploy-production.sh", "deploy-state.py", "deploy-bluegreen.py"].map((file) => ({
    files: [`scripts/${file}`], expected: ["lint", "python", "package"], deployment: true,
  })),
  { files: ["docker-compose.bluegreen.yml"], expected: suites, deployment: true },
  { files: ["tests/test_bluegreen_deploy.py"], expected: ["lint", "python", "package"], deployment: false },
  { files: ["tests/test_deploy_script.py"], expected: ["lint", "python", "package"], deployment: false },
  { files: ["tests/conftest.py"], expected: ["lint", "python", "postgres", "package"], deployment: false },
  ...hostScriptsAndUnits.map((file) => ({ files: [file], expected: ["lint", "python"], deployment: true })),
  { files: ["scripts/backup-archive.sh"], expected: ["lint", "python", "postgres", "package"], deployment: true },
  { files: ["scripts/backup.sh"], expected: ["lint", "python", "postgres", "package"], deployment: true },
  { files: ["scripts/check_nginx_mime.py"], expected: ["lint", "python", "package"], deployment: true },
  { files: ["uv.lock"], expected: suites, deployment: true },
  { files: ["package.json"], expected: suites, deployment: false },
  { files: ["package-lock.json"], expected: suites, deployment: false },
  { files: [".gitignore"], expected: suites, deployment: false },
  { files: ["LICENSE"], expected: suites, deployment: false },
  { files: ["pyproject.toml"], expected: suites, deployment: true },
  { files: ["Dockerfile"], expected: ["package"], deployment: true },
  { files: ["docker-compose.yml"], expected: ["python", "package"], deployment: true },
  { files: ["new-component/handler.ts"], expected: suites, deployment: true },
  { files: [".env.example"], expected: ["python", "package"], deployment: false },
  { files: [".env.example", "tests/browser/nginx-csp.mjs"], expected: ["lint", "python", "browser", "package"], deployment: false },
  { files: ["AGENTS.md", ...skillFiles, "scripts/backup.sh"], expected: ["lint", "python", "postgres", "package", "docs"], deployment: true },
  { files: ["package-lock.json", "docker-compose.yml"], expected: suites, deployment: true },
  { files: ["docs/ci.md", "scripts/deploy-production.sh", "tests/browser/nginx-csp.mjs"], expected: ["lint", "python", "browser", "package", "docs"], deployment: true },
  { files: ["AGENTS.md", "new-component/handler.ts"], expected: suites, deployment: true },
];

for (const { files, expected, deployment } of cases) {
  test(`selective CI and deployment paths: ${files.join(", ")}`, () => {
    const jobs = jobsFor(files);
    const deploy = deploymentFor(files);
    assert.deepEqual(jobs, expected);
    assert.equal(deploy, deployment);

    const required = Object.fromEntries(suites.map((suite) => [suite, String(jobs.includes(suite))]));
    const results = Object.fromEntries(workflowJobs.map((job) =>
      [job, jobs.includes(extraJobs[job] ?? job) ? "success" : "skipped"]));
    const deploymentResult = { eventName: "pull_request", filterResult: String(deploy), output: String(deploy) };
    assert.deepEqual(verifyResults("success", required, results, deploymentResult), []);
    for (const suite of workflowJobs.filter((job) => results[job] === "success")) {
      assert.deepEqual(
        verifyResults("success", required, { ...results, [suite]: "skipped" }, deploymentResult),
        [`${suite}: selected=true, expected=success, actual=skipped`],
      );
    }
  });
}

test("deployment group matches the declared independent policy", () => {
  assert.deepEqual(filters.deployment, [
    "**",
    "!.agents/**",
    "!AGENTS.md",
    "!docs/**",
    "!**/*.md",
    "!tests/**",
    "!.github/**",
    "!scripts/ci/**",
    "!.env.example",
    "!.gitignore",
    "!LICENSE",
    "!package.json",
    "!package-lock.json",
  ]);
});

test("one eligible path triggers deployment in a mixed change", () => {
  assert.equal(deploymentFor(["docs/ci.md", "src/topsbottg/services.py"]), true);
  assert.equal(deploymentFor(["tests/js/ci-paths.test.mjs", "frontend/app.js"]), true);
});

test("new unclassified code paths trigger the full suite and deployment", () => {
  const files = ["services/worker.py"];
  assert.deepEqual(jobsFor(files), suites);
  assert.equal(deploymentFor(files), true);
});

test("manual dispatch selects every suite without changed files", () => {
  assert.deepEqual(jobsFor([], "workflow_dispatch"), suites);
});
