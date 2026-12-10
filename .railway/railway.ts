import { defineRailway, github, project, service } from "railway/iac";

// Only the two app services are managed from code. Postgres, Redis and the
// volumes stay as they are in the dashboard: the SDK's postgres() helper
// would switch the database image to Postgres 18.
//
// Railway does not read this file on deploy. To change the services:
// railway login, railway link (project + environment), npm install, then
// railway config plan and railway config apply (see docs/deploy-checklist.md).
// Applied to staging on 2026-12-03 (healthcheck /health/ready, 120 s:
// 30 s failed the first deploy of this branch before migrations finished).
// Region: EU West (Amsterdam), the closest Railway region to Southern
// Africa (about half the round trip of us-west2). Staging moved on
// 2026-12-10 together with its Postgres and Redis (dashboard); keep the
// database services in the same region as these two, or every query
// crosses the Atlantic. Railway hosts staging only: the Railway
// production environment was deleted on 2026-12-10 (no live schools);
// production is moving to Azure.
export const partial = "app";

export default defineRailway(() => {
  const repo = github("rmupfumira/classup", { branch: "staging", checkSuites: false });

  // Website: migrations (under an advisory lock) + super admin + uvicorn.
  const web = service("classup", {
    source: repo,
    start: "python scripts/startup.py",
    healthcheck: "/health/ready", // 503 while Postgres/Redis do not answer
    healthcheckTimeout: 120, // migrations + super admin run before uvicorn listens
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 3 },
    replicas: { "europe-west4-drams3a": 1 },
  });

  // Background worker: arq (scheduled + queued jobs). No HTTP, so no
  // healthcheck; no migrations.
  const worker = service("classup-worker", {
    source: repo,
    start: "python scripts/startup.py worker",
    deploy: { restartPolicyType: "ALWAYS" },
    replicas: { "europe-west4-drams3a": 1 },
  });

  return project("classup", {
    variables: { managed: false },
    resources: [web, worker],
  });
});
