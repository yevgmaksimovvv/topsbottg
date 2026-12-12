import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { posix as path } from "node:path";
import { test } from "node:test";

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
const suites = ["lint", "python", "postgres", "browser", "migrations", "package"];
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

function jobsFor(files) {
  const groups = changed(filters, files);
  if (groups.full || groups.unclassified) return suites;
  return suites.filter((suite) => groups[suite]);
}

function deploymentFor(files) {
  return changed(filters, files).deployment;
}

const cases = [
  { files: ["README.md", "docs/ci.md"], expected: [], deployment: false },
  { files: ["frontend/README.md"], expected: [], deployment: false },
  { files: ["frontend/styles.css"], expected: ["lint", "browser", "package"], deployment: true },
  { files: ["src/topsbottg/services.py"], expected: ["lint", "python", "postgres", "package"], deployment: true },
  { files: ["src/topsbottg/models.py"], expected: ["lint", "python", "postgres", "migrations", "package"], deployment: true },
  { files: ["migrations/versions/0011_new_table.py"], expected: ["lint", "python", "postgres", "migrations", "package"], deployment: true },
  { files: ["tests/browser/frontend.test.mjs"], expected: ["lint", "browser"], deployment: false },
  { files: ["tests/js/message-limit.test.mjs"], expected: ["lint"], deployment: false },
  { files: ["nginx/templates/default.conf.template"], expected: ["package"], deployment: true },
  { files: ["README.md", "frontend/styles.css"], expected: ["lint", "browser", "package"], deployment: true },
  { files: [".github/workflows/ci.yml"], expected: suites, deployment: false },
  { files: [".github/ci-paths.yml"], expected: suites, deployment: false },
  { files: ["scripts/ci/check-results.mjs"], expected: suites, deployment: false },
  { files: ["scripts/ci-deploy.sh"], expected: ["lint", "package"], deployment: true },
  { files: ["scripts/deploy-production.sh"], expected: ["lint", "package"], deployment: true },
  { files: ["uv.lock"], expected: suites, deployment: true },
  { files: ["package.json"], expected: suites, deployment: true },
  { files: ["pyproject.toml"], expected: suites, deployment: true },
  { files: ["Dockerfile"], expected: ["package"], deployment: true },
  { files: ["docker-compose.yml"], expected: ["package"], deployment: true },
  { files: ["new-component/handler.ts"], expected: suites, deployment: true },
  { files: [".env.example"], expected: suites, deployment: true },
];

for (const { files, expected, deployment } of cases) {
  test(`selective CI and deployment paths: ${files.join(", ")}`, () => {
    assert.deepEqual(jobsFor(files), expected);
    assert.equal(deploymentFor(files), deployment);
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
  ]);
});

test("agent instructions and skill license files retain full CI without deployment", () => {
  const files = [
    "AGENTS.md",
    ".agents/skills/topsbot-ci/SKILL.md",
    ".agents/skills/topsbot-ci/LICENSE.txt",
    ".agents/skills/topsbot-ci/NOTICE.txt",
  ];
  assert.deepEqual(jobsFor(files), suites);
  assert.equal(deploymentFor(files), false);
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
