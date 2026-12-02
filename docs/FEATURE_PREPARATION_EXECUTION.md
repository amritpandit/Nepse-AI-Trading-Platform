# Historical feature preparation launch

This marker commit asks the existing successful post-deployment smoke-test workflow chain to run the OIDC-protected NEPSE feature-preparation job.

- Historical start date: `2022-01-01`
- Feature batch size: 5 active ordinary shares
- First batch: warm latest-session point-in-time data trust across the eligible ordinary-share universe
- Safety: stop immediately if the platform remains in `SAFE_MODE`; no placeholder feature rows and no bypass of backtest readiness
- Audit: each preparation batch is recorded in `automation_runs`

This is an advisory research preparation job. It does not submit stock exchange orders.

Retry marker: the PostgreSQL DATE binding fix has passed CI and is merged. Re-run the same controlled feature-preparation workflow after the corrected API deployment and smoke test.
