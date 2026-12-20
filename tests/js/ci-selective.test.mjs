import assert from "node:assert/strict";
import { runInNewContext } from "node:vm";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { suites, verifyResults } from "../../scripts/ci/check-results.mjs";

function policy(enabled) {
  const selected = new Set(enabled);
  const required = Object.fromEntries(suites.map((name) =>
    [name, selected.has(name) ? "true" : "false"]));
  const results = Object.fromEntries(suites.map((name) =>
    [name, selected.has(name) ? "success" : "skipped"]));
  results.python_tests = results.python;
  results.bluegreen = results.package;
  return { required, results };
}

function verify(enabled, deployment = {
  eventName: "push", filterResult: "false", output: "false",
}) {
  const { required, results } = policy(enabled);
  return verifyResults("success", required, results, deployment);
}

const scenarios = {
  "documentation only: skip all expensive checks": {
    enabled: ["docs"], deployment: { eventName: "push", filterResult: "false", output: "false" },
  },
  "frontend only: lint, browser and Nginx/Docker without PostgreSQL": {
    enabled: ["lint", "browser", "package"], deployment: { eventName: "push", filterResult: "true", output: "true" },
  },
  "backend only: Python, PostgreSQL, lint and package": {
    enabled: ["lint", "python", "postgres", "package"], deployment: { eventName: "push", filterResult: "true", output: "true" },
  },
  "migration change: full database path without browser": {
    enabled: ["lint", "python", "postgres", "migrations", "package"], deployment: { eventName: "push", filterResult: "true", output: "true" },
  },
  "manual deployment: require every suite": {
    enabled: suites, deployment: { eventName: "workflow_dispatch", filterResult: "", output: "true" },
  },
  "unknown file: fail-safe full suite and deployment": {
    enabled: suites, deployment: { eventName: "push", filterResult: "true", output: "true" },
  },
};

for (const [name, { enabled, deployment }] of Object.entries(scenarios)) {
  test(name, () => {
    assert.deepEqual(verify(enabled, deployment), []);
  });
}

test("a required job is never allowed to be skipped", () => {
  const { required, results } = policy(["python", "postgres"]);
  results.postgres = "skipped";
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "false", output: "false",
  }).join(" "), /postgres:.*expected=success/u);
});

test("a failing or cancelled job is never accepted as an intentional skip", () => {
  const { required, results } = policy([]);
  results.browser = "failure";
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "false", output: "false",
  }).join(" "), /browser:.*expected=skipped/u);
  results.browser = "cancelled";
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "false", output: "false",
  }).join(" "), /browser:.*expected=skipped/u);
});

test("missing or invalid CI selection output fails closed", () => {
  const { required, results } = policy([]);
  assert.match(verifyResults("failure", required, results, {
    eventName: "push", filterResult: "false", output: "false",
  }).join(" "), /Change detection must succeed/u);
  required.python = "";
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "false", output: "false",
  }).join(" "), /invalid or missing selection/u);
});

test("missing or invalid deployment filter/output fails closed", () => {
  const { required, results } = policy([]);
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "", output: "false",
  }).join(" "), /deployment filter: invalid or missing/u);
  assert.match(verifyResults("success", required, results, {
    eventName: "pull_request", filterResult: "maybe", output: "false",
  }).join(" "), /deployment filter: invalid or missing/u);
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "true", output: "",
  }).join(" "), /deployment: invalid or missing output/u);
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "true", output: "false",
  }).join(" "), /deployment output does not match filter result/u);
});

test("manual workflow dispatch requires deployment=true even without a filter run", () => {
  const { required, results } = policy(suites);
  assert.deepEqual(verifyResults("success", required, results, {
    eventName: "workflow_dispatch", filterResult: "", output: "true",
  }), []);
  assert.match(verifyResults("success", required, results, {
    eventName: "workflow_dispatch", filterResult: "", output: "false",
  }).join(" "), /workflow_dispatch must enable deployment/u);
});

