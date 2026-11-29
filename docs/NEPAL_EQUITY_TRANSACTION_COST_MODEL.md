# Nepal equity transaction-cost model

## Scope

The scalar, event-driven strategy backtest and historical stock-score event studies use `nepse_equity_costs_v1`. The backtest applies the effective-dated share-broker commission schedule, the SEBON share transaction fee, the DP securities-transfer charge and configured execution slippage to each executed fill. Historical event studies apply those dated charges to a fixed NPR 100,000 reference notional, converted to whole shares at the slippage-adjusted entry price.

The model is for listed ordinary-share trades. It is a research estimate, not a broker settlement or contract-note engine. Broker contract notes and the applicable regulatory schedule remain authoritative.

## Current share commission schedule

The current fee page published by Sun Securities lists the following equity-share commission rates and a NPR 10 minimum charge per transaction:

| Full transaction notional | Commission |
|---|---:|
| Up to NPR 50,000 | 0.360% |
| Above NPR 50,000 to NPR 500,000 | 0.330% |
| Above NPR 500,000 to NPR 2,000,000 | 0.306% |
| Above NPR 2,000,000 to NPR 10,000,000 | 0.270% |
| Above NPR 10,000,000 | 0.243% |

The rate for a trade is applied to its full transaction notional, not progressively to marginal slices. The 0.306% and 0.243% figures are retained at the precision published by the broker rather than being rounded to 0.31% and 0.24%.

The implementation also retains historical commission schedules for dated backtests:

| Effective from | Up to NPR 50,000 | NPR 50,001–500,000 | NPR 500,001–2m | NPR 2m–10m | Above NPR 10m | Minimum |
|---|---:|---:|---:|---:|---:|---:|
| 25 Apr 2011 | 1.00% | 0.90% | 0.80% up to NPR 1m | — | 0.70% above NPR 1m | NPR 25 |
| 21 Jul 2016 | 0.60% | 0.55% | 0.50% | 0.45% | 0.40% | NPR 25 |
| 27 Dec 2020 | 0.40% | 0.37% | 0.34% | 0.30% | 0.27% | NPR 10 |
| 14 May 2024 | 0.36% | 0.33% | 0.306% | 0.27% | 0.243% | NPR 10 |

The 2016, 2020 and 2024 schedules are date-effective changes, not a suggestion that the current rate should be applied to the entire historical series. Historical schedules before 25 April 2011 have not been verified by this model; a trade before that date fails closed instead of receiving an invented rate.

## Other transfer charges

- **SEBON share transaction fee:** 0.015% of each executed BUY or SELL transaction notional.
- **DP securities-transfer charge:** NPR 25 per scrip per settlement day from the 2013 change. The official CDSC FAQ describes the DP fee as a charge for transferring securities between demat accounts and explains its allocation to acquired and sold shares. The current Sun Securities fee page says the NPR 25 fee applies when shares move into or out of the demat account. Therefore, this model applies the charge to both BUY and SELL transfers.
- **Before 4 April 2013:** the historical DP fee is modelled as the higher of NPR 20 or 0.25% of the transferred notional.
- **Slippage:** remains a separately configurable basis-point adjustment to the execution price, before notional-based fees are calculated.

The scalar engine creates at most one aggregated fill for a symbol and action on a session. It therefore applies one DP transfer charge to that executed scrip transfer for the day. A partial fill on a later settlement day is a separate transfer and receives a separate DP charge.

## Cash affordability and partial fills

BUY sizing accounts for commission, SEBON and DP costs before confirming that a fill fits available cash. The commission rate falls at notional-band boundaries, so total cash cost is not globally monotonic around every boundary. The sizing routine searches each commission band independently and chooses the largest affordable quantity.

SELL partial fills reduce the open position by the executed quantity only. Unfilled shares remain in the position and the outstanding exit instruction can continue to execute on later valid sessions. Those later fills incur their own transfer-day costs.

