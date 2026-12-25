# Release Checklist

The `Release` workflow checks builds, tests, contracts, image scans, signatures and SBOMs. This
list is for what it cannot decide. How to release: [releasing.md](releasing.md).

## Before the tag

- [ ] The nightly live-model evaluation (`evals-live.yml`) ran on this commit or a recent one:
      no safety violation, and accuracy not below the last release's.
- [ ] Contract changes are backward compatible, or the CLI and web app of the previous version
      were considered.
- [ ] Each new database migration leaves the previous version working, so a rollback is possible.
- [ ] Threat model, runbook and STATUS.md match what changed.

## Before the first deployment of an environment

- [ ] The signing key was made for this environment; the private key is in the platform's Secret only.
- [ ] The policy file was reviewed: who may write, who approves, who publishes APIs.
- [ ] `writeEnvironments` and `apiPaths` were set on purpose. Production writes need a sign-off.
- [ ] The gateway client may do no more than the copilot needs.
- [ ] Development sign-in and the sandbox are off (`auth.local`, `sandbox.enabled`).
- [ ] PostgreSQL has backups, and a restore was tried.
- [ ] Alerts reach somebody, and that person has read the runbook.
- [ ] The network limits what the agent can reach: gateway, model server, database, collector.
- [ ] One write was proposed, approved by a second person, and found in the audit trail.
