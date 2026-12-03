import { defineRailway, github, project, service } from "railway/iac";

// Only the two app services are managed from code. Postgres, Redis and the
// volumes stay as they are in the dashboard: the SDK's postgres() helper
// would switch the database image to Postgres 18.
//
// Railway does not read this file on deploy. To change the services:
// railway login, railway link (project + environment), npm install, then
// railway config plan and railway config apply (see docs/deploy-checklist.md).
// Applied to staging on 2026-12-03 with healthcheck "/health" (the code
// there had no /health/ready yet); apply again once this branch is live.
export const partial = "app";

export default defineRailway(() => {
  const repo = github("rmupfumira/classup", { branch: "staging", checkSuites: false });

  // Website: migrations (under an advisory lock) + super admin + uvicorn.
  const web = service("classup", {
    source: repo,
    start: "python scripts/startup.py",
    healthcheck: "/health/ready", // 503 while Postgres/Redis do not answer
    healthcheckTimeout: 30,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "us-west2": 1 },
  });

  // Background worker: arq (scheduled + queued jobs). No HTTP, so no
  // healthcheck; no migrations.
  const worker = service("classup-worker", {
    source: repo,
    start: "python scripts/startup.py worker",
    deploy: { restartPolicyType: "ALWAYS" },
    replicas: { "us-west2": 1 },
  });

  return project("classup", {
    variables: { managed: false },
    resources: [web, worker],
  });
});
