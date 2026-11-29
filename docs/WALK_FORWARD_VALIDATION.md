# Expanding walk-forward validation

## Purpose

The endpoint and dashboard evaluate the fixed `sector-stock-score-v1` research rules over sequential out-of-sample windows. This is a time-ordered walk-forward event study, not a trained or retrained machine-learning model and not a capital-constrained portfolio backtest.

## How the evaluation works

- The first 40–70% of the available history is the initial indicator/development history (50% by default, with at least 200 observations).
- The remaining observations are divided into 3–5 sequential, non-overlapping test folds (3 by default).
- Each later fold has access to a longer historical information set. The score weights and thresholds remain frozen throughout the evaluation.
- Signals are derived only after the completed daily bar. BUY entry is the next recorded session open; outcomes are measured at 5, 10 and 20 recorded sessions.
- A maximum 20-session outcome buffer is reserved beyond the final signal date so test events have the required future prices.
- Same-stock, same-direction trigger spacing is carried across fold boundaries to prevent overlapping outcome windows.
- A price discontinuity over the existing 15% review threshold resets clean stock history using only data available as of that signal date. A future discontinuity therefore cannot erase or change an earlier fold's signal.
- BUY outcomes use the shared `nepal_equity_costs_v1` fee model at the actual BUY and SELL dates. Each event targets NPR 100,000 reference notional, floors to whole shares using the slippage-adjusted next-session open, and applies the dated broker commission, SEBON share fee and DP transfer fee to both transfers. Five basis points of slippage is applied per side. NEPSE benchmark returns are matched to stock entry/exit dates. SELL results describe potential exits of existing long holdings and are not short returns.

## API

Authenticated POST endpoint:

`POST /research/validation/universe/walk-forward/runs`

Query parameters:

| Parameter | Default | Allowed |
|---|---:|---:|
| `limit` | 20 | 1–50 |
| `offset` | 0 | 0–500 |
| `min_samples` | 5 | 1–50 |
| `folds` | 3 | 3–5 |
| `initial_train_fraction` | 0.50 | 0.40–0.70 |
| `sector` | none | Exact sector name, optional |

Runs are saved to the existing `research_validation_runs` table and appear in the authenticated saved-validation history. No new database table or migration is required.

## Ranking and interpretation

A symbol is rank-eligible only when all requested folds complete, it has at least the configured total number of 20-session BUY samples, it has the same minimum number of matched NEPSE samples, and usable 20-session events occur in at least two distinct test folds. Ranking is by aggregate mean 20-session net BUY excess return versus the matched NEPSE index. A positive-excess-fold count is displayed separately so a strong single fold cannot hide inconsistent results.

Reported metrics include sample counts, win rate, mean gross and net BUY return, mean entry/exit/round-trip fees, fee drag, median net BUY return, dispersion, profit factor, matched benchmark return, mean excess return and SELL-after-signal holding movement. Pending or missing observations are not converted to zero returns.

## Limitations

The current active ordinary-share universe does not remove delisted-security survivorship bias. Stored OHLCV is not corporate-action adjusted. The fee model is effective-dated from 25 April 2011, excludes capital-gains tax and cannot replace broker-specific contract notes or actual settlement charges. The fixed NPR 100,000 reference size does not model liquidity, participation rate, market impact or partial fills; price limits and suspensions are also not simulated. The event study does not model concurrent positions, cash constraints, position sizing, partial fills, stop/target execution or a portfolio equity curve. It cannot establish future profitability or a guaranteed win rate.

A walk-forward result is evidence about historical rule behavior—not an order, a probability of profit, or a recommendation to buy or sell. Run different symbol offsets to cover the full universe; the API intentionally limits each run to 50 symbols to control compute usage.