test("deploy gate evaluates the workflow's actual expression and rejects unsafe cases", async () => {
  const workflow = await readFile(
    new URL("../../.github/workflows/ci.yml", import.meta.url), "utf8",
  );
  assert.match(workflow, /needs: \[checks, changes\]/u);
  assert.match(workflow, /deployment_filter: \$\{\{ steps\.filter\.outputs\.deployment \}\}/u);
  assert.match(workflow, /deployment: \$\{\{ github\.event_name == 'workflow_dispatch' \|\| steps\.filter\.outputs\.deployment == 'true' \}\}/u);
  assert.match(workflow, /DEPLOYMENT_FILTER: \$\{\{ needs\.changes\.outputs\.deployment_filter \}\}/u);
  assert.match(workflow, /DEPLOYMENT_OUTPUT: \$\{\{ needs\.changes\.outputs\.deployment \}\}/u);

  const match = /^\s{2}deploy:\r?\n[\s\S]*?^\s{4}if: >-\r?\n([\s\S]*?)^\s{4}runs-on:/mu.exec(workflow);
  assert.ok(match, "Deploy job must expose a block-scalar if condition");
  const expression = match[1].split(/\r?\n/u).map((line) => line.trim()).filter(Boolean).join(" ")
    .replace(/^\$\{\{\s*/u, "").replace(/\s*\}\}$/u, "");
  assert.doesNotMatch(expression, /needs\.changes\.outputs\.(?:lint|python|postgres|browser|migrations|package)/u);

  function shouldDeploy(input) {
    return runInNewContext(expression, {
      cancelled: () => input.cancelled,
      needs: {
        checks: { result: input.checks },
        changes: { outputs: { deployment: input.deployment } },
      },
      github: { event_name: input.eventName, ref: input.ref },
    });
  }

  const base = { cancelled: false, checks: "success", eventName: "push", ref: "refs/heads/main", deployment: "true" };
  const cases = [
    { name: "runtime push to main", input: base, expected: true },
    { name: "documentation-only push", input: { ...base, deployment: "false" }, expected: false },
    { name: "manual release on main", input: { ...base, eventName: "workflow_dispatch", deployment: "true" }, expected: true },
    { name: "manual release on non-main", input: { ...base, eventName: "workflow_dispatch", ref: "refs/heads/feature", deployment: "true" }, expected: false },
    { name: "pull request", input: { ...base, eventName: "pull_request" }, expected: false },
    { name: "push to non-main", input: { ...base, ref: "refs/heads/feature" }, expected: false },
    { name: "failed checks", input: { ...base, checks: "failure" }, expected: false },
    { name: "cancelled workflow", input: { ...base, cancelled: true }, expected: false },
    { name: "skipped checks", input: { ...base, checks: "skipped" }, expected: false },
  ];
  for (const { name, input, expected } of cases) {
    assert.equal(shouldDeploy(input), expected, name);
  }
});

test("all previously selected jobs remain required in a mixed change", () => {
  const { required, results } = policy(["lint", "python", "postgres", "browser", "package", "docs"]);
  results.python = "failure";
  assert.match(verifyResults("success", required, results, {
    eventName: "push", filterResult: "true", output: "true",
  }).join(" "), /python:.*actual=failure/u);
});

test("checks requires documentation success only when it is selected", () => {
  const deployment = { eventName: "push", filterResult: "false", output: "false" };
  for (const [selected, expected] of [["true", "success"], ["false", "skipped"]]) {
    const { required, results } = policy(selected === "true" ? ["docs"] : []);
    for (const result of ["success", "skipped", "failure", "cancelled"]) {
      assert.deepEqual(
        verifyResults("success", required, { ...results, docs: result }, deployment),
        result === expected ? [] : [`docs: selected=${selected}, expected=${expected}, actual=${result}`],
      );
    }
    assert.deepEqual(verifyResults("success", { ...required, docs: "" }, results, deployment),
      ["docs: invalid or missing selection flag (missing)"]);
  }
});

test("every parallel job must follow its suite selection", () => {
  const deployment = { eventName: "pull_request", filterResult: "false", output: "false" };
  for (const [job, parent] of [["python_tests", "python"], ["bluegreen", "package"]]) {
    for (const selected of [true, false]) {
      const { required, results } = policy(selected ? [parent] : []);
      const expected = selected ? "success" : "skipped";
      for (const result of ["success", "skipped", "failure", "cancelled", undefined]) {
        const errors = verifyResults("success", required, { ...results, [job]: result }, deployment);
        assert.deepEqual(errors, result === expected ? [] :
          [`${job}: selected=${selected}, expected=${expected}, actual=${result || "missing"}`]);
      }
    }
  }
});