Every executed fill records:
- Quantity, execution price, timestamp and fill rate.
- Broker commission, SEBON fee, DP charge and total transaction cost.
- The effective fee schedule / fee-model version.

The run configuration also records the return basis and whether capital-gains tax was included.

## Historical signal validation reference notional

The chronological holdout, the breakout event study and the expanding walk-forward evaluator use a NPR 100,000 reference trade notional. Each signal is converted to `floor(reference_notional / slippage_adjusted_next_session_open)` whole shares. BUY fees are calculated on that executed entry notional and SELL fees on the horizon-exit notional using the effective schedule applicable on each respective date. Net return is `(exit notional - SELL fees) / (entry notional + BUY fees) - 1`. Gross return, average entry/exit fees, round-trip fees and fee drag are also reported. The same five-basis-point slippage assumption is retained on each side. A symbol whose reference notional cannot buy one whole share is omitted from the BUY sample and counted as a reference-size rejection. SELL-following diagnostics remain price movement after an exit signal, not short-sale returns.

This reference notional is a comparison convention, not a claim that NPR 100,000 can always be filled at the modeled price. The event study does not model volume participation, concurrent portfolio cash, market impact or partial fills.

## Capital-gains tax and known limitations

Capital-gains tax is **not included** in this fee model. A complete tax result needs tax-lot matching, WACC/cost basis, holding-period determination, investor classification and the effective tax rules for the assessment year. Do not subtract one generic CGT rate from every strategy trade.

Other limitations:
- The current raw price history is not corporate-action adjusted. Bonus/right-share events, suspensions and other discontinuities still require review.
- The fee schedule is represented by published schedules and is not a substitute for a broker-specific contract note or actual settlement data.
- The model does not simulate all taxes, penalties, demat account charges, interest, financing cost, circuit-limit slippage or market-impact effects.
- The vectorized engine remains a separate legacy approximation and is not yet equivalent to the scalar Nepal fee-aware engine. Do not compare their results as if both used the same execution-cost model.
- A cost-aware backtest is still a historical simulation, not evidence of future profitability or a live trade instruction.

## Reproducibility

The scalar engine defaults to the dated Nepal fee schedule when `commission_rate` is omitted or `null`. Passing a numeric `commission_rate` explicitly enables the legacy flat-commission-only mode for reproducing earlier experiments; that legacy mode intentionally does not add separate SEBON or DP charges. Each run records its fee model version and return basis. No database migration is required for this feature.

## Sources checked

- Sun Securities, current equity commission, SEBON fee and DP fee schedule: https://sunsecurities.com/fees
- CDSC, *CNS FAQ*, questions 39–40 (DP transfer charge and its allocation to share purchase / sale cost): https://cdsc.com.np/downloads_files/2018_09_11_07_36_35_CNS%20FAQ.pdf
- SEBON, Schedule 15 (0.015% fee on each equity purchase and sale transaction): https://www.sebon.gov.np/uploads/uploads/UUqlgCkhxAnGbqkZMirCcGEdtFnx4KBmNeQqdicw.pdf
- ShareSansar, 2020 commission reduction and effective date: https://www.sharesansar.com/newsdetail/board-decides-to-decrease-the-commission-rate-2020-12-25
- The Himalayan Times, 27 December 2020 commission schedule: https://thehimalayantimes.com/business/brokers-commission-slashed-by-33-per-cent-from-today
- ShareSansar, 2024 commission reduction: https://www.sharesansar.com/newsdetail/ministry-of-finance-approves-reduction-in-stockbroker-commissions-2024-05-02
- ShareSansar, 2013 transition to flat NPR 25 securities transfer fee: https://www.sharesansar.com/newsdetail/cdsc-to-be-fully-operational

The exact current percentage precision, minimum charge and current transfer-fee explanation are taken from the Sun Securities fee page as checked on 29 November 2026. Recheck published schedules and broker contract notes before using any result for execution planning.
