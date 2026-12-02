# Controlled NEPSE feature-preparation runbook

## When to run

Use the **NEPSE automated market scan** workflow in GitHub Actions with the manual **Run workflow** action. Leave the ordinary rolling market-data import enabled and set:

- `prepare_features`: `true`
- `feature_start_date`: `2022-01-01` (the default)

Leave `full_history` false unless the market-price archive itself needs its separately audited full-history maintenance import. The feature-preparation pass works from the existing Neon price archive.

## What the workflow does

1. Refreshes the bounded recent market-data window and verifies the source catalogue against the imported ordinary-share universe.
2. On the first feature batch, calculates and persists point-in-time trust for the latest available price bar of each active ordinary share. This establishes the global data-quality state before feature work.
3. Processes active ordinary shares in bounded five-symbol batches through the OIDC-protected API endpoint `POST /research/automation/features`.
4. Stores feature-preparation audit rows in `automation_runs`, including the workflow run ID, batch offset, processed dates, trust evaluations, inserted feature rows and errors.
5. Continues with the full-universe AI signal scan and forward-outcome refresh only after feature preparation completes.

The endpoint uses the existing feature service and its data-quality checks. It does not fabricate missing indicators or bypass SAFE_MODE.

## SAFE_MODE behavior

If latest-session trust leaves the system in `SAFE_MODE`, feature preparation stops after the first warm-up batch with HTTP 409. The trust diagnostics remain recorded, but feature generation stays blocked. Review the data-quality history and market-data provenance before retrying; do not weaken the 0.7 trust threshold to force a backtest.

## Verification after a successful run

- Check `GET /research/automation/history?limit=100` for successful `feature_preparation` runs and full batch coverage.
- Check `GET /research/automation/overview` for market-data freshness, trust and automation state.
- Check the strategy backtest readiness endpoint for the requested strategy/date range. A backtest must remain blocked until its market, benchmark, feature-coverage and trust checks pass.

## Research boundary

The platform remains advisory and research-only. Feature preparation, BUY/SELL trigger recording and forward testing do not place exchange orders. Backtest and forward-test results are historical research evidence, not a guarantee of future returns.
