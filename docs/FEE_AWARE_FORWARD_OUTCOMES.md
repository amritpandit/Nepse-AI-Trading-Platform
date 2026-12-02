# Fee-aware forward signal outcomes

## Purpose

The forward signal ledger reports both the original gross price movement and an illustrative Nepal transaction-cost-aware result. Existing gross fields remain available for compatibility; the new fields are additive.

## BUY methodology

For each 1, 5, 10 and 20 session horizon:

- Entry: next recorded session open, adjusted adversely by 5 basis points for slippage.
- Exit: horizon session close, adjusted adversely by 5 basis points for slippage.
- Position size: the largest whole-share quantity purchasable within an NPR 100,000 reference ticket at the adjusted entry price.
- Cash costs: effective-dated broker commission, SEBON share transaction fee and DP transfer charges on both BUY and SELL.
- Net return: exit proceeds after modeled exit costs divided by entry cash outlay including modeled entry costs, less one.

Each completed BUY result retains `gross_return_pct` and `successful` and adds `net_return_pct`, `net_profit_npr`, fee fields, whole-share quantity, `net_status` and `successful_net`.

## SELL methodology

SELL is an exit/reduce review for an existing long holding, not a short-sale signal. The gross outcome continues to compare the next session open with the horizon close. The net counterfactual compares estimated sale proceeds at the next session open with estimated sale proceeds if the same illustrative whole-share holding were instead sold at the horizon close. Both hypothetical sale prices include 5 bps slippage and both sale transfers include the effective-dated broker, SEBON and DP charges.

The net comparison is not an actual portfolio fill, and it does not imply the user owns the reference quantity. It is a consistent way to quantify the value of an exit review versus remaining exposed through the horizon.

## Shared exclusions and controls

- Reference size is NPR 100,000; quantities are whole shares.
- Fee schedules are taken from the existing effective-dated Nepal equity transaction-cost model.
- Capital-gains tax, dividends and other corporate-action cash flows, market impact, liquidity constraints and broker-specific extras are excluded.
- Historical OHLC values are raw, not corporate-action adjusted. A close-to-close discontinuity above 15% keeps that horizon in `review_required`; it is not included in outcome averages.
- If an effective fee schedule or a valid whole-share quantity is unavailable, the gross outcome remains visible and the net result is explicitly `net_status=unavailable`.
- Scores are evidence points, not probabilities of profit. No success-rate target is guaranteed.

## Persistence and compatibility

Outcomes are stored inside the existing `signals.rule_params` JSON payload. No new table or migration is required. On the first scan after deployment, the updater reprocesses prior completed signals once because their stored outcome model version differs. Subsequent runs skip signals whose four horizons are final and already carry the current `nepal_fee_aware_v1` marker. The API exposes separate gross and net samples; pending, unavailable and price-gap-review states are not treated as zero returns.
