// The stable 'checks' job must reject silently skipped mandatory suites.
// GitHub itself treats a conditionally skipped job as successful for branch protection.
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const suites = ["lint", "python", "postgres", "browser", "migrations", "package", "docs"];

// Separate runner jobs inherit the selection of their parent suite.
export const extraJobs = { python_tests: "python", bluegreen: "package" };
export const jobs = [...suites, ...Object.keys(extraJobs)];

export function verifyResults(changeDetection, required, results, deployment) {
  const problems = [];
  if (changeDetection !== "success") {
    problems.push(`Change detection must succeed (got: ${changeDetection || "missing"})`);
  }
  for (const suite of jobs) {
    const selected = required[extraJobs[suite] ?? suite];
    const actual = results[suite];
    if (selected !== "true" && selected !== "false") {
      problems.push(`${suite}: invalid or missing selection flag (${selected || "missing"})`);
      continue;
    }
    const expected = selected === "true" ? "success" : "skipped";
    if (actual !== expected) {
      problems.push(`${suite}: selected=${selected}, expected=${expected}, actual=${actual || "missing"}`);
    }
  }

  const { eventName, filterResult, output } = deployment ?? {};
  if (eventName === "workflow_dispatch") {
    if (output !== "true") {
      problems.push(`workflow_dispatch must enable deployment (got: ${output || "missing"})`);
    }
  } else if (eventName === "push" || eventName === "pull_request") {
    if (filterResult !== "true" && filterResult !== "false") {
      problems.push(`deployment filter: invalid or missing selection flag (${filterResult || "missing"})`);
    }
    if (output !== "true" && output !== "false") {
      problems.push(`deployment: invalid or missing output (${output || "missing"})`);
    } else if (filterResult === "true" || filterResult === "false") {
      if (output !== filterResult) {
        problems.push(`deployment output does not match filter result (filter=${filterResult}, output=${output})`);
      }
    }
  } else {
    problems.push(`Unsupported or missing workflow event (${eventName || "missing"})`);
  }
  return problems;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const required = Object.fromEntries(suites.map((name) =>
    [name, process.env[`RUN_${name.toUpperCase()}`]]));
  const results = Object.fromEntries(jobs.map((name) =>
    [name, process.env[`RESULT_${name.toUpperCase()}`]]));
  const deployment = {
    eventName: process.env.EVENT_NAME,
    filterResult: process.env.DEPLOYMENT_FILTER,
    output: process.env.DEPLOYMENT_OUTPUT,
  };
  const errors = verifyResults(process.env.CHANGES_RESULT, required, results, deployment);
  for (const suite of jobs) {
    console.log(`${suite}: required=${required[extraJobs[suite] ?? suite]}, result=${results[suite]}`);
  }
  console.log(`deployment: event=${deployment.eventName}, filter=${deployment.filterResult || "not-run"}, output=${deployment.output || "missing"}`);
  if (errors.length) {
    for (const error of errors) console.error(`::error::${error}`);
    process.exitCode = 1;
  } else {
    console.log("All selected checks passed; irrelevant jobs were intentionally skipped.");
  }
}
