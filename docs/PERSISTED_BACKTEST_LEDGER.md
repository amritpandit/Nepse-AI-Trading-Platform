# Persisted Backtest Ledger and P&L Reconciliation

The saved scalar backtest is the source of truth for historical executions. Each run already persists:
- executed BUY and SELL fills in `trades`;
- daily cash, equity and holdings snapshots in `portfolio_snapshots`;
- the original run configuration, detailed fill metadata and performance metrics in the `backtests.metrics` JSON document.

The read-only ledger API reconstructs an inspectable accounting view from those records. It does not rerun a strategy, create new trades, or modify historical records.

## API

### List saved runs

`GET /strategies/backtests/history?limit=50&offset=0`

Returns saved backtests newest first with strategy name/version, date range, final equity, net profit, return, drawdown and fill count.

### Read a saved run's ledger

`GET /strategies/backtests/{backtest_id}/ledger?limit=500&offset=0&snapshot_limit=500`

Returns:
- `fills`: persisted execution rows with side, shares, execution price, notional, total cost, fill rate and fee details when present in the immutable saved run metadata;
- `closed_lots`: chronological FIFO-matched slices, including entry/exit fill IDs, matched quantity, prices, allocated entry/exit fees, gross/net P&L and return;
- `open_lots`: remaining BUY inventory with original fill, remaining entry fees, latest saved mark, market value and gross/net unrealized P&L;
- `symbol_attribution`: closed-lot results and remaining inventory grouped by symbol;
- `daily_attribution`: daily realized P&L plus the change in fee-adjusted unrealized P&L, compared with the actual change in saved portfolio equity.

Fills and closed lots use the same `limit`/`offset` page. Daily attribution returns the latest `snapshot_limit` rows. Summary counts and truncation flags are included so partial pages are not mistaken for complete histories.

## Accounting rules

1. BUY fills create inventory lots. SELL fills consume the oldest open lots for that symbol first (FIFO).
2. Partial SELL fills close only the matched share count; any remaining BUY quantity stays open.
3. Entry fees are allocated per share from the BUY fill. Exit fees are allocated pro rata across the SELL fill's executed quantity.
4. Closed-lot net P&L is:
   `(exit price - entry price) × matched shares - allocated entry fee - allocated exit fee`.
5. Open-lot net unrealized P&L is:
   `(latest saved mark - entry price) × remaining shares - remaining allocated entry fee`.
6. For each snapshot date, attributed net P&L is the net realized P&L closed on that date plus the change in open-inventory net unrealized P&L since the prior snapshot.
7. The reconciliation difference is the actual saved equity change less attributed net P&L. A session is labelled balanced when the absolute difference is no more than NPR 0.05. Other sessions are flagged for review; the API does not hide or silently plug a difference.

An unmatched SELL quantity is returned explicitly instead of inventing a cost basis. Historical runs whose fee breakdown is absent still use the persisted total `transaction_cost`; individual broker/SEBON/DP components remain null when they were not saved. When detailed fill metadata exists in the immutable run JSON, it is used at its original precision rather than the four-decimal compatibility copy in the relational column.

## Data and operational safety

- No database migration is required. The ledger reads the existing `trades`, `portfolio_snapshots` and `backtests` records.
- Both endpoints are read-only; they do not rerun backtests or alter scan history.
- Legacy runs can return incomplete fee components or a reconciliation status of `review` if historical fills/snapshots are incomplete.
- Capital-gains tax remains excluded unless a separate tax module is introduced and verified.
- This is a research and audit view, not a broker statement or exchange execution record. The simulator does not route orders to NEPSE or a broker.
