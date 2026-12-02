# Efficient feature and data-trust batch preparation

## Purpose

Historical feature preparation must be repeatable on the free Render service and must not save empty indicators while the global data-quality system is in SAFE_MODE. The batch path now evaluates one trust result for each symbol/date and reuses a single global mode snapshot for the requested batch.

## Execution behavior

- Multi-symbol requests calculate and persist one global system-mode snapshot at the start. That same snapshot is used for every symbol in the request, so results are internally consistent.
- Each symbol/date is quality-evaluated once. The existing trust result is reused to determine feature weight; the code no longer performs a second trust evaluation or recalculates global mode for every bar.
- Trust rows are updated by symbol/date when one already exists, instead of adding a duplicate row for a repeated batch.
- Trust records and quality alerts are staged in the symbol's transaction and checkpointed with the feature batch (one commit per symbol). If a symbol fails, its uncommitted work is rolled back while previously completed symbols remain checkpointed.
- The existing point-in-time trust formula, 0.7 safe threshold and 0.7 degraded-mode weight remain unchanged.

## SAFE_MODE warm-up

When the batch begins in SAFE_MODE, feature generation is skipped. The service persists only authentic quality/trust evaluations for the requested symbol/date range and returns `trust_only_symbols`, `trust_records_evaluated`, `system_mode_at_start` and `feature_generation_skipped`. It does not write null feature rows.

After sufficient symbols have current trust coverage, run the requested feature batch again. The service re-evaluates global mode at the start of that new request; if the mode is NORMAL or DEGRADED, it computes and persists indicators. This two-pass behavior is intentional and avoids turning SAFE_MODE's zero feature weight into misleading rows that could satisfy superficial row-count checks.

## Scope and operational caution

The service still performs a point-in-time quality calculation for every requested daily price bar. This change removes duplicate calculations, repeated global-universe mode scans, and per-bar commits; it is not a claim that a complete 400,000-row historical backfill is instantaneous. Use bounded date ranges and a controlled symbol list. Do not launch an unrestricted all-history backfill on the free service. Once feature coverage exists, verify it through `GET /strategies/backtests/readiness` before creating a saved backtest.
