# Backtest readiness gate

## Purpose

The historical backtest engine consumes stored daily features and applies the platform's global data-quality gate. A large raw price table alone is not sufficient to support a backtest. This preflight prevents an empty or globally unsafe run from being saved as if it were a meaningful simulation.

## API

`GET /strategies/backtests/readiness?strategy_id={id}&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD`

The response is read-only and includes:

- observed NEPSE benchmark session count in the requested period;
- the same latest-per-stock trust coverage used to derive global NORMAL / DEGRADED / SAFE_MODE status;
- price observations and persisted feature dates per strategy symbol;
- feature coverage percentage and symbol-level blockers.

The current minimum persisted feature coverage is 70% of a symbol's observed price dates inside the requested period. Coverage is computed over distinct dates, so multiple feature versions for the same date do not inflate the percentage.

## Fail-closed backtest behavior

The backtest service runs this check before inserting a Backtest record. A run is rejected when the benchmark has no sessions, global data-quality mode is SAFE_MODE, a strategy symbol has no price history, or a symbol's feature coverage is below the minimum. DEGRADED mode is reported as a warning; the existing date-level quality gate still decides which individual observations can be used.

The gate does not generate or repair data. It does not backfill features, create trust records, write system-mode history or persist a backtest. This separation keeps readiness diagnostics safe and lets a separate controlled data-preparation workflow build the historical inputs.

## Why this is needed

The engine reads precomputed features by exact symbol/date and skips unsafe observations. Without persisted features, no technical entry rules can evaluate. If global trust coverage is absent, the data-quality gate enters SAFE_MODE. Saving a backtest without checking those inputs risks creating a misleading empty run.

## Interpretation

A READY status means the minimum input coverage checks passed; it does not guarantee that a strategy will place trades, produce positive returns, or achieve a specific success rate. Results remain subject to fee, liquidity, execution, survivorship, corporate-action and data-quality limitations.
