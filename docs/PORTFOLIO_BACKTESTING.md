# Portfolio Backtesting: Risk Controls and Metrics

The scalar `BacktestEngine` is the reference portfolio simulation. It processes all configured symbols against a shared cash balance and a common daily equity curve; positions compete for the same capital rather than receiving independent per-symbol capital.

## Default portfolio controls

When a strategy does not define a rule for a control, the engine applies these defaults:

| Control | Default | Meaning |
| --- | ---: | --- |
| Maximum position size | 10% of portfolio equity | Caps the new position value at entry |
| Single-stock exposure | 20% of portfolio equity | Caps the value allocated to one symbol |
| Concurrent open positions | 5 | Prevents opening another holding after the limit is reached |
| Minimum cash reserve | 10% of initial capital | Keeps the reserve unavailable for new entries |
| New-entry volume participation | 10% of reported daily volume | Limits entry quantity to a conservative share of observed turnover |

A strategy may override an individual risk rule by defining that rule type in `strategy.config.risk_rules`. Other controls continue to inherit their defaults. These are research simulation constraints, not broker-side trading controls.

The existing execution model remains in force: signals generated at a completed session execute no earlier than a later session's valid open; buy/sell slippage is applied; the effective-dated Nepal broker commission, SEBON fee and DP charges are included by default; exits may be partially filled over later sessions. Capital-gains tax is not included in the default fee model.

## Portfolio analytics

The scalar engine returns the following additional fields in its metrics payload:

| Metric | Definition |
| --- | --- |
| Initial / final equity and net profit | Starting capital, last marked-to-market equity, and their difference |
| Closed round trips / winning round trips | Chronologically FIFO-matched closed lots; partial exits can close individual lots |
| Realized net P&L | Sum of closed-lot P&L after allocated transaction costs |
| Annualized volatility | Standard deviation of session returns multiplied by sqrt(252) |
| Sortino ratio | Annualized mean session return divided by downside deviation, using zero as the minimum acceptable daily return |
| Calmar ratio | Annualized return divided by maximum drawdown |
| Gross traded notional | Sum of BUY and SELL quantity times execution price |
| Turnover ratio | Gross traded notional divided by average daily portfolio equity |
| Average cash / invested percentage | Average daily cash and marked holdings values as a share of equity |
| Maximum invested percentage | Highest daily marked holdings value as a share of equity |
| Average / peak concurrent positions | Average and maximum count of open holdings in daily snapshots |
| Peak single-stock exposure | Largest single-symbol marked value as a share of portfolio equity on any session |

Ratios are reported as decimal fractions unless the dashboard formats them as percentages. Turnover is a gross two-sided measure: a complete buy-and-sell round trip contributes both legs.

## Interpretation and limitations

- The equity curve is marked to market on observed NEPSE benchmark sessions. Missing or unsafe symbol prices are not treated as executable fills.
- Risk limits constrain new entries. They do not guarantee liquidity, execution, or the ability to exit at a displayed price.
- Reported volume is a proxy for available liquidity; the model does not reproduce a full order book or price impact curve.
- Transaction costs use the platform's effective-dated Nepal fee schedule. The scalar engine reports returns before capital-gains tax.
- The engine does not send orders to a broker or the exchange. It is for research and paper simulation only.
- The vectorized engine remains a separate legacy approximation and should not be interpreted as an exact reproduction of scalar portfolio execution.
- Historical performance is not a forecast. Survivorship, data coverage, corporate actions, and other market-data limitations can materially affect results.

A portfolio result should be assessed alongside its sample length, data-quality coverage, execution assumptions, and benchmark comparison; no single metric or win-rate threshold establishes a reliable strategy.
